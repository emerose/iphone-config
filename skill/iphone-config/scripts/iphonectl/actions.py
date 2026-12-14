"""Shared steps for the one-shot writes: uninstall, rename, language, locale, clock,
AssistiveTouch, restart, Wi-Fi profile, profile removal and backup create.

Each of those commands runs twice. Without ``--confirm`` it reads the phone, says
exactly what would change and hands out a confirm token; nothing is written. With the
token, after the user said yes, it checks the token against the phone as it is now,
logs the attempt, makes one write (never retried), reads back where it can, and logs
the outcome.

The log is ``<udid>/actions.jsonl`` in the store, separate from the Home Screen's
``history.jsonl`` so a layout undo never picks up an app or settings change. Statuses:
``writing`` (logged before the write), then ``verified``, ``differs``, ``unverified``
(the read-back failed), ``sent`` (restart, Wi-Fi profile: nothing to read back) or ``failed``.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from iphonectl import errors, store
from iphonectl.errors import IphoneError

PENDING_TTL_SECONDS = 1800


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def actions_file(udid: str):
    return store.device_dir(udid) / "actions.jsonl"


def log(udid: str, entry: dict[str, Any]) -> None:
    store.guard_store_root()
    p = actions_file(udid)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps({"time": now(), **entry, "udid": udid}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def try_log(udid: str, entry: dict[str, Any], result: dict[str, Any] | None = None) -> None:
    """Log after the write was sent, or after it failed. A log that cannot be written
    must not turn a write that happened into an error (inviting a retry), nor hide the
    phone's own error: the failure goes into ``result["log_error"]`` instead."""
    try:
        log(udid, entry)
    except (OSError, IphoneError) as e:
        if result is not None:
            why = e.message if isinstance(e, IphoneError) else str(e)
            result["log_error"] = (
                f"The outcome could not be recorded in `device history` ({why}). This does "
                "not change what happened on the phone: do not retry because of it."
            )


# A write the phone refused (lockdown's SetProhibited and the like, or a profile request)
# changed nothing, so it keeps its code and its restriction fix instead of WRITE_FAILED.
PHONE_REFUSAL = frozenset({errors.PHONE_REFUSED})


def log_writing(udid: str, entry: dict[str, Any]) -> None:
    """Log the ``writing`` entry before a confirmed write. If the store cannot take it,
    the write is not sent: STORE_UNWRITABLE, saying the token is used up."""
    try:
        log(udid, {**entry, "status": "writing"})
    except OSError as e:
        raise IphoneError(
            errors.STORE_UNWRITABLE,
            f"The helpers' store could not record the write, so it was not sent: {e}. "
            "Nothing was changed on the phone.",
            "Free space on the Mac or make the store writable (`layout snapshots` shows "
            "its root, or set IPHONECTL_HOME to a writable place), then run the preview "
            "again and ask the user again: the confirm token is used up.",
        ) from e


@contextlib.contextmanager
def logged_write(
    udid: str,
    entry: dict[str, Any],
    what: str,
    check_cmd: str,
    passthrough: frozenset[str] = frozenset(),
):
    """Around the one write of a confirmed run. Logs ``writing`` first, so a store that
    cannot be written blocks the write (STORE_UNWRITABLE; the token is already used, so
    the fix says to preview again). An IphoneError from the write is logged ``failed``
    (best effort) and raised as WRITE_FAILED, or as it is if its code is in
    ``PHONE_REFUSAL`` or ``passthrough``: a refusal means the phone changed nothing.
    The caller logs the outcome with ``try_log``."""
    log_writing(udid, entry)
    try:
        yield
    except IphoneError as e:
        try_log(udid, {**entry, "status": "failed", "error": e.code})
        if e.code in PHONE_REFUSAL or e.code in passthrough:
            raise
        raise write_failed(e, what, check_cmd) from e


def read_log(udid: str) -> list[dict[str, Any]]:
    return store.read_jsonl(actions_file(udid), udid)


def confirm_required(preview_cmd: str) -> IphoneError:
    return IphoneError(
        errors.CONFIRM_REQUIRED,
        "This command changes the phone and needs a confirm token.",
        f"Run `{preview_cmd}` without --confirm, show the user what it says, and pass its "
        "token only after they say yes. Nothing was changed.",
    )


def write_failed(e: IphoneError, what: str, check_cmd: str) -> IphoneError:
    return IphoneError(
        errors.WRITE_FAILED,
        f"{what} did not complete ({e.code}: {e.message}). The phone may or may not have changed.",
        f"Do not retry. Run `{check_cmd}` to see the phone's state, tell the user, and let "
        "them decide what to do next.",
    )


# --------------------------------------------------------------------------- tokens
#
# Every one-shot confirm token (and the ``layout restore`` token, ``write.py``) is random,
# stored with a fingerprint of what the preview showed (``confirm.py``), valid for
# PENDING_TTL_SECONDS, and used up by its first confirmed run, whether or not the write
# then succeeds. So an approval cannot be replayed later, even if the phone returns to
# the state the user saw. Each preview of the same target replaces the previous token
# for it. A confirmed run that stops at a refusal (the app is gone or not removable, the
# value is unsupported or already set) discards the token too (``discard``); a
# connection or read error before the check leaves it, since nothing happened and the
# user's yes still stands. Reading, checking and removing a token happen under a
# per-phone lock, so two confirms racing with one token cannot both pass.

# Error codes that end a confirmed run as a refusal; the token is discarded.
REFUSALS = frozenset(
    {errors.NOT_FOUND, errors.NOT_REMOVABLE, errors.UNSUPPORTED_VALUE, errors.BAD_INPUT}
)


def _store_unwritable(e: OSError) -> IphoneError:
    return IphoneError(
        errors.STORE_UNWRITABLE,
        f"The helpers' store could not be written: {e}",
        "Check that the store directory is writable (`layout snapshots` shows its root). "
        "Nothing was changed on the phone.",
    )


@contextlib.contextmanager
def _locked(udid: str):
    d = store.writable_device_dir(udid) / "pending"
    try:
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / ".lock", "a")  # noqa: SIM115 - closed below
    except OSError as e:
        raise _store_unwritable(e) from e
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _pending_file(udid: str, key: str):
    digest = hashlib.sha256(key.encode()).hexdigest()[:12]
    return store.device_dir(udid) / "pending" / f"{digest}.json"


def issue(udid: str, key: str, fingerprint: str) -> tuple[str, str]:
    """A one-time token for target ``key`` (e.g. ``uninstall:<bundle id>``), bound to
    ``fingerprint``. Returns (token, expiry as ISO time)."""
    token = secrets.token_hex(5)
    expires = time.time() + PENDING_TTL_SECONDS
    p = _pending_file(udid, key)
    with _locked(udid):
        try:
            p.write_text(
                json.dumps(
                    {"key": key, "token": token, "fingerprint": fingerprint, "expires": expires}
                )
            )
        except OSError as e:
            raise _store_unwritable(e) from e
    return token, datetime.fromtimestamp(expires, UTC).isoformat(timespec="seconds")


def consume(udid: str, key: str, given: str | None, fingerprint: str, preview_cmd: str) -> None:
    """Check a token against target ``key`` and the phone's current ``fingerprint``, and
    use it up. Raises CONFIRM_REQUIRED, CONFIRM_MISMATCH or TOKEN_EXPIRED; nothing has
    been written when it raises."""
    if not given:
        raise confirm_required(preview_cmd)
    p = _pending_file(udid, key)
    with _locked(udid):
        data = _read_pending(p)
        if isinstance(data, dict) and data.get("token") == given:
            try:
                p.unlink(missing_ok=True)
            except OSError as e:
                # A token that cannot be removed could be used again: refuse the write.
                raise _store_unwritable(e) from e
        else:
            data = None
    if data is None:
        raise IphoneError(
            errors.CONFIRM_MISMATCH,
            "That token is not the current one for this change: it was never issued here, "
            "was already used, belongs to another command, or a newer preview replaced it.",
            f"Run `{preview_cmd}` without --confirm, show the user the preview, and use its "
            "token only after they say yes. Nothing was changed.",
        )
    if time.time() > float(data.get("expires", 0)):
        raise IphoneError(
            errors.TOKEN_EXPIRED,
            "The confirm token has expired.",
            f"Run `{preview_cmd}` without --confirm again, check with the user that they "
            "still want this, and use the new token. Nothing was changed.",
        )
    if data.get("fingerprint") != fingerprint:
        raise IphoneError(
            errors.CONFIRM_MISMATCH,
            "The phone changed since the user saw the preview, so the token no longer applies.",
            f"Run `{preview_cmd}` without --confirm again and show the user the new "
            "preview. Nothing was changed.",
        )


def _read_pending(p) -> dict[str, Any] | None:
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def peek(udid: str, key: str, given: str | None, fingerprint: str) -> bool:
    """Whether ``given`` is the live, unexpired token for ``key`` with this
    ``fingerprint``, without using it up. For a confirm that must ask the user for
    something first (a Wi-Fi password) and should not ask when the token is stale.
    ``consume`` still checks again, under the lock, before the write."""
    if not given:
        return False
    data = _read_pending(_pending_file(udid, key))
    return bool(
        isinstance(data, dict)
        and data.get("token") == given
        and data.get("fingerprint") == fingerprint
        and float(data.get("expires", 0)) >= time.time()
    )


def discard(udid: str, key: str, given: str | None) -> None:
    """Remove the pending token for ``key`` if it is ``given``: a confirmed run that
    ended in a refusal or found nothing to do. A wrong token leaves the real one."""
    if not given:
        return
    p = _pending_file(udid, key)
    with _locked(udid):
        data = _read_pending(p)
        if data and data.get("token") == given:
            p.unlink(missing_ok=True)


@contextlib.contextmanager
def refusals_discard(udid: str, key: str, given: str | None):
    """Around the checks a confirmed run makes before ``consume``: a refusal discards
    the token, other errors leave it."""
    try:
        yield
    except IphoneError as e:
        if e.code in REFUSALS:
            # The refusal is what the caller needs to see, even if discarding fails.
            with contextlib.suppress(IphoneError, OSError):
                discard(udid, key, given)
        raise


# --------------------------------------------------------------------------- history


def cmd_history(args, ctx) -> dict[str, Any]:
    """Changes logged in actions.jsonl (app removals, settings, restarts, profiles, backups),
    newest last, at most 20."""
    udids = [ctx.udid] if ctx.udid else store.list_devices()
    rows = sorted((r for u in udids for r in read_log(u)), key=lambda r: str(r.get("time")))
    return {"root": str(store.root()), "actions": rows[-20:]}
