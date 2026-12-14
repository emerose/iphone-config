"""`layout validate`, `layout apply` and `layout restore`: the only path that writes the
Home Screen.

Every write follows the same order, and the code enforces it rather than relying on
the agent:

1. The draft (or snapshot) is checked: every item kept once (or, for an app the draft
   lists in ``app_library``, left out so it stays installed in the App Library only),
   structure and grid limits, and for apply the draft must come from the phone's latest
   snapshot. Before writing, the state built from the draft must hold exactly the
   phone's items less every copy of each listed app.
2. A confirm token must match: ``layout diff`` gives a hash token for a draft,
   ``layout restore`` without ``--confirm`` a one-time token for a snapshot (30 minutes,
   used up by its first confirmed run; ``actions.issue``). It binds the write to what
   the user was shown.
3. The connected phone must be the snapshot's phone, and its current state must be
   what the user reviewed (apply: unchanged since the snapshot; restore: unchanged since
   the token was issued).
4. The current state is saved as a snapshot and checked on disk before anything is
   written. If that fails, nothing is written.
5. One ``set_icon_state`` call. Never retried: if it fails, the phone may or may not
   have changed, and the user decides what to do next.
6. The state is read back and compared with what was written; differences are reported,
   not fixed (including listed apps iOS put back, ``app_library.put_back``). The new
   state is saved as a snapshot, and the write is logged in history.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from iphonectl import actions, confirm, device, diff, errors, layout, layout_cmds, store
from iphonectl.errors import IphoneError

SETTLE_ENV = "IPHONECTL_SETTLE_SECONDS"
DEFAULT_SETTLE = 3.0


# --------------------------------------------------------------------------- validate


def validate(draft: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Check a draft against invariants 1-4. Returns (result, snapshot)."""
    snap = layout_cmds.load_draft_snapshot(draft)
    result = layout.conservation_check(snap["layout"], draft)
    latest = store.latest_snapshot_id(snap["udid"])
    stale = latest != draft["snapshot"]
    if stale:
        result["violations"].append(
            f"The draft is based on snapshot {draft['snapshot']}, but the latest is {latest}. "
            "Run `layout read` and redo the draft from the new layout."
        )
        result["ok"] = False
    return {**result, "stale": stale, "snapshot": draft["snapshot"], "latest": latest}, snap


def cmd_validate(args, ctx) -> dict[str, Any]:
    result, _ = validate(layout_cmds._load_draft(args.draft))
    return result


# --------------------------------------------------------------------------- shared


def _settle() -> float:
    try:
        return max(0.0, float(os.environ.get(SETTLE_ENV, DEFAULT_SETTLE)))
    except ValueError:
        return DEFAULT_SETTLE


def _same_phone(s, udid: str) -> None:
    if s.ref.udid != udid:
        raise IphoneError(
            errors.WRONG_DEVICE,
            f"The connected phone ({s.ref.name}) is not the phone this layout came from.",
            "Connect the phone the snapshot was taken from, or pass --udid for it (and "
            "--allow-wifi if the user chose Wi-Fi). Nothing was written.",
        )


def _save_before(s, current: list[Any]) -> str:
    """Snapshot the phone's current state and prove it is on disk. Returns its id."""
    try:
        lay, path, _, _ = layout_cmds.snapshot_state(s, current)
        saved = store.load_snapshot(lay["snapshot"], s.ref.udid)
    except (IphoneError, OSError) as e:
        raise IphoneError(
            errors.SNAPSHOT_FAILED,
            f"Could not save the current Home Screen before writing: {e}",
            "Check that the store directory is writable (see `layout snapshots` for its root). "
            "Nothing was written.",
        ) from e
    if store.raw_hash(saved["raw"]) != store.raw_hash(current):
        raise IphoneError(
            errors.SNAPSHOT_FAILED,
            "The saved snapshot does not match the phone's current state.",
            "Run `layout read` and try again. Nothing was written.",
        )
    return lay["snapshot"]


def _write_once(s, state: list[Any], before_id: str, op: str) -> None:
    device.check_writable_state(state)
    store.append_history(
        s.ref.udid,
        {
            "time": _now(),
            "op": op,
            "status": "writing",
            "before": before_id,
            "transport": s.transport,
        },
    )
    try:
        s.set_icon_state(state)
    except IphoneError as e:
        store.append_history(
            s.ref.udid,
            {
                "time": _now(),
                "op": op,
                "status": "failed",
                "before": before_id,
                "error": e.code,
                "transport": s.transport,
            },
        )
        raise IphoneError(
            errors.WRITE_FAILED,
            f"The write did not complete ({e.code}: {e.message}). The phone may or may not "
            "have changed.",
            f"Do not retry. Run `layout read` to see the phone's state. To go back, run "
            f"`layout restore {before_id}` (without --confirm first) and show the user the "
            "changes.",
        ) from e


def _read_back(s, written: list[Any]) -> list[Any]:
    """Read the state after a write; give iOS one more moment if it has not settled."""
    wait = _settle()
    time.sleep(wait)
    after = s.icon_state()
    if after != written and wait > 0:
        time.sleep(wait)
        after = s.icon_state()
    return after


def _app_ids(state: list[Any]) -> set[str]:
    """Bundle ids of the apps anywhere in a raw state, folders opened."""
    out: set[str] = set()

    def walk(items: list[Any]) -> None:
        for it in items:
            if isinstance(it, dict) and it.get("listType") == "folder":
                for page in it.get("iconLists") or []:
                    walk(page)
            elif isinstance(it, dict) and layout.classify(it) == "app":
                out.add(layout.app_id(it))

    for page in state:
        walk(page)
    return out


def _differences(
    written: list[Any], after: list[Any], s, sent: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    if after == written:
        return []
    metrics = s.icon_metrics()
    info = {"udid": s.ref.udid, "name": s.ref.name, "ios": s.ref.ios}
    want, side = layout.from_raw(written, metrics, info, "written")
    got, got_side = layout.from_raw(after, metrics, info, "after")
    got = diff.align_opaque_ids(side, got, got_side)
    names = {**layout_cmds.display_names(got_side), **layout_cmds.display_names(side)}
    # diff's added/dropped wording is for a draft; after a write, say what iOS did.
    d = diff.diff_layouts(want, got, names, membership_lines=False)
    # "No changes" would contradict verified=false: the raw states differ only in item
    # details the layout does not show, which the fallback line below says.
    lines = [] if d.get("unchanged") else list(d.get("lines") or [])
    for r in d.get("added") or []:
        if r.get("type") == "app" and r.get("id") in sent:
            lines.append(
                f"iOS put {_who(r)} back on the Home Screen at {r['at']}, although the "
                "change sent it to the App Library."
            )
            continue
        why = (
            " (seen on iOS 27: an App Library app placed in a cell the change freed)"
            if r.get("type") == "app"
            else ""
        )
        lines.append(f"iOS added {_who(r)} at {r['at']}{why}.")
    for r in d.get("dropped") or []:
        lines.append(f"Missing after the write: {_who(r)} (was at {r['was_at']}).")
    return lines or ["The phone's state differs from what was written in item details."]


def _who(r: dict[str, Any]) -> str:
    """An added or dropped item from a diff, with its kind unless it is an app."""
    name = diff.quote(r.get("label"))
    return name if r.get("type", "app") == "app" else f"{r['type']} {name}"


def restore_lines(d: dict[str, Any]) -> tuple[list[str], str | None]:
    """Reword a restore diff's added/dropped items as what the restore does to them.

    ``d`` comes from ``diff_layouts(..., membership_lines=False)``, so its lines hold
    no wording for added or dropped items; this adds it. Apps not in the snapshot leave
    the Home Screen but stay installed (App Library). Widgets, stacks and web clips not
    in the snapshot are removed, with their settings. An opaque item in both lists with
    the same kind and label changed since the snapshot (resized or reconfigured): it
    goes back to its saved version.
    """
    lines = list(d.get("lines") or [])
    dropped, added = list(d.get("dropped") or []), list(d.get("added") or [])
    changed = []
    for r in list(dropped):
        if r.get("type") == "app":
            continue
        twin = next(
            (
                x
                for x in added
                if (x.get("type"), x.get("label")) == (r.get("type"), r.get("label"))
            ),
            None,
        )
        if twin:
            dropped.remove(r)
            added.remove(twin)
            changed.append(r)
    apps_off = [r for r in dropped if r.get("type") == "app"]
    other_off = [r for r in dropped if r.get("type") != "app"]
    apps_on = [r for r in added if r.get("type") == "app"]
    other_on = [r for r in added if r.get("type") != "app"]
    if changed:
        lines.append(
            "Changed since the snapshot; goes back to its saved version: "
            + ", ".join(_who(r) for r in changed)
            + "."
        )
    if apps_off:
        lines.append(
            "Leaves the Home Screen (stays installed, in the App Library): "
            + ", ".join(_who(r) for r in apps_off)
            + "."
        )
    if other_off:
        lines.append(
            "Removed from the Home Screen, with its settings: "
            + ", ".join(_who(r) for r in other_off)
            + "."
        )
    if apps_on:
        lines.append(
            "Back onto the Home Screen, if still installed (from the App Library): "
            + ", ".join(_who(r) for r in apps_on)
            + "."
        )
    if other_on:
        lines.append(
            "Back onto the Home Screen as saved in the snapshot: "
            + ", ".join(_who(r) for r in other_on)
            + "."
        )
    warning = None
    if apps_off or other_off:
        parts = []
        if apps_off:
            parts.append(
                f"{len(apps_off)} app(s) on the phone now are not in the snapshot; restoring "
                "takes them off the Home Screen (on iOS 27 they went to the App Library, "
                "still installed)"
            )
        if other_off:
            parts.append(
                f"{len(other_off)} widget(s), stack(s) or web clip(s) are not in the snapshot; "
                "restoring removes them and their settings"
            )
        warning = "; ".join(parts) + ". Tell the user before they confirm."
    return lines, warning


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _finish(s, op: str, written: list[Any], before_id: str, extra: dict[str, Any]):
    """Read back and report. The write has been sent: never raise from here, so the
    caller always gets the undo snapshot and is never invited to write again."""
    try:
        return _verify(s, op, written, before_id, extra)
    except Exception as e:  # noqa: BLE001 - the write was sent: report, never raise
        code = getattr(e, "code", None) or type(e).__name__
        with contextlib.suppress(OSError):
            store.append_history(
                s.ref.udid,
                {
                    "time": _now(),
                    "op": op,
                    "status": "unverified",
                    "before": before_id,
                    "error": code,
                    "transport": s.transport,
                },
            )
        return {
            "written": True,
            "verified": None,
            "differences": [],
            "before_snapshot": before_id,
            "undo": f"layout restore {before_id}",
            "hidden_pages": layout.HIDDEN_PAGES_NOTE,
            "note": f"The write was sent, but reading the phone back failed ({code}). "
            "Do not apply again. Reconnect and unlock the phone, run `layout read` to see "
            "its state, and show it to the user.",
        }


def _verify(s, op: str, written: list[Any], before_id: str, extra: dict[str, Any]):
    after = _read_back(s, written)
    verified = after == written
    sent = extra.get("app_library") or []
    differences = _differences(written, after, s, set(sent))
    back = sorted(set(sent) & _app_ids(after)) if sent else []
    after_lay, _, _, _ = layout_cmds.snapshot_state(s, after)
    after_id = after_lay["snapshot"]
    store.append_history(
        s.ref.udid,
        {
            "time": _now(),
            "op": op,
            "status": "verified" if verified else "differs",
            "before": before_id,
            "after": after_id,
            "transport": s.transport,
            **{k: v for k, v in extra.items() if k in ("draft_sha", "restored")},
            **({"app_library": len(sent), "put_back": len(back)} if sent else {}),
        },
    )
    out = {
        "written": True,
        "verified": verified,
        "differences": differences,
        "before_snapshot": before_id,
        "after_snapshot": after_id,
        "undo": f"layout restore {before_id}",
        "hidden_pages": layout.HIDDEN_PAGES_NOTE,
    }
    if sent:
        out["app_library"] = {"sent": len(sent), "put_back": back}
    if not verified:
        if back:
            others = len(differences) - len(back)
            out["note"] = (
                f"iOS put {len(back)} of the {len(sent)} app(s) sent to the App Library back "
                "on the Home Screen"
                + (f", and {others} other difference(s) remain" if others > 0 else "")
                + ". Nothing was retried. Show the differences to the user. To send them back, "
                "touch and hold each one, then Remove App > Remove from Home Screen."
            )
        else:
            out["note"] = (
                "The phone did not end up exactly as written (iOS may have reflowed icons). "
                "Nothing was retried. Show the differences to the user."
            )
    return out


# --------------------------------------------------------------------------- apply


def cmd_apply(args, ctx) -> dict[str, Any]:
    draft = layout_cmds._load_draft(args.draft)
    result, snap = validate(draft)
    if result["stale"]:
        raise IphoneError(
            errors.STALE_DRAFT,
            f"The draft is based on snapshot {draft['snapshot']}, not the latest "
            f"({result['latest']}).",
            "Run `layout read`, redo the draft from the new layout, then diff and confirm "
            "again. Nothing was written.",
        )
    if not result["ok"]:
        shown = "; ".join(result["violations"][:5])
        raise IphoneError(
            errors.INVALID_DRAFT,
            f"The draft fails validation: {shown}",
            "Run `layout validate` and fix every violation. Nothing was written.",
        )
    token = confirm.apply_token(draft)
    if not args.confirm:
        raise IphoneError(
            errors.CONFIRM_REQUIRED,
            "`layout apply` needs --confirm with the token from `layout diff`.",
            "Run `layout diff` on this draft, show the user the changes and the preview, "
            "and only after an explicit yes run apply with --confirm <token>.",
        )
    if args.confirm != token:
        raise IphoneError(
            errors.CONFIRM_MISMATCH,
            "The confirm token does not match this draft; it changed after `layout diff`.",
            "Run `layout diff` again, show the user the new changes, and confirm again. "
            "Nothing was written.",
        )

    s = ctx.session()
    _same_phone(s, snap["udid"])
    current = s.icon_state()
    if store.raw_hash(current) != store.raw_hash(snap["raw"]):
        raise IphoneError(
            errors.PHONE_CHANGED,
            "The Home Screen changed on the phone since the snapshot this draft is based on.",
            "Run `layout read` and redo the draft; applying now would undo the user's "
            "changes. Nothing was written.",
        )

    new_raw = layout.to_raw(draft, snap["sidecar"])
    # Belt and braces: the state about to be written must hold exactly the phone's
    # current items, byte for byte, only rearranged, less the apps the draft sends to
    # the App Library (every copy of each, and nothing else).
    library = layout.library_ids(draft)
    expected = raw_items(current)
    for app in library:
        for raw in snap["sidecar"]["apps"].get(app) or []:
            expected[store.dump_plist(raw)] -= 1
    if any(n < 0 for n in expected.values()) or raw_items(new_raw) != +expected:
        raise IphoneError(
            errors.INTERNAL,
            "The state built from the draft does not hold exactly the phone's current items.",
            "This is a bug in iphonectl. Nothing was written.",
        )
    if new_raw == current:
        return {
            "written": False,
            "verified": True,
            "differences": [],
            "note": "The draft matches the phone already; nothing to write.",
            "before_snapshot": snap["meta"]["id"],
        }

    before_id = _save_before(s, current)
    draft_sha = hashlib.sha256(confirm.canonical(draft).encode()).hexdigest()[:16]
    _write_once(s, new_raw, before_id, "apply")
    extra: dict[str, Any] = {"draft_sha": draft_sha}
    if library:
        extra["app_library"] = library
    return _finish(s, "apply", new_raw, before_id, extra)


def raw_items(state: list[Any]) -> Counter[bytes]:
    """Multiset of every app and opaque item in a raw state, folders opened, as plist bytes.

    Folder metadata is left out: folders may be created, renamed or dissolved.
    """
    out: Counter[bytes] = Counter()

    def walk(items: list[Any]) -> None:
        for it in items:
            if isinstance(it, dict) and it.get("listType") == "folder":
                for page in it.get("iconLists") or []:
                    walk(page)
            else:
                out[store.dump_plist(it)] += 1

    for page in state:
        walk(page)
    return out


# --------------------------------------------------------------------------- restore


def restore_key(snapshot_id: str) -> str:
    """The pending-token target for restoring ``snapshot_id`` (``actions.issue``)."""
    return f"restore:{snapshot_id}"


def cmd_restore(args, ctx) -> dict[str, Any]:
    snap = store.load_snapshot(args.snapshot, ctx.udid or None)
    target = snap["raw"]
    s = ctx.session()
    _same_phone(s, snap["udid"])
    udid = s.ref.udid
    key = restore_key(args.snapshot)
    preview_cmd = f"layout restore {args.snapshot}"
    current = s.icon_state()
    current_sha = store.raw_hash(current)
    if current_sha == store.raw_hash(target):
        # Nothing to do: a token given for this restore is used up too.
        actions.discard(udid, key, args.confirm)
        return {
            "written": False,
            "unchanged": True,
            "note": f"The phone already matches snapshot {args.snapshot}; nothing to restore.",
        }
    device.check_writable_state(target)
    fp = confirm.restore_fingerprint(args.snapshot, current_sha)
    if not args.confirm:
        current_lay, _, _, apps = layout_cmds.snapshot_state(s, current)
        # Preview exactly what will be written: the raw state, not the stored layout.json.
        # Label it with the same app info as the current layout, so a widget that only
        # changed size pairs up with its saved version instead of reading as removed.
        info = {"udid": udid, "name": s.ref.name, "ios": s.ref.ios}
        metrics = s.icon_metrics()
        target_lay, side = layout.from_raw(target, metrics, info, args.snapshot, apps)
        _, cur_side = layout.from_raw(current, metrics, info, "current", apps)
        target_lay = diff.align_opaque_ids(cur_side, target_lay, side)
        names = {**layout_cmds.display_names(cur_side), **layout_cmds.display_names(side)}
        d = diff.diff_layouts(current_lay, target_lay, names, membership_lines=False)
        d["lines"], warning = restore_lines(d)
        token, expires = actions.issue(udid, key, fp)
        out = {
            "written": False,
            "snapshot": args.snapshot,
            "current_snapshot": current_lay["snapshot"],
            "diff": d,
            "hidden_pages": layout.HIDDEN_PAGES_NOTE,
            "token": token,
            "expires": expires,
            "next": "Show the user these changes. Only after an explicit yes, run "
            f"`layout restore {args.snapshot} --confirm {token}` (within 30 minutes; the "
            "token works once).",
        }
        if warning:
            out["warning"] = warning
        return out
    # Snapshot before using up the token (as `apps uninstall` does): a read or store
    # failure here leaves the user's yes valid, since nothing was written.
    before_id = _save_before(s, current)
    actions.consume(udid, key, args.confirm, fp, preview_cmd)
    _write_once(s, target, before_id, "restore")
    return _finish(s, "restore", target, before_id, {"restored": args.snapshot})
