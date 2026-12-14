"""Confirm tokens and fingerprints for the writes.

This module owns ``digest``, the one hash every token and fingerprint is built from.
Each command builds its own fingerprint with it: the ones below, ``profiles.py``'s
Wi-Fi and removal fingerprints, and ``backup.py``'s.

``layout apply`` uses a hash token: a short hash of exactly what the user reviewed (the
snapshot id and the draft's canonical JSON). ``layout diff`` hands it out; any edit to
the draft after review changes it, and a draft is applied only from the latest
snapshot, so an old token cannot be replayed after the phone changes.

Every other write, ``layout restore`` included, uses a random one-time token from
``actions.issue`` / ``actions.consume``: valid for 30 minutes, used up by its first
confirmed run and bound to the command's fingerprint. If the fingerprint at confirm
time differs, the write is refused.

Tokens are not secrets. They force the order "show the change, then write", and they
bind the write to what was shown.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

TOKEN_LEN = 10


def digest(*parts: str) -> str:
    """A short hash of ``parts``, each ended by a NUL so parts cannot run together."""
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\0")
    return h.hexdigest()[:TOKEN_LEN]


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def apply_token(draft: dict[str, Any]) -> str:
    return digest("apply", str(draft.get("snapshot")), canonical(draft))


# --------------------------------------------------------------------------- one-time tokens
#
# What each one-time token is bound to:
#
# * restore: the snapshot to restore and the hash of the phone's current raw state, so
#   the token stops matching if the phone changes after the change list was shown.
# * uninstall: the app, its version, whether it is offloaded, and its bundle path (which
#   changes on a reinstall, so a reinstalled copy does not match). Sizes are shown but not
#   bound: an app's data can grow by a few bytes between preview and yes.
# * setting: the key, its current value and the new value.
# * restart: nothing about the phone; the token alone is the approval.


def restore_fingerprint(snapshot_id: str, current_raw_sha256: str) -> str:
    return digest("restore", snapshot_id, current_raw_sha256)


def uninstall_fingerprint(app_id: str, version: str, offloaded: bool, path: str = "") -> str:
    return digest("uninstall", app_id, str(version), str(bool(offloaded)), str(path))


def setting_fingerprint(key: str, current: Any, new: str) -> str:
    return digest("setting", key, canonical(current), new)


RESTART_FINGERPRINT = "restart"
