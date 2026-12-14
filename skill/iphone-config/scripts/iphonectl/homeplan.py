"""`layout inventory` and `layout build`: the Home Screen cleanup workflow. Read-only.

``layout inventory`` joins the latest Home Screen read, the app list (with sizes) and
Screen Time usage into one row per Home Screen app, so the agent can triage apps by use.

``layout build PLAN --out DRAFT`` turns a plan file (themed pages, purpose-named folders,
room for widgets, deletion candidates) into a draft of the latest snapshot. The draft
keeps every item exactly once, as ``layout check`` requires; anything the plan leaves
undecided is reported, and nothing is written, until the plan places it. The draft then
goes through the usual ``layout validate`` / ``diff`` / ``apply`` path.

Names, categories and folder names come from the phone or the plan: they are data.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from iphonectl import apps as apps_mod
from iphonectl import errors, layout, layout_cmds, store, usage
from iphonectl.errors import IphoneError

WIDGET_KINDS = ("widget", "stack")
DEFAULT_REVIEW = {
    "prefix": "Delete? ",
    "defunct_name": "Defunct",
    "groups": {"Games": ["Games"], "Other": "*"},
}
TOP = 20


# --------------------------------------------------------------------------- reading


def _read_all(ctx, days: int) -> dict[str, Any]:
    """The latest layout (a snapshot, as `layout read` takes it), the app inventory with
    sizes, and usage for the connected phone."""
    s = ctx.session()
    raw = s.icon_state()  # first: it opens lockdown outside a coroutine (see apps.cmd_list)
    lay, path, reused, raw_apps = layout_cmds.snapshot_state(s, raw)
    inv = apps_mod.inventory(raw_apps or s.apps(), raw)
    apps_mod.add_sizes(inv, s.app_sizes())
    hint, warning = usage.device_hint(ctx)
    result = usage.get_usage(days, hint)
    return {
        "layout": lay,
        "layout_path": str(path / "layout.json"),
        "reused": reused,
        "apps": {a["id"]: a for a in inv},
        "usage": result.get("usage") or {},
        "usage_meta": _usage_meta(result, warning, days),
    }


def _usage_meta(result: dict[str, Any], warning: str | None, days: int) -> dict[str, Any]:
    if not result["available"]:
        return {"available": False, "reason": result["reason"]}
    return {
        "available": True,
        "source": result["source"],
        "days": days,
        "coverage_days": result["coverage_days"],
        "device_filter": result["device_filter"],
        "warnings": usage.warnings_with(result, warning),
    }


def placements(lay: dict[str, Any]) -> dict[str, str]:
    """App id -> where it is now: ``dock``, ``p3`` or ``p3/<folder name>``."""
    where: dict[str, str] = {}

    def walk(items: list[Any], loc: str) -> None:
        for it in items:
            if isinstance(it, str):
                where.setdefault(it, loc)
            elif isinstance(it, dict) and "folder" in it:
                for page in it.get("pages") or []:
                    for sub in page:
                        if isinstance(sub, str):
                            where.setdefault(sub, f"{loc}/{it['folder']}")

    walk(lay.get("dock") or [], "dock")
    for n, page in enumerate(lay.get("pages") or [], 1):
        walk(page, f"p{n}")
    return where


def inventory_rows(
    lay: dict[str, Any], apps: dict[str, dict[str, Any]], use: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """One row per Home Screen app, most launched first, then by name."""
    rows = []
    for app_id, loc in placements(lay).items():
        a = apps.get(app_id, {})
        u = use.get(app_id, {})
        rows.append(
            {
                "id": app_id,
                "name": a.get("name") or app_id,
                "launches": u.get("launches", 0),
                "minutes": round(u.get("minutes", 0) or 0, 1),
                "category": a.get("category"),
                "type": a.get("type"),
                "offloaded": bool(a.get("offloaded")),
                "total_mb": a.get("total_mb"),
                "data_mb": a.get("data_mb"),
                "place": loc,
            }
        )
    rows.sort(key=lambda r: (-r["launches"], str(r["name"]).casefold(), r["id"]))
    return rows


def cmd_inventory(args, ctx) -> dict[str, Any]:
    out = getattr(args, "out", None)
    if out:
        out = str(store.guard_destination(out, "--out"))  # before the phone is read
    got = _read_all(ctx, args.days)
    rows = inventory_rows(got["layout"], got["apps"], got["usage"])
    data: dict[str, Any] = {
        "snapshot": got["layout"]["snapshot"],
        "reused": got["reused"],
        "usage": got["usage_meta"],
        "counts": {
            "home_screen_apps": len(rows),
            "used": sum(1 for r in rows if r["launches"]),
            "offloaded": sum(1 for r in rows if r["offloaded"]),
            "offloaded_unused": sum(1 for r in rows if r["offloaded"] and not r["launches"]),
            "system": sum(1 for r in rows if r["type"] == "system"),
        },
    }
    if out:
        data["out"] = layout_cmds._write_json(out, {"snapshot": data["snapshot"], "rows": rows})
        data["top"] = rows[:TOP]
    else:
        data["rows"] = rows
    return data


# --------------------------------------------------------------------------- the plan


def _bad_plan(message: str) -> IphoneError:
    return IphoneError(
        errors.BAD_INPUT,
        f"Plan: {message}",
        "Fix the plan file; its format is in references/home-cleanup.md, 'Plan file'.",
    )


def _ids(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise _bad_plan(f"{where} must be a list of bundle ids.")
    return value


def load_plan(path: str) -> dict[str, Any]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise IphoneError(errors.NOT_FOUND, f"No plan file at {p}.", "Check the path.")
    try:
        plan = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise _bad_plan(f"{p} is not readable JSON: {e}") from e
    return check_plan(plan)


def check_plan(plan: Any) -> dict[str, Any]:
    """Raise BAD_INPUT unless the plan has the documented shape; return it normalised."""
    if not isinstance(plan, dict):
        raise _bad_plan("the top level must be an object.")
    dock = plan.get("dock", "keep")
    if dock != "keep":
        _ids(dock, "dock")
    page1 = plan.get("page1", {"apps": "auto"})
    if not isinstance(page1, dict):
        raise _bad_plan("page1 must be an object.")
    if page1.get("apps", "auto") != "auto":
        _ids(page1["apps"], "page1.apps")
    folders = plan.get("folders", {})
    if not isinstance(folders, dict):
        raise _bad_plan("folders must be an object of folder name -> bundle ids.")
    for name, ids in folders.items():
        if not name.strip():
            raise _bad_plan("a folder name is empty.")
        _ids(ids, f"folders[{name!r}]")
    _ids(plan.get("defunct", []), "defunct")
    _ids(plan.get("app_library", []), "app_library")
    pages = plan.get("pages", [])
    if not isinstance(pages, list) or not pages:
        raise _bad_plan("pages must be a non-empty list of page objects.")
    for n, pg in enumerate(pages, 2):
        if not isinstance(pg, dict) or not isinstance(pg.get("title"), str):
            raise _bad_plan(f"page {n} must be an object with a 'title'.")
        _ids(pg.get("apps", []), f"page {pg['title']!r} apps")
        fl = pg.get("folders", [])
        if not isinstance(fl, list) or not all(isinstance(x, str) for x in fl):
            raise _bad_plan(f"page {pg['title']!r} folders must be a list of folder names.")
        wc = pg.get("widget_cells", 0)
        if isinstance(wc, bool) or not isinstance(wc, int) or wc < 0:
            raise _bad_plan(f"page {pg['title']!r} widget_cells must be 0 or more.")
    review = plan.get("review", DEFAULT_REVIEW)
    if not isinstance(review, dict) or not isinstance(review.get("groups", {}), dict):
        raise _bad_plan("review must be an object with 'groups'.")
    for g, cats in review.get("groups", {}).items():
        if cats != "*" and (
            not isinstance(cats, list) or not all(isinstance(c, str) for c in cats)
        ):
            raise _bad_plan(f"review group {g!r} must be a list of categories or '*'.")
    mf = plan.get("min_folder", 2)
    if isinstance(mf, bool) or not isinstance(mf, int) or mf < 1:
        raise _bad_plan("min_folder must be 1 or more.")
    return plan


def _cells(item: Any) -> int:
    if isinstance(item, dict) and "opaque" in item:
        m = re.fullmatch(r"(\d+)x(\d+)", str(item.get("size") or ""))
        if m:
            return int(m.group(1)) * int(m.group(2))
    return 1


def build(
    lay: dict[str, Any],
    apps: dict[str, dict[str, Any]],
    use: dict[str, dict[str, Any]],
    plan: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The draft (or None) and a report. ``report["problems"]`` lists every reason the
    plan cannot be built; with any problem there is no draft."""
    grid = lay["device"]["grid"]
    page_cap = grid["cols"] * grid["rows"]
    fcap = grid["folder_cols"] * grid["folder_rows"]
    max_fpages = grid.get("folder_max_pages") or 15
    min_folder = plan.get("min_folder", 2)
    problems: list[str] = []
    warnings: list[str] = []

    order: list[str] = []
    opaque: list[tuple[dict[str, Any], int]] = []  # item, page (0 = dock)

    def walk(items: list[Any], page: int) -> None:
        for it in items:
            if isinstance(it, str):
                order.append(it)
            elif isinstance(it, dict) and "folder" in it:
                for fp in it.get("pages") or []:
                    walk(fp, page)
            elif isinstance(it, dict) and "opaque" in it:
                opaque.append((it, page))

    walk(lay["dock"], 0)
    for n, page in enumerate(lay["pages"], 1):
        walk(page, n)
    all_apps = list(dict.fromkeys(order))
    on_screen = set(all_apps)

    def name(a: str) -> str:
        return str(apps.get(a, {}).get("name") or a)

    def launches(a: str) -> int:
        return int(use.get(a, {}).get("launches", 0) or 0)

    def rank(ids: list[str]) -> list[str]:
        return sorted(ids, key=lambda a: (-launches(a), name(a).casefold(), a))

    def known(ids: list[str], where: str) -> None:
        for a in ids:
            if a not in on_screen:
                problems.append(
                    f"{where}: {a} is not on the Home Screen (App Library-only or mistyped)"
                )

    def folder(fname: str, ids: list[str]) -> dict[str, Any]:
        ids = rank(ids)
        pages = [ids[i : i + fcap] for i in range(0, len(ids), fcap)]
        if len(pages) > max_fpages:
            problems.append(f"folder {fname!r} needs {len(pages)} pages (max {max_fpages})")
        return {"folder": fname, "pages": pages}

    folders: dict[str, list[str]] = plan.get("folders", {})
    defunct: list[str] = plan.get("defunct", [])
    owner: dict[str, str] = {}
    for fname, ids in folders.items():
        known(ids, f"folder {fname!r}")
        for a in ids:
            if a in owner:
                problems.append(f"{a} ({name(a)}) is in folder {owner[a]!r} and {fname!r}")
            owner[a] = fname
    known(defunct, "defunct")
    for a in defunct:
        if a in owner:
            problems.append(f"{a} ({name(a)}) is both defunct and in folder {owner[a]!r}")
    # Apps to send to the App Library: off the Home Screen, still installed.
    library: list[str] = list(dict.fromkeys(plan.get("app_library", [])))
    known(library, "app_library")
    for a in library:
        if a in owner:
            problems.append(f"{a} ({name(a)}) is in folder {owner[a]!r} and in app_library")
        if a in defunct:
            problems.append(f"{a} ({name(a)}) is both defunct and in app_library")

    dock = list(lay["dock"]) if plan.get("dock", "keep") == "keep" else list(plan["dock"])
    if plan.get("dock", "keep") != "keep":
        known(dock, "dock")
        if len(dock) > grid["dock"]:
            problems.append(f"the Dock holds {grid['dock']}, the plan gives {len(dock)}")

    themed = plan["pages"]
    for p in themed:
        known(p.get("apps", []), f"page {p['title']!r}")

    # Page 1: its widgets and stacks stay in order; its free cells take the top apps.
    first = lay["pages"][0] if lay["pages"] else []
    free = page_cap - sum(
        _cells(it) for it in first if isinstance(it, dict) and it.get("kind") in WIDGET_KINDS
    )
    loose_elsewhere = {a for p in themed for a in p.get("apps", [])}
    p1 = plan.get("page1", {}).get("apps", "auto")
    if p1 == "auto":
        if not use:
            problems.append("page1.apps is 'auto' but no usage is available: list the apps")
            p1_apps: list[str] = []
        else:
            pool = [
                a
                for a in rank([a for a in all_apps if launches(a)])
                if a not in dock
                and a not in loose_elsewhere
                and a not in defunct
                and a not in library
            ]
            p1_apps = pool[: max(free, 0)]
    else:
        p1_apps = list(p1)
        known(p1_apps, "page1")
        if len(p1_apps) > free:
            problems.append(f"page 1 has {free} free cells; the plan gives {len(p1_apps)} apps")
    queue = list(p1_apps)
    page1: list[Any] = []
    for it in first:
        if isinstance(it, dict) and it.get("kind") in WIDGET_KINDS:
            page1.append(it)
        elif queue:
            page1.append(queue.pop(0))
    page1.extend(queue)

    loose_lists = [dock, p1_apps, *[p.get("apps", []) for p in themed]]
    placed: set[str] = set()
    for ids in loose_lists:
        for a in ids:
            if a in placed:
                problems.append(f"{a} ({name(a)}) is placed loose more than once")
            if a in library:
                problems.append(f"{a} ({name(a)}) is placed loose and in app_library")
            placed.add(a)

    used_folders = [f for p in themed for f in p.get("folders", [])]
    for f in folders:
        if f not in used_folders:
            problems.append(f"folder {f!r} is defined but on no page")
    for f in used_folders:
        if f not in folders:
            problems.append(f"a page lists folder {f!r}, which is not defined")
    for f in {f for f in used_folders if used_folders.count(f) > 1}:
        problems.append(f"folder {f!r} is on more than one page")

    webclips = [it for it, _ in opaque if it.get("kind") == "webclip"]
    loose_opaque = [it for it, pg in opaque if it.get("kind") != "webclip" and pg != 1]
    pages_out: list[list[Any]] = []
    page_info: list[dict[str, Any]] = []
    for p in themed:
        pg: list[Any] = []
        if p.get("existing_widgets"):
            pg.extend(loose_opaque)
            loose_opaque = []
        pg.extend(p.get("apps", []))
        for f in p.get("folders", []):
            rest = [a for a in folders.get(f, []) if a not in placed]
            if len(rest) >= min_folder:
                pg.append(folder(f, rest))
            else:
                pg.extend(rest)
        if p.get("webclips"):
            pg.extend(webclips)
            webclips = []
        budget = p.get("widget_cells", 0)
        used = sum(_cells(i) for i in pg)
        if used + budget > page_cap:
            problems.append(
                f"page {p['title']!r}: {used} cells + {budget} for widgets > {page_cap}"
            )
        pages_out.append(pg)
        page_info.append(
            {
                "title": p["title"],
                "cells": used,
                "widget_cells": budget,
                "free": page_cap - used - budget,
            }
        )
    if webclips or loose_opaque:
        pages_out[-1].extend(webclips + loose_opaque)
        page_info[-1]["cells"] += sum(_cells(i) for i in webclips + loose_opaque)
        if page_info[-1]["cells"] + page_info[-1]["widget_cells"] > page_cap:
            problems.append(
                f"page {page_info[-1]['title']!r} overflows with the web clips and widgets "
                "it receives; give them a page (webclips / existing_widgets)"
            )

    decided = placed | set(owner) | set(defunct) | set(library)
    undecided = []
    for a in all_apps:
        if a in decided:
            continue
        info = apps.get(a, {})
        if launches(a) or not info.get("offloaded") or info.get("type") == "system":
            undecided.append(a)
            problems.append(
                f"unplaced: {a} ({name(a)}): {launches(a)} launches, "
                f"offloaded {bool(info.get('offloaded'))}, {info.get('type') or 'unknown'} app; "
                "put it in a folder or on a page"
            )

    review = plan.get("review", DEFAULT_REVIEW)
    prefix = review.get("prefix", DEFAULT_REVIEW["prefix"])
    groups: dict[str, list[str]] = {}
    if defunct:
        groups[review.get("defunct_name", "Defunct")] = list(dict.fromkeys(defunct))
    catmap: dict[str, str] = {}
    fallback = "Other"
    for g, cats in review.get("groups", DEFAULT_REVIEW["groups"]).items():
        if cats == "*":
            fallback = g
        else:
            for c in cats:
                catmap[c] = g
    for a in all_apps:
        if a in decided or a in undecided:
            continue
        g = catmap.get(apps.get(a, {}).get("category") or "", fallback)
        groups.setdefault(g, []).append(a)
    review_items = [folder(prefix + g, ids) for g, ids in groups.items() if ids]
    while review_items:
        pages_out.append(review_items[:page_cap])
        review_items = review_items[page_cap:]

    pages = [page1, *pages_out]
    if len(pages) > grid["max_pages"]:
        problems.append(f"{len(pages)} pages; the phone holds {grid['max_pages']}")
    if not use:
        warnings.append(
            "No usage: every offloaded app the plan does not place is a review candidate, "
            "whether or not it is used."
        )

    def mb(ids: list[str]) -> float:
        return round(sum(apps.get(a, {}).get("total_mb") or 0 for a in ids), 1)

    def describe(items: list[Any]) -> list[Any]:
        out: list[Any] = []
        for it in items:
            if isinstance(it, str):
                out.append(name(it))
            elif "folder" in it:
                flat = [a for p in it["pages"] for a in p]
                out.append(
                    {"folder": it["folder"], "count": len(flat), "apps": [name(a) for a in flat]}
                )
            else:
                out.append(f"[{it.get('kind')} {it.get('size') or ''}: {it.get('label')}]")
        return out

    report: dict[str, Any] = {
        "ok": not problems,
        "problems": problems,
        "warnings": warnings,
        "page1_free_cells": free,
        "page1": describe(page1),
        "pages": [{**i, "items": describe(p)} for i, p in zip(page_info, pages_out, strict=False)],
        "review": {
            prefix + g: {
                "count": len(ids),
                "total_mb": mb(ids),
                "apps": [name(a) for a in rank(ids)],
            }
            for g, ids in groups.items()
        },
        "review_total": {
            "count": sum(len(v) for v in groups.values()),
            "total_mb": mb([a for v in groups.values() for a in v]),
        },
        "kept": len(all_apps) - sum(len(v) for v in groups.values()) - len(library),
    }
    if library:
        report["app_library"] = {
            "count": len(library),
            "total_mb": mb(library),
            "apps": [name(a) for a in rank(library)],
        }
    if problems:
        return None, report
    draft = json.loads(json.dumps(lay))
    draft["dock"] = dock
    draft["pages"] = pages
    if library:
        draft[layout.LIBRARY_KEY] = library
    return draft, report


def cmd_build(args, ctx) -> dict[str, Any]:
    out = str(store.guard_destination(args.out, "--out"))  # before anything is read
    plan = load_plan(args.plan)
    got = _read_all(ctx, args.days)
    draft, report = build(got["layout"], got["apps"], got["usage"], plan)
    data: dict[str, Any] = {
        "snapshot": got["layout"]["snapshot"],
        "reused": got["reused"],
        "usage": got["usage_meta"],
        **report,
    }
    if draft is None:
        return data  # data.ok false with problems; nothing written
    check = layout.conservation_check(got["layout"], draft)
    data["check"] = check
    if not check["ok"]:
        data["ok"] = False
        data["problems"] = list(check.get("violations") or ["layout check failed"])
        return data
    data["out"] = layout_cmds._write_json(out, draft)
    return data
