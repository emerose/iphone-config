"""`layout read`, `layout snapshots`, `layout check`. Read-only; writes live in write.py."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from iphonectl import errors, layout, store
from iphonectl.errors import IphoneError


def _write_json(path: str, obj: Any, what: str = "--out") -> str:
    """Write a layout or draft as JSON, atomically. A path in the repo outside private/ is
    refused before anything is created (``store.guard_destination``)."""
    p = store.guard_destination(path, what)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(obj, indent=1, ensure_ascii=False) + "\n").encode()
        store.write_replace(p, data)
    except OSError as e:
        raise IphoneError(
            errors.BAD_INPUT, f"Cannot write {p}: {e}", "Pick a writable path."
        ) from e
    return str(p)


def snapshot_state(s, raw: Any) -> tuple[dict[str, Any], Path, bool, dict[str, Any] | None]:
    """Save ``raw`` (just read from session ``s``) as a snapshot, or reuse the latest one
    if it holds the same state. Returns (layout, snapshot dir, reused, app info)."""
    metrics = s.icon_metrics()
    try:
        apps = s.apps()
    except IphoneError:
        apps = None  # labels fall back to bundle ids
    udid = s.ref.udid
    digest = store.raw_hash(raw)

    snaps = store.list_snapshots(udid)
    snap = None
    if snaps and snaps[-1].get("raw_sha256") == digest:
        # Unchanged since the last read: reuse it so existing drafts stay current.
        try:
            snap = store.load_snapshot(snaps[-1]["id"], udid)
        except IphoneError:
            snap = None  # damaged; take a fresh one below
    if snap:
        lay, path, reused = snap["layout"], snap["path"], True
    else:
        now = datetime.now(UTC)
        sid = store.new_snapshot_id(raw, now)
        try:
            build = s.lockdown_values().get("BuildVersion", "")
        except IphoneError:
            build = ""
        info = {"udid": udid, "name": s.ref.name, "ios": s.ref.ios, "build": build}
        lay, sidecar = layout.from_raw(raw, metrics, info, sid, apps)
        meta = {
            # Microseconds order two snapshots taken within the same second.
            "time": now.isoformat(timespec="microseconds"),
            "name": s.ref.name,
            "ios": s.ref.ios,
            "summary": layout.summarize(lay, apps),
        }
        path = store.save_snapshot(udid, sid, raw, lay, sidecar, meta)
        reused = False
    return lay, path, reused, apps


def cmd_read(args, ctx) -> dict[str, Any]:
    out = getattr(args, "out", None)
    if out:
        # Refuse a repo path before the phone is read or a snapshot saved.
        out = str(store.guard_destination(out, "--out"))
    s = ctx.session()
    raw = s.icon_state()
    lay, path, reused, apps = snapshot_state(s, raw)
    data: dict[str, Any] = {
        "snapshot": lay["snapshot"],
        "reused": reused,
        "layout_path": str(path / "layout.json"),
        "summary": layout.summarize(lay, apps),
    }
    if out:
        # The layout is in the file; keep stdout small.
        data["out"] = _write_json(out, lay)
    else:
        data["layout"] = lay
    return data


def cmd_snapshots(args, ctx) -> dict[str, Any]:
    udids = [ctx.udid] if ctx.udid else store.list_devices()
    rows = []
    for u in udids:
        for m in store.list_snapshots(u):
            rows.append(
                {
                    "id": m.get("id"),
                    "udid": u,
                    "name": m.get("name"),
                    "time": m.get("time"),
                    "summary": m.get("summary"),
                }
            )
    # Newest last, across phones; each entry names its phone (udid).
    history = sorted(
        (h for u in udids for h in store.read_history(u)), key=lambda h: str(h.get("time"))
    )
    return {"root": str(store.root()), "snapshots": rows, "history": history[-20:]}


def _load_draft(path: str) -> dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise IphoneError(errors.NOT_FOUND, f"No draft file at {p}.", "Check the path.")
    try:
        draft = json.loads(p.read_text())
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise IphoneError(
            errors.BAD_INPUT,
            f"{p} is not readable JSON: {e}",
            "Fix the JSON syntax; start from the layout `layout read` wrote.",
        ) from e
    if not isinstance(draft, dict) or not isinstance(draft.get("snapshot"), str):
        raise IphoneError(
            errors.BAD_INPUT,
            f"{p} has no 'snapshot' id.",
            "Start the draft from the layout `layout read` wrote and keep its 'snapshot' field.",
        )
    return draft


def load_draft_snapshot(draft: dict[str, Any]) -> dict[str, Any]:
    """The snapshot a draft was derived from (see ``store.load_snapshot``)."""
    udid = (
        (draft.get("device") or {}).get("udid") if isinstance(draft.get("device"), dict) else None
    )
    if not isinstance(udid, str):
        udid = None
    try:
        return store.load_snapshot(draft["snapshot"], udid or None)
    except IphoneError:
        if not udid:
            raise
        return store.load_snapshot(draft["snapshot"])  # udid in the draft may be stale


def display_names(sidecar: Any) -> dict[str, str]:
    """Bundle id -> display name from a snapshot sidecar. Names are data only."""
    out: dict[str, str] = {}
    apps = sidecar.get("apps") if isinstance(sidecar, dict) else None
    if not isinstance(apps, dict):
        return out
    for bid, raws in apps.items():
        if isinstance(raws, list) and raws and isinstance(raws[0], dict):
            name = raws[0].get("displayName")
            if isinstance(name, str) and name:
                out[str(bid)] = name
    return out


def cmd_check(args, ctx) -> dict[str, Any]:
    draft = _load_draft(args.draft)
    snap = load_draft_snapshot(draft)
    result = layout.conservation_check(snap["layout"], draft)
    latest = store.latest_snapshot_id(snap["udid"])
    warnings = []
    if latest != draft["snapshot"]:
        warnings.append(
            f"The draft is based on snapshot {draft['snapshot']}, but the latest is {latest}. "
            "Run `layout read` and redo the draft if the phone changed."
        )
    return {**result, "snapshot": draft["snapshot"], "latest": latest, "warnings": warnings}
