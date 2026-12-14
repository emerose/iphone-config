"""``backup info|create|status``.

The only caller of ``make_backup``. Backups go to ``store.backups_dir(udid)`` (the
library adds ``<udid>/`` under it), never Finder's folder; progress goes to
``store.backup_progress_file(udid)``. Restore, unpacking, encryption password changes
and the iCloud Backup switch are not offered.

``backup create`` follows the one-shot write order (``actions.py``): without ``--confirm``
it previews (destination, size estimate, the Mac's free space, what is left out) and
hands out a one-time token; with the token it checks the space again, marks the backup
folder incomplete (``.iphonectl-incomplete``), logs ``writing``, runs the backup once
(never retried), checks the result and logs ``verified`` or ``failed``. The marker is
removed only after the check passes. A backup can take hours: the agent runs the
confirm in the background and polls ``backup status``.

A backup updates the folder of the previous one in place, and the library rewrites
``Status.plist`` as finished before any data moves. So a folder counts as complete only
when it holds no marker, ``Info.plist``, a non-empty ``Manifest.db``, a ``Manifest.plist``
that parses to a non-empty dict and a finished ``Status.plist``, and when the last run
recorded in ``progress.json`` for that folder finished and was verified.

Only one backup per phone runs at a time: the confirm holds a lock file in the backups
folder for as long as the backup runs, and ``backup status`` uses the same lock to tell
a running backup from one that was interrupted. ``backup status`` never opens the phone.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import plistlib
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from iphonectl import actions, confirm, device, errors, store
from iphonectl.errors import IphoneError

KEY = "backup"
LOCK_NAME = ".lock"
# In ``<backups>/<udid>/`` from before a run starts until its result is checked.
INCOMPLETE_MARKER = ".iphonectl-incomplete"
# A Status.plist dated this much before the last run started was not written by it
# (the phone's clock may differ a little from the Mac's).
STATUS_DATE_SLACK_S = 300

# What a backup made without encryption does not hold (Apple's documented list), and
# what no local backup holds.
LEFT_OUT_UNENCRYPTED = [
    "saved passwords (Keychain)",
    "Wi-Fi settings",
    "website history",
    "call history",
    "Health and Activity data",
]
LEFT_OUT_ALWAYS = [
    "content already synced to iCloud (iCloud Photos, Messages in iCloud, iCloud Drive "
    "and similar)",
    "Face ID or Touch ID settings and Apple Pay cards",
    "apps themselves: they are downloaded again from the App Store on restore",
]


# --------------------------------------------------------------------------- helpers


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _gb(n: int | float | None) -> float | None:
    return None if n is None else round(n / 1e9, 1)


def finder_backup_root() -> Path:
    return Path.home() / "Library" / "Application Support" / "MobileSync"


def _destination(udid: str) -> Path:
    """``<store>/<udid>/backups``; refused if the store lies in Finder's backup folder or
    in the iphone-config repo (also through a link), checked before anything is made."""
    store.guard_store_root()
    store.guard_destination(store.device_dir(udid) / "backups", what=store.HOME_ENV)
    d = store.backups_dir(udid)
    if store.inside(d, finder_backup_root()):
        raise IphoneError(
            errors.BAD_INPUT,
            "The helpers' store is inside Finder's own backup folder; refusing to back up there.",
            "Point IPHONECTL_HOME somewhere else. Nothing was changed.",
        )
    return d


def fingerprint(dest: Path, full: bool) -> str:
    return confirm.digest("backup", str(dest), str(bool(full)))


def _command(full: bool, token: str | None = None) -> str:
    parts = ["backup create"]
    if full:
        parts.append("--full")
    if token:
        parts.append(f"--confirm {token}")
    return " ".join(parts)


def _used_bytes(s) -> int | None:
    try:
        d = s.disk_usage()
    except IphoneError:
        return None
    cap, avail = d.get("TotalDataCapacity"), d.get("TotalDataAvailable")
    if isinstance(cap, int | float) and isinstance(avail, int | float) and cap >= avail:
        return int(cap - avail)
    return None


def _check_space(s, dest: Path, estimate: int | None) -> int:
    """The Mac's free space where the backup goes, from the session (the fake phone
    pins it, so previews do not depend on the machine running them)."""
    free = s.mac_free_bytes(dest)
    if estimate is not None and free < estimate:
        raise IphoneError(
            errors.NO_SPACE,
            f"This Mac has {_gb(free)} GB free where the backup would go; the phone has "
            f"{_gb(estimate)} GB in use, which is the most a backup may need.",
            "Ask the user to free space on the Mac (or move the helpers' store with "
            "IPHONECTL_HOME), then preview again. Nothing was changed.",
        )
    return free


# --------------------------------------------------------------------------- lock


@contextlib.contextmanager
def _try_lock(dest: Path, exclusive: bool):
    """Yield True if the lock was taken (no backup running), False if it is held."""
    f = open(dest / LOCK_NAME, "a")  # noqa: SIM115 - closed below
    with f:
        try:
            fcntl.flock(f, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _running(dest: Path) -> bool:
    if not (dest / LOCK_NAME).exists():
        return False
    with _try_lock(dest, exclusive=False) as free:
        return not free


def _already_running() -> IphoneError:
    return IphoneError(
        errors.BAD_INPUT,
        "A backup of this phone is already running.",
        "Run `backup status` to follow it; start another only after it ends.",
    )


# --------------------------------------------------------------------------- progress


def _read_json(p: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_progress(p: Path, data: dict[str, Any]) -> None:
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n")
    tmp.replace(p)


class Progress:
    """Writes ``progress.json``: on each whole percent and at least every 10 s."""

    def __init__(self, path: Path, base: dict[str, Any]) -> None:
        self.path = path
        self.data = dict(base)
        self._last_pct = -1
        self._last_write = 0.0

    def write(self, **changes: Any) -> None:
        self.data.update(changes, updated=_now())
        with contextlib.suppress(OSError):
            _write_progress(self.path, self.data)
        self._last_write = time.monotonic()

    def __call__(self, pct: float) -> None:
        pct = max(0.0, min(100.0, float(pct)))
        whole = int(pct)
        if whole != self._last_pct or time.monotonic() - self._last_write > 10:
            self._last_pct = whole
            self.write(percent=round(pct, 1))


# --------------------------------------------------------------------------- results


def _plist(p: Path) -> dict[str, Any] | None:
    try:
        with p.open("rb") as f:
            data = plistlib.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _check_files(path: Path) -> dict[str, Any]:
    """What the backup's own files say, ignoring the helpers' marker and progress file.

    Complete needs a finished ``Status.plist``, ``Info.plist``, a non-empty
    ``Manifest.db`` and a ``Manifest.plist`` that parses to a non-empty dict (the library
    leaves an empty one before the transfer of a full backup; only the phone writes a
    real one)."""
    status = _plist(path / "Status.plist") or {}
    manifest_db = path / "Manifest.db"
    finished = status.get("SnapshotState") == "finished"
    has_db = manifest_db.is_file() and manifest_db.stat().st_size > 0
    has_info = _plist(path / "Info.plist") is not None
    manifest = _plist(path / "Manifest.plist") or {}
    date = status.get("Date")
    complete = bool(finished and has_db and has_info and manifest)
    return {
        "complete": complete,
        "state": "complete" if complete else "incomplete",
        "snapshot_state": status.get("SnapshotState"),
        "manifest_db": has_db,
        "full": status.get("IsFullBackup"),
        "encrypted": manifest.get("IsEncrypted"),
        "date": _iso(device.mac_time_to_datetime(date)) if date is not None else None,
    }


def _incomplete(result: dict[str, Any], note: str) -> dict[str, Any]:
    return {**result, "complete": False, "state": "incomplete", "note": note}


def check_backup(path: Path) -> dict[str, Any]:
    """Whether a backup folder is complete: its files are (see ``_check_files``) and no
    run that started into it is still unchecked (the ``.iphonectl-incomplete`` marker)."""
    result = _check_files(path)
    if (path / INCOMPLETE_MARKER).exists():
        return _incomplete(
            result,
            "A backup run into this folder started and did not finish, so the folder "
            "cannot be trusted, even the earlier backup in it. A new backup needs a new "
            "preview and yes.",
        )
    return result


def _parse_iso(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _against_progress(path: Path, result: dict[str, Any], progress: dict | None) -> dict:
    """Cross-check a backup folder with the last run recorded in ``progress.json``."""
    if not progress or progress.get("destination") != str(path):
        return result
    state = progress.get("state")
    if state == "running" and _running(path.parent):
        return {
            **result,
            "complete": False,
            "state": "running",
            "note": "A backup into this folder is running now; follow it with `backup status`.",
        }
    if state != "finished" or progress.get("verified") is not True:
        return _incomplete(
            result,
            f"The last backup run into this folder did not finish ({state or 'unknown'}), "
            "so the folder cannot be trusted. A new backup needs a new preview and yes.",
        )
    started = _parse_iso(progress.get("started"))
    dated = _parse_iso(result.get("date"))
    if started and dated and (started - dated).total_seconds() > STATUS_DATE_SLACK_S:
        return _incomplete(
            result,
            "This folder's Status.plist is older than the last backup run into it, so that "
            "run did not finish here. A new backup needs a new preview and yes.",
        )
    return result


def stored_backups(udid: str) -> list[dict[str, Any]]:
    """Backups in the store for this phone (read only; nothing is created)."""
    d = store.device_dir(udid) / "backups"
    if not d.is_dir():
        return []
    progress = _read_json(d / "progress.json")
    out = []
    for p in sorted(d.iterdir()):
        if p.name.startswith(".") or not p.is_dir():
            continue
        if not any((p / n).exists() for n in ("Status.plist", "Info.plist", INCOMPLETE_MARKER)):
            continue
        out.append({"path": str(p), **_against_progress(p, check_backup(p), progress)})
    return out


# --------------------------------------------------------------------------- commands


def cmd_info(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    udid = s.ref.udid
    v = s.backup_info()
    encrypted = v.get("WillEncrypt")
    out: dict[str, Any] = {
        "phone": s.ref.name,
        "encrypted": encrypted if isinstance(encrypted, bool) else None,
        "icloud_backup": v.get("CloudBackupEnabled")
        if isinstance(v.get("CloudBackupEnabled"), bool)
        else None,
        "last_icloud_backup": _iso(device.mac_time_to_datetime(v.get("LastCloudBackupDate"))),
        "last_computer_backup": _iso(device.mac_time_to_datetime(v.get("LastiTunesBackupDate"))),
        "stored": stored_backups(udid),
        "store": str(store.device_dir(udid) / "backups"),
    }
    if encrypted is False:
        out["left_out"] = LEFT_OUT_UNENCRYPTED + LEFT_OUT_ALWAYS
    else:
        out["left_out"] = LEFT_OUT_ALWAYS
    out["note"] = (
        "The last computer backup may have been made by Finder or by these helpers. "
        "Restore is not offered; see backup-and-files.md for the manual route."
    )
    return out


def cmd_create(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    if s.transport != "USB":
        # Before the preview and any write: a dropped link mid-backup leaves it incomplete.
        raise IphoneError(
            errors.USB_REQUIRED,
            "Backups over Wi-Fi are not supported yet: a dropped link mid-backup leaves an "
            "incomplete backup.",
            "Ask the user to connect the cable, then run the backup again without "
            "--allow-wifi. Nothing was written.",
        )
    udid = s.ref.udid
    full = bool(args.full)
    preview_cmd = _command(full)
    with actions.refusals_discard(udid, KEY, args.confirm):
        dest = _destination(udid)
        if _running(dest):
            raise _already_running()
    fp = fingerprint(dest, full)
    estimate = _used_bytes(s)

    if args.confirm is None:
        free = _check_space(s, dest, estimate)
        try:
            encrypted = s.backup_info().get("WillEncrypt")
        except IphoneError:
            encrypted = None
        existing = [b for b in stored_backups(udid) if b["complete"]]
        token, expires = actions.issue(udid, KEY, fp)
        left_out = LEFT_OUT_ALWAYS if encrypted else LEFT_OUT_UNENCRYPTED + LEFT_OUT_ALWAYS
        return {
            "written": False,
            "phone": s.ref.name,
            "destination": str(dest / udid),
            "full": full,
            "incremental_from": existing[0]["date"] if existing and not full else None,
            "estimate_gb": _gb(estimate),
            "estimate_note": "The phone's used space: the most the backup can need. It is "
            "usually smaller, and an incremental backup over an earlier one much smaller.",
            "mac_free_gb": _gb(free),
            "encrypted": encrypted if isinstance(encrypted, bool) else None,
            "left_out": left_out,
            "effect": "Copies the phone's data to this Mac. Nothing on the phone changes "
            "apart from its record of the last backup. The phone must stay connected and "
            "unlocked until the transfer begins (a full backup can spend several minutes "
            "preparing first, so Auto-Lock may need to be off); it can take from minutes to "
            "hours. It updates the "
            "backup already in this folder in place: if the run is interrupted or fails, "
            "that folder (including the earlier backup) is unusable until a new backup "
            "finishes.",
            "token": token,
            "expires": expires,
            "next": "Show the user this. Only after they say yes, run "
            f"`{_command(full, token)}` in the background (within 30 minutes) and poll "
            "`backup status`.",
        }

    with actions.refusals_discard(udid, KEY, args.confirm):
        _check_space(s, dest, estimate)
    actions.consume(udid, KEY, args.confirm, fp, preview_cmd)
    with _try_lock(dest, exclusive=True) as got:
        if not got:
            raise _already_running()
        return _run_backup(s, udid, dest, full)


# Errors that stop a running backup and keep their own code: what the user does next.
STOP_FIXES = {
    errors.NO_SPACE: "Do not retry. Tell the user; once they have freed space on the Mac, a "
    "new backup needs a new preview and yes.",
    errors.LOCKED: "Do not retry now. Tell the user to unlock the phone and keep it unlocked "
    "until `backup status` shows progress (a full backup can spend several minutes "
    "preparing; Auto-Lock set to Never for the run helps). A new backup needs a new preview "
    "and yes.",
    errors.STORE_UNWRITABLE: "Do not retry. Tell the user; once the folder is writable (or "
    "IPHONECTL_HOME points somewhere writable), a new backup needs a new preview and yes.",
}


def _mark_incomplete(folder: Path) -> Path:
    """Create ``folder`` and the marker that keeps it untrusted until the run is checked."""
    marker = folder / INCOMPLETE_MARKER
    try:
        folder.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"started": _now(), "pid": os.getpid()}) + "\n")
    except OSError as e:
        raise IphoneError(
            errors.STORE_UNWRITABLE,
            f"Cannot write in the backup folder {folder}: "
            f"{e.strerror or 'the Mac refused the write'}. Nothing was backed up.",
            "Ask the user to free space or fix permissions on the Mac (or set IPHONECTL_HOME "
            "to a writable place); a new backup needs a new preview and yes.",
        ) from e
    return marker


def _run_backup(s, udid: str, dest: Path, full: bool) -> dict[str, Any]:
    folder = dest / udid
    entry = {"op": "backup", "transport": s.transport, "full": full, "destination": str(folder)}
    marker = _mark_incomplete(folder)
    progress = Progress(
        store.backup_progress_file(udid),
        {
            "state": "running",
            "pid": os.getpid(),
            "full": full,
            "destination": str(folder),
            "started": _now(),
            "percent": 0.0,
        },
    )
    actions.log_writing(udid, entry)
    progress.write()
    try:
        path = s.make_backup(dest, full, progress)
    except IphoneError as e:
        actions.try_log(udid, {**entry, "status": "failed", "error": e.code})
        progress.write(state="failed", error=e.code, finished=_now())
        fix = STOP_FIXES.get(e.code)
        if fix is not None:
            # A stop the user can act on keeps its code, with what it did to the folder.
            raise IphoneError(
                e.code,
                f"The backup stopped: {e.message} The backup in the store is incomplete, "
                "including any earlier backup in the same folder.",
                fix,
            ) from e
        raise IphoneError(
            errors.WRITE_FAILED,
            f"The backup did not complete ({e.code}: {e.message}). The phone is unchanged; "
            "the backup in the store is incomplete, including any earlier backup in the "
            "same folder.",
            "Do not retry. Run `backup status`, tell the user, and start a new backup only "
            "with a new preview and yes.",
        ) from e
    except BaseException as exc:
        # Ctrl-C is reported to the agent as INTERRUPTED; the log and status say the same.
        code = errors.INTERRUPTED if isinstance(exc, KeyboardInterrupt) else errors.INTERNAL
        actions.try_log(udid, {**entry, "status": "failed", "error": code})
        progress.write(state="failed", error=code, finished=_now())
        raise
    path = Path(path)
    result = _check_files(path)
    ok = result["complete"] and path == folder
    if ok:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            ok = False
    if not ok:
        result = check_backup(path)
    checks = {k: result[k] for k in ("complete", "snapshot_state", "manifest_db")}
    progress.write(
        state="finished" if ok else "incomplete",
        percent=100.0 if ok else progress.data.get("percent", 0.0),
        finished=_now(),
        verified=ok,
    )
    out: dict[str, Any] = {
        "written": True,
        "verified": ok,
        "path": str(path),
        **result,
    }
    if not ok:
        out["note"] = (
            "The backup ended without the files that mark it complete. Do not retry; "
            "tell the user. A new backup needs a new preview and yes."
        )
    actions.try_log(udid, {**entry, "status": "verified" if ok else "failed", **checks}, out)
    return out


def _status_of(udid: str) -> dict[str, Any] | None:
    """One phone's backup status from its progress file, or None if it has none."""
    p = store.device_dir(udid) / "backups" / "progress.json"
    data = _read_json(p)
    if data is None:
        return None
    out: dict[str, Any] = {"udid": udid}
    out.update({k: data.get(k) for k in ("state", "percent", "full", "destination", "started")})
    out["updated"] = data.get("updated")
    for k in ("finished", "verified", "error"):
        if k in data:
            out[k] = data[k]
    if data.get("state") == "running" and not _running(p.parent):
        out["state"] = "interrupted"
        out["note"] = (
            "The backup process is no longer running and did not finish. The backup in "
            "the store is incomplete. Tell the user; a new one needs a new preview and yes."
        )
    elif out["state"] == "running":
        out["note"] = "Still running. Poll again in a minute or two."
    return out


NO_BACKUP = {"state": "none", "note": "No backup has been started through the helpers."}


def cmd_status(args, ctx) -> dict[str, Any]:
    """Never opens the phone (it may be busy with the backup). With ``--udid``: that
    phone's progress file. Without: the phones in the store that have one; several give
    one entry each under ``phones``."""
    if ctx.udid:
        return _status_of(ctx.udid) or {"udid": ctx.udid, **NO_BACKUP}
    found = [st for u in store.list_devices() if (st := _status_of(u)) is not None]
    if not found:
        return dict(NO_BACKUP)
    if len(found) == 1:
        return found[0]
    return {
        "state": "several",
        "phones": found,
        "note": "Backups of more than one phone are recorded; each entry is one phone. "
        "Pass --udid to follow one.",
    }
