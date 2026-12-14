"""Swipe-cost estimate for a simplified layout, given per-app usage.

Cost of reaching an app: Dock and page one 0, each further page +1, inside a folder +1,
and +1 per folder page beyond the first. The layout's total is the sum of
launches x cost over the usage window: an estimate of swipes and taps spent.
Apps not on the Home Screen (App Library or search only) are not scored.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from iphonectl import errors, store, usage
from iphonectl.errors import IphoneError

TOP = 15


def app_costs(layout: dict[str, Any]) -> dict[str, int]:
    """Map each app id on the Home Screen to its cost. An app placed twice keeps the lower."""
    costs: dict[str, int] = {}

    def place(item: Any, cost: int) -> None:
        if isinstance(item, str):
            costs[item] = min(cost, costs.get(item, cost))
        elif isinstance(item, dict) and "folder" in item:
            fpages = item.get("pages")
            for fpage, items in enumerate(fpages if isinstance(fpages, list) else []):
                for sub in items if isinstance(items, list) else []:
                    place(sub, cost + 1 + fpage)
        # Opaque items (widgets, stacks, web clips) have no bundle id to score.

    for item in layout.get("dock", []):
        place(item, 0)
    for page_index, page in enumerate(layout.get("pages", [])):
        for item in page:
            place(item, page_index)
    return costs


def cost(layout: dict[str, Any], usage_by_app: dict[str, dict[str, Any]]) -> dict[str, Any]:
    costs = app_costs(layout)
    rows = []
    for app, c in costs.items():
        launches = usage_by_app.get(app, {}).get("launches", 0)
        if launches:
            rows.append({"id": app, "launches": launches, "cost": c, "weighted": launches * c})
    rows.sort(key=lambda r: (-r["weighted"], -r["launches"], r["id"]))
    off_screen = sum(u.get("launches", 0) for a, u in usage_by_app.items() if a not in costs)
    return {
        "total": sum(r["weighted"] for r in rows),
        "top": [r for r in rows if r["weighted"]][:TOP],
        "launches_scored": sum(r["launches"] for r in rows),
        "launches_off_home_screen": off_screen,
    }


def compare(
    before: dict[str, Any], after: dict[str, Any], usage_by_app: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Apps whose weighted cost changes most between two layouts.

    An app on the Home Screen in only one of them has no cost on the other side, so its
    delta is None (not a saving or a loss); those come first so they are not missed.
    """
    cb, ca = app_costs(before), app_costs(after)
    changes = []
    for app in set(cb) | set(ca):
        launches = usage_by_app.get(app, {}).get("launches", 0)
        if not launches or cb.get(app) == ca.get(app):
            continue
        b, a = cb.get(app), ca.get(app)
        delta = launches * (a - b) if a is not None and b is not None else None
        changes.append(
            {"id": app, "launches": launches, "before_cost": b, "after_cost": a, "delta": delta}
        )
    changes.sort(key=lambda r: (r["delta"] is not None, -abs(r["delta"] or 0), r["id"]))
    return changes[:TOP]


# --------------------------------------------------------------------------- command


def _load_json(path: Path, what: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as e:
        raise IphoneError(errors.NOT_FOUND, f"No {what} at {path}.", "Check the path.") from e
    except (OSError, ValueError) as e:
        raise IphoneError(
            errors.BAD_INPUT,
            f"Cannot read {what} {path}: {e}",
            "Pass a JSON file in the simplified layout format.",
        ) from e
    pages = data.get("pages") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("dock"), list)
        or not isinstance(pages, list)
        or not all(isinstance(p, list) for p in pages)
    ):
        raise IphoneError(
            errors.BAD_INPUT,
            f"{path} is not a simplified layout.",
            "A layout has a 'dock' list and 'pages' as a list of lists; "
            "start from `layout read --out`.",
        )
    return data


def _snapshot_layout(snapshot_id: str, udid: str | None) -> dict[str, Any]:
    """The stored layout of a snapshot. store.py validates ids, so nothing escapes the store."""
    try:
        _, path = store.find_snapshot(snapshot_id, udid)
    except IphoneError:
        if not udid:
            raise
        _, path = store.find_snapshot(snapshot_id)  # the draft's udid may be stale or bad
    return _load_json(path / "layout.json", "snapshot layout")


def _hint(ctx, draft: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Device hint from the connected phone, else from the draft's device block."""
    dev = draft.get("device") if isinstance(draft.get("device"), dict) else {}
    hint, warning = usage.device_hint(ctx)
    if hint and (not dev.get("udid") or hint.get("udid") == dev.get("udid")):
        return hint, []
    if dev.get("build") or dev.get("name"):
        msg = (
            "the draft's phone is not connected; matching usage by the OS build recorded "
            "in the draft, which changes when the phone updates"
            if dev.get("build")
            else "the draft's phone is not connected and the draft records no OS build; "
            "connect the phone to match its usage"
        )
        return {
            "udid": dev.get("udid"),
            "name": dev.get("name"),
            "model": None,
            "build": dev.get("build") or None,
        }, [msg]
    return hint, [warning] if warning else []


def cmd_score(args, ctx) -> dict[str, Any]:
    draft = _load_json(Path(args.draft).expanduser(), "draft")
    snapshot_id = draft.get("snapshot")
    if not snapshot_id or not isinstance(snapshot_id, str):
        raise IphoneError(
            errors.BAD_INPUT,
            "The draft names no snapshot.",
            "Keep the 'snapshot' field from the layout the draft was made from.",
        )
    dev = draft.get("device") if isinstance(draft.get("device"), dict) else {}
    draft_udid = dev.get("udid") if isinstance(dev.get("udid"), str) else None
    current = _snapshot_layout(snapshot_id, ctx.udid or draft_udid)

    hint, warnings = _hint(ctx, draft)
    result = usage.get_usage(args.days, hint)
    if not result["available"]:
        return {"available": False, "reason": result["reason"], "tried": result["tried"]}
    u = result["usage"]
    before, after = cost(current, u), cost(draft, u)
    dropped = sorted(a for a in set(app_costs(current)) - set(app_costs(draft)) if a in u)
    if dropped:
        warnings.append(
            f"{len(dropped)} used apps on the snapshot's Home Screen are not in the draft "
            f"({', '.join(dropped[:10])}); their launches are not scored, so the totals "
            "are not comparable. Run `layout check` on the draft."
        )
    return {
        "available": True,
        "source": result["source"],
        "days": args.days,
        "snapshot": snapshot_id,
        "device_filter": result["device_filter"],
        "before": before,
        "after": after,
        "delta": after["total"] - before["total"],
        "top_changes": compare(current, draft, u),
        "warnings": usage.warnings_with(result, *warnings),
    }
