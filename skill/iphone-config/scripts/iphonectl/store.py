"""Local store for snapshots, drafts, previews and the icon cache.

Layout under the root (``$IPHONECTL_HOME`` or ``~/Library/Application Support/iphone-config``)::

    <udid>/snapshots/<snapshot id>/{raw.plist, layout.json, sidecar.plist, meta.json}
    <udid>/icons/<bundle id>.png
    <udid>/previews/
    <udid>/drafts/
    <udid>/backups/<udid>/            local backups; progress in backups/progress.json
    <udid>/files/<stamp>/             files pulled from the phone
    <udid>/logs/crashes/<stamp>/      crash reports pulled from the phone
    <udid>/logs/syslog/<stamp>.log    syslog captures

A snapshot id is ``<UTC time>-<8 hex of the raw hash>``, e.g. ``20261206T130401Z-1a2b3c4d``,
so ids sort by time. Nothing here touches the phone.

Nothing from the phone lands in this repo outside ``private/``. Every destination a
command names (``--to``, ``--out``, a draft file) goes through ``guard_destination``, and
every store writer (snapshots, icons, previews, backups, pulls, logs, ``history.jsonl``,
``actions.jsonl``, ``pending/``) refuses a store root inside the repo
(``guard_store_root``). Pulled files are written with ``write_new_file`` (complete under
their final name, or not there at all); JSON drafts and previews with ``write_replace``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import plistlib
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from iphonectl import errors
from iphonectl.errors import IphoneError

HOME_ENV = "IPHONECTL_HOME"
# Errors from os.link on a volume that has no hard links (exFAT, some network shares).
_NO_LINK_ERRNOS = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK}
# The checkout this module runs from (skill/iphone-config/scripts/iphonectl/store.py).
REPO_ROOT = Path(__file__).resolve().parents[4]


def root() -> Path:
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / "Library" / "Application Support" / "iphone-config"


def _safe_name(name: Any) -> bool:
    """A single path component: no separators, no dot-names, no NULs."""
    return (
        isinstance(name, str)
        and bool(name)
        and not name.startswith(".")
        and not any(c in name for c in "/\\\0")
    )


def device_dir(udid: str) -> Path:
    if not _safe_name(udid):
        raise IphoneError(
            errors.BAD_INPUT,
            f"Invalid UDID {udid!r}.",
            "Use the UDID that `doctor` or `layout snapshots` reports.",
        )
    return root() / udid


def writable_device_dir(udid: str) -> Path:
    """``device_dir`` for a writer: refused when the store is in the repo. Creates nothing."""
    guard_store_root()
    return device_dir(udid)


def _subdir(udid: str, name: str) -> Path:
    """A store folder, created. Refused when the store is in the repo."""
    p = writable_device_dir(udid) / name
    p.mkdir(parents=True, exist_ok=True)
    return p


# --------------------------------------------------------------------------- repo guard


def inside(child: Path, parent: Path) -> bool:
    """True when ``child`` is ``parent`` or below it, after resolving links."""
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
    except ValueError:
        return False
    return True


def is_this_repo(repo: Path | None = None) -> bool:
    """True when the helpers run from their own checkout (not an installed copy)."""
    r = REPO_ROOT if repo is None else repo
    return (r / ".git").exists() and (r / "docs" / "SPEC.md").is_file()


def _in_repo(d: Path) -> bool:
    return is_this_repo() and inside(d, REPO_ROOT) and not inside(d, REPO_ROOT / "private")


def guard_destination(path: str | Path, what: str = "--to") -> Path:
    """The one repo guard for every local destination of device data.

    Expands ``~`` and resolves links, so a link that points into the repo is caught too.
    Refuses with ``BAD_INPUT`` an empty path, a path with a NUL, and any path inside this
    repo (when running from the checkout) that is not under its ``private/``. Creates
    nothing; call it before any ``mkdir``. Returns the resolved path. ``what`` names the
    option in the message (``--to``, ``IPHONECTL_HOME``).
    """
    text = str(path)
    if not text.strip() or "\0" in text:
        raise IphoneError(errors.BAD_INPUT, f"Invalid {what} folder.", "Pass a folder path.")
    try:
        d = Path(text).expanduser().resolve()
    except (OSError, RuntimeError) as e:
        raise IphoneError(
            errors.BAD_INPUT,
            f"Invalid {what} folder: {getattr(e, 'strerror', None) or 'a link loop'}.",
            "Pass another folder.",
        ) from e
    if _in_repo(d):
        raise IphoneError(
            errors.BAD_INPUT,
            f"{d} is inside the iphone-config repo. Data from the phone holds personal "
            "details and must not go into the repo. Nothing was written.",
            f"Pass a path outside the repo (or under its private/), or leave out {what} to "
            "use the helpers' store."
            if what in ("--to", "--out")
            else f"Pass a {what} outside the repo, or under its private/.",
        )
    return d


def guard_store_root() -> Path:
    """Refuse a store (``$IPHONECTL_HOME``) inside this repo, except under ``private/``.

    Called by every store writer (``writable_device_dir``, so every store folder, snapshot,
    history line, action log line and pending token), so nothing from the phone lands in
    the repo through the store.
    """
    r = root()
    text = str(r)
    if not text.strip() or "\0" in text:
        raise IphoneError(
            errors.BAD_INPUT, f"Invalid {HOME_ENV}.", f"Unset {HOME_ENV} or point it at a folder."
        )
    if _in_repo(r.resolve()):
        raise IphoneError(
            errors.BAD_INPUT,
            f"The helpers' store ({HOME_ENV}={r}) is inside the iphone-config repo. "
            "Snapshots, backups, files, crash reports, logs and the action log hold "
            "personal data and must not go into the repo. Nothing was written.",
            f"Point {HOME_ENV} outside the repo or under its private/, or unset it.",
        )
    return r


# --------------------------------------------------------------------------- writing files


def write_new_file(path: Path, data: bytes) -> None:
    """Create ``path`` holding ``data``: complete under its final name, or not at all.

    Never overwrites, and never follows a link at ``path``: raises ``FileExistsError``
    if anything is there. Writes a temp file in the same folder (``O_EXCL``), fsyncs it,
    hard-links it to the final name and removes the temp file in every case. On a
    volume without hard links it creates the final name exclusively instead, and removes
    it again if the write fails (only ever a file this call created). Other ``OSError``
    (disk full, permission denied) propagates; callers turn it into ``STORE_UNWRITABLE``.
    """
    path = Path(path)
    tmp = path.with_name(f".iphonectl-{secrets.token_hex(8)}.partial")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
            return
        except FileExistsError:
            raise
        except OSError as e:
            if e.errno not in _NO_LINK_ERRNOS:
                raise
        _write_exclusive(path, data)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def write_replace(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically, replacing what is there: a temp file in the
    same folder, fsynced, then ``os.replace``. A reader sees the old file or the new one,
    never a partial one. Pass a path from ``guard_destination`` (resolved), so a link at
    ``path`` cannot redirect the write. ``OSError`` propagates."""
    path = Path(path)
    tmp = path.with_name(f".iphonectl-{secrets.token_hex(8)}.partial")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _write_exclusive(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def snapshots_dir(udid: str) -> Path:
    return _subdir(udid, "snapshots")


def icons_dir(udid: str) -> Path:
    return _subdir(udid, "icons")


def previews_dir(udid: str) -> Path:
    return _subdir(udid, "previews")


def backups_dir(udid: str) -> Path:
    """Where ``backup create`` writes: the library adds ``<udid>/`` under it. Never
    Finder's own backup folder."""
    return _subdir(udid, "backups")


def backup_progress_file(udid: str) -> Path:
    return backups_dir(udid) / "progress.json"


def files_dir(udid: str) -> Path:
    return _subdir(udid, "files")


def crashes_dir(udid: str) -> Path:
    return _subdir(udid, "logs/crashes")


def syslog_dir(udid: str) -> Path:
    return _subdir(udid, "logs/syslog")


def stamp(now: datetime | None = None) -> str:
    """A UTC time for a pull or capture directory name, e.g. ``20261206T130401Z``."""
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


def dump_plist(obj: Any) -> bytes:
    # Binary keeps full date precision; sorted keys make the bytes deterministic.
    return plistlib.dumps(obj, fmt=plistlib.FMT_BINARY, sort_keys=True)


def raw_hash(raw: Any) -> str:
    return hashlib.sha256(dump_plist(raw)).hexdigest()


def new_snapshot_id(raw: Any, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{raw_hash(raw)[:8]}"


def snapshot_path(udid: str, snapshot_id: str) -> Path:
    if not _safe_name(snapshot_id):
        raise IphoneError(
            errors.BAD_INPUT,
            f"Invalid snapshot id {snapshot_id!r}.",
            "Use an id from `layout snapshots`, or keep the draft's 'snapshot' field unchanged.",
        )
    return device_dir(udid) / "snapshots" / snapshot_id


def save_snapshot(
    udid: str,
    snapshot_id: str,
    raw: Any,
    layout: dict[str, Any],
    sidecar: dict[str, Any],
    meta: dict[str, Any],
) -> Path:
    """Write a snapshot directory atomically (temp dir, then rename). Returns its path."""
    guard_store_root()
    final = snapshot_path(udid, snapshot_id)
    tmp = final.with_name(f".{snapshot_id}.tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    (tmp / "raw.plist").write_bytes(dump_plist(raw))
    (tmp / "sidecar.plist").write_bytes(dump_plist(sidecar))
    (tmp / "layout.json").write_text(json.dumps(layout, indent=1, ensure_ascii=False) + "\n")
    meta = {"id": snapshot_id, "udid": udid, "raw_sha256": raw_hash(raw), **meta}
    (tmp / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False) + "\n")
    if final.exists():
        shutil.rmtree(final)
    tmp.rename(final)
    return final


def list_snapshots(udid: str) -> list[dict[str, Any]]:
    """Metadata of every snapshot for a device, oldest first."""
    d = device_dir(udid) / "snapshots"
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.name.startswith(".") or not (p / "meta.json").is_file():
            continue
        try:
            out.append(json.loads((p / "meta.json").read_text()))
        except (OSError, ValueError):
            continue
    out.sort(key=lambda m: (str(m.get("time", "")), str(m.get("id", ""))))
    return out


def append_history(udid: str, entry: dict[str, Any]) -> None:
    """Append one write record (apply or restore) to ``<udid>/history.jsonl``."""
    p = writable_device_dir(udid) / "history.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps({**entry, "udid": udid}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(p: Path, udid: str) -> list[dict[str, Any]]:
    """The object rows of a JSONL log (``history.jsonl``, ``actions.jsonl``), each
    with ``udid`` filled in. A missing file is empty; unreadable lines are skipped."""
    if not p.is_file():
        return []
    out = []
    for line in p.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            row.setdefault("udid", udid)
            out.append(row)
    return out


def read_history(udid: str) -> list[dict[str, Any]]:
    return read_jsonl(device_dir(udid) / "history.jsonl", udid)


def list_devices() -> list[str]:
    r = root()
    if not r.is_dir():
        return []
    return sorted(p.name for p in r.iterdir() if p.is_dir() and not p.name.startswith("."))


def latest_snapshot_id(udid: str) -> str | None:
    snaps = list_snapshots(udid)
    return snaps[-1]["id"] if snaps else None


def find_snapshot(snapshot_id: str, udid: str | None = None) -> tuple[str, Path]:
    """Locate a snapshot by id, in one device's store or across all. Raises NOT_FOUND."""
    for u in [udid] if udid else list_devices():
        p = snapshot_path(u, snapshot_id)
        if (p / "meta.json").is_file():
            return u, p
    raise IphoneError(
        errors.NOT_FOUND,
        f"Snapshot {snapshot_id!r} is not in the local store.",
        "Run `layout snapshots` to list snapshots, or `layout read` for a fresh one.",
    )


def load_snapshot(snapshot_id: str, udid: str | None = None) -> dict[str, Any]:
    """Return ``{"udid", "path", "meta", "layout", "raw", "sidecar"}``."""
    u, p = find_snapshot(snapshot_id, udid)
    try:
        with (p / "raw.plist").open("rb") as f:
            raw = plistlib.load(f)
        with (p / "sidecar.plist").open("rb") as f:
            sidecar = plistlib.load(f)
        meta = json.loads((p / "meta.json").read_text())
        lay = json.loads((p / "layout.json").read_text())
    except (OSError, ValueError, plistlib.InvalidFileException) as e:
        raise IphoneError(
            errors.NOT_FOUND,
            f"Snapshot {snapshot_id!r} is damaged or incomplete: {e}",
            "Run `layout read` for a fresh snapshot and redo the draft from it.",
        ) from e
    if meta.get("raw_sha256") != raw_hash(raw) or meta.get("udid", u) != u:
        raise IphoneError(
            errors.NOT_FOUND,
            f"Snapshot {snapshot_id!r} is damaged: its raw state does not match its record.",
            "Do not use it. Run `layout snapshots` and pick another, or `layout read` for a "
            "fresh one.",
        )
    return {"udid": u, "path": p, "meta": meta, "layout": lay, "raw": raw, "sidecar": sidecar}
