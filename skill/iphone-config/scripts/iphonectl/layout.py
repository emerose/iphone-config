"""Convert the raw Home Screen icon state to the simplified layout and back; check drafts.

Raw icon state (``formatVersion`` "2") is a list of lists: element 0 is the Dock,
elements 1.. are Home Screen pages. The simplified layout replaces each raw item with:

* ``"<bundle id>"`` for an app (installed or offloaded),
* ``{"folder": name, "pages": [[item, ...], ...]}`` for a folder,
* ``{"opaque": id, "kind": ..., "label": ..., "size": "WxH"}`` for widgets, widget
  stacks, web clips and anything unrecognised.

The sidecar keeps every raw dict needed to rebuild the raw state exactly:
``to_raw(*from_raw(raw, ...)) == raw``. It is stored next to the snapshot and never
shown to the agent.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from iphonectl import errors
from iphonectl.errors import IphoneError

LAYOUT_VERSION = 1

# Seen on a phone: icon state includes hidden pages unmarked, and any Home Screen write
# (apply or restore) shows them again. The helpers cannot tell which pages are hidden.
HIDDEN_PAGES_NOTE = (
    "Writing the Home Screen shows again any pages the user has hidden (Edit Home "
    "Screen, page dots). The read cannot tell which pages are hidden; the user can hide "
    "them again the same way afterwards."
)

# Widget footprint in Home Screen cells (cols x rows), by raw ``gridSize``.
WIDGET_SIZES = {"small": (2, 2), "medium": (4, 2), "large": (4, 4), "extraLarge": (4, 6)}

# A draft's top-level list of apps to send to the App Library: they are left out of the
# state written, which is how iOS keeps an app in the App Library only (no service lists
# the App Library; an installed app absent from icon state is App Library-only).
LIBRARY_KEY = "app_library"

_OPAQUE_PREFIX = {"widget": "w", "stack": "s", "webclip": "c", "unknown": "u"}

METRIC_KEYS = {
    "cols": "homeScreenIconColumns",
    "rows": "homeScreenIconRows",
    "dock": "homeScreenIconDockMaxCount",
    "folder_cols": "homeScreenIconFolderColumns",
    "folder_rows": "homeScreenIconFolderRows",
    "max_pages": "homeScreenIconMaxPages",
    "folder_max_pages": "homeScreenIconFolderMaxPages",
}

# The Home Screen's size and icon size in points, for drawing it to scale. Optional: a
# phone that does not report them is drawn without a fixed screen size.
SCREEN_KEYS = {
    "width": "homeScreenWidth",
    "height": "homeScreenHeight",
    "icon": "homeScreenIconWidth",
}


def grid_from_metrics(metrics: dict[str, Any]) -> dict[str, int]:
    """Grid sizes from the phone's icon metrics. Never hard-coded."""
    missing = [v for v in METRIC_KEYS.values() if not isinstance(metrics.get(v), int | float)]
    if missing:
        raise IphoneError(
            errors.SERVICE_UNAVAILABLE,
            f"The phone's icon metrics lack {', '.join(missing)}.",
            "Reconnect and unlock the phone, then run `layout read` again.",
        )
    return {k: int(metrics[v]) for k, v in METRIC_KEYS.items()}


def screen_from_metrics(metrics: dict[str, Any]) -> dict[str, float]:
    """Screen and icon size in points, or {} when the phone does not report all three."""
    out = {}
    for key, metric in SCREEN_KEYS.items():
        v = metrics.get(metric)
        if isinstance(v, bool) or not isinstance(v, int | float) or not 0 < v < 10_000:
            return {}
        out[key] = float(v)
    return out


# --------------------------------------------------------------------------- raw -> layout


def classify(item: Any) -> str:
    """One of: app, folder, widget, stack, webclip, unknown."""
    if not isinstance(item, dict):
        return "unknown"
    pages = item.get("iconLists")
    if (
        item.get("listType") == "folder"
        and isinstance(pages, list)
        and all(isinstance(p, list) for p in pages)
    ):
        return "folder"
    if item.get("iconType") == "custom":
        if isinstance(item.get("elements"), list):
            return "stack"
        if item.get("elementType") == "widget":
            return "widget"
        return "unknown"
    if "webClipURL" in item:
        return "webclip"
    if isinstance(item.get("bundleIdentifier"), str) or isinstance(
        item.get("displayIdentifier"), str
    ):
        return "app"
    return "unknown"


def app_id(item: dict[str, Any]) -> str:
    """Bundle id, or displayIdentifier for offloaded apps that lack one."""
    bid = item.get("bundleIdentifier")
    return bid if isinstance(bid, str) else item["displayIdentifier"]


def _app_name(bundle_id: Any, apps: dict[str, Any] | None) -> str | None:
    info = (apps or {}).get(bundle_id) if isinstance(bundle_id, str) else None
    if info:
        return info.get("CFBundleDisplayName") or info.get("CFBundleName")
    return None


def _size(item: dict[str, Any]) -> str | None:
    """``WxH`` for a known gridSize, ``unknown`` for one iphonectl does not know (the check
    then refuses to place it), None when the item has no gridSize."""
    if not isinstance(item, dict) or "gridSize" not in item:
        return None
    wh = WIDGET_SIZES.get(item.get("gridSize"))
    return f"{wh[0]}x{wh[1]}" if wh else "unknown"


def _label(kind: str, item: Any, apps: dict[str, Any] | None) -> str:
    if kind == "widget":
        container = item.get("containerBundleIdentifier") or item.get("bundleIdentifier")
        return _app_name(container, apps) or str(container or "widget")
    if kind == "stack":
        names = []
        for el in item["elements"]:
            el = el if isinstance(el, dict) else {}
            c = el.get("containerBundleIdentifier") or el.get("bundleIdentifier")
            names.append(_app_name(c, apps) or str(c or "widget"))
        return "Stack: " + ", ".join(names) if names else "Stack"
    if isinstance(item, dict) and isinstance(item.get("displayName"), str):
        return item["displayName"]
    return "web clip" if kind == "webclip" else "unrecognised item"


class _Reader:
    def __init__(self, apps: dict[str, Any] | None) -> None:
        self.apps = apps
        self.sidecar: dict[str, Any] = {"apps": {}, "opaque": {}, "folders": {}}
        self.counts: Counter[str] = Counter()

    def opaque(self, kind: str, item: Any) -> dict[str, Any]:
        self.counts[kind] += 1
        oid = f"{_OPAQUE_PREFIX[kind]}{self.counts[kind]}"
        self.sidecar["opaque"][oid] = copy.deepcopy(item)
        out = {"opaque": oid, "kind": kind, "label": _label(kind, item, self.apps)}
        if kind in ("widget", "stack", "unknown") and _size(item):
            out["size"] = _size(item)
        return out

    def item(self, raw: Any, in_folder: bool = False) -> Any:
        kind = classify(raw)
        if kind == "folder" and in_folder:
            kind = "unknown"  # nested folders are not representable; keep them opaque
        if kind == "app":
            aid = app_id(raw)
            self.sidecar["apps"].setdefault(aid, []).append(copy.deepcopy(raw))
            return aid
        if kind == "folder":
            meta = {k: copy.deepcopy(v) for k, v in raw.items()}
            meta["iconLists"] = []
            name = raw.get("displayName", "")
            self.sidecar["folders"].setdefault(str(name), []).append(meta)
            pages = [[self.item(x, in_folder=True) for x in page] for page in raw["iconLists"]]
            return {"folder": name, "pages": pages}
        return self.opaque(kind, raw)


def from_raw(
    raw: list[Any],
    metrics: dict[str, Any],
    device_info: dict[str, Any],
    snapshot_id: str,
    apps: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(layout, sidecar)``. ``apps`` (from ``Session.apps()``) only feeds labels."""
    if not isinstance(raw, list) or not all(isinstance(p, list) for p in raw):
        raise IphoneError(
            errors.INTERNAL,
            "Unexpected icon state shape: expected a list of lists.",
            "Report this with the iOS version; the raw format may have changed.",
        )
    reader = _Reader(apps)
    lists = [[reader.item(x) for x in page] for page in raw]
    layout = {
        "version": LAYOUT_VERSION,
        "snapshot": snapshot_id,
        "device": {
            "udid": device_info.get("udid", ""),
            "name": device_info.get("name", ""),
            "ios": device_info.get("ios", ""),
            "build": device_info.get("build", ""),
            "grid": grid_from_metrics(metrics),
            "screen": screen_from_metrics(metrics),
        },
        "dock": lists[0] if lists else [],
        "pages": lists[1:],
    }
    return layout, reader.sidecar


# --------------------------------------------------------------------------- layout -> raw


def to_raw(layout: dict[str, Any], sidecar: dict[str, Any]) -> list[Any]:
    """Rebuild the raw icon state, placing items where ``layout`` says.

    Apps and opaque items come from the sidecar. Folders reuse the raw metadata of a
    folder with the same name when one exists; new folders get minimal metadata.
    """
    app_uses: Counter[str] = Counter()
    folder_uses: Counter[str] = Counter()

    def build(item: Any) -> Any:
        if isinstance(item, str):
            stored = sidecar["apps"].get(item)
            if not stored:
                raise IphoneError(
                    errors.BAD_INPUT,
                    f"App {item!r} is not in the snapshot.",
                    "Only move apps that `layout read` reported; do not invent items.",
                )
            i = min(app_uses[item], len(stored) - 1)
            app_uses[item] += 1
            return copy.deepcopy(stored[i])
        if isinstance(item, dict) and "opaque" in item:
            if item["opaque"] not in sidecar["opaque"]:
                raise IphoneError(
                    errors.BAD_INPUT,
                    f"Opaque item {item['opaque']!r} is not in the snapshot.",
                    "Opaque items can be moved but never created or renamed.",
                )
            return copy.deepcopy(sidecar["opaque"][item["opaque"]])
        if isinstance(item, dict) and "folder" in item:
            name = item["folder"]
            metas = sidecar["folders"].get(str(name), [])
            n = folder_uses[str(name)]
            folder_uses[str(name)] += 1
            if n < len(metas):
                out = copy.deepcopy(metas[n])
            else:
                out = {"displayName": name, "listType": "folder", "iconLists": []}
            if out.get("displayName", "") != name:  # renamed; keep a missing key missing
                out["displayName"] = name
            out["iconLists"] = [[build(x) for x in page] for page in item.get("pages", [])]
            return out
        raise IphoneError(
            errors.BAD_INPUT,
            f"Unrecognised layout item: {item!r}.",
            "Items are bundle id strings, folder objects or opaque objects.",
        )

    return [[build(x) for x in layout["dock"]]] + [
        [build(x) for x in page] for page in layout["pages"]
    ]


# --------------------------------------------------------------------------- summary


def _walk(items: list[Any]):
    """Yield every item, descending into folders (folders themselves included)."""
    for it in items:
        yield it
        if isinstance(it, dict) and "folder" in it:
            for page in it.get("pages", []) or []:
                if isinstance(page, list):
                    yield from _walk(page)


def _all_items(layout: dict[str, Any]):
    yield from _walk(layout.get("dock", []))
    for page in layout.get("pages", []):
        yield from _walk(page)


def summarize(layout: dict[str, Any], apps: dict[str, Any] | None = None) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    app_ids = []
    for it in _all_items(layout):
        if isinstance(it, str):
            app_ids.append(it)
        elif "folder" in it:
            counts["folders"] += 1
        elif "opaque" in it:
            counts[it.get("kind", "unknown")] += 1
    out = {
        "pages": len(layout["pages"]),
        "dock": len(layout["dock"]),
        "apps": len(app_ids),
        "folders": counts["folders"],
        "widgets": counts["widget"],
        "stacks": counts["stack"],
        "webclips": counts["webclip"],
        "unknown": counts["unknown"],
        "empty_pages": sum(1 for p in layout["pages"] if not p),
    }
    if apps is not None:
        out["offloaded"] = sum(
            1
            for a in app_ids
            if (apps.get(a) or {}).get("IsDemotedApp") or (apps.get(a) or {}).get("IsPlaceholder")
        )
    return out


# --------------------------------------------------------------------------- check


def _key(item: Any) -> tuple[str, str] | None:
    """Apps and opaque items are separate namespaces: "w1" as a string is not widget w1."""
    if isinstance(item, str):
        return ("app", item)
    if isinstance(item, dict) and isinstance(item.get("opaque"), str):
        return ("opaque", item["opaque"])
    return None


def _footprint(size: str | None) -> tuple[int, int]:
    try:
        w, h = (int(n) for n in str(size).split("x"))
        return w, h
    except ValueError:
        return 1, 1


def _edited(item: dict[str, Any], original: dict[str, Any]) -> bool:
    """An opaque reference may be abbreviated to {"opaque": id}; any field it does carry
    must match the snapshot."""
    return any(original.get(k) != v for k, v in item.items())


def library_ids(draft: Any) -> list[str]:
    """The draft's ``app_library`` list, or [] when it has none or it is malformed."""
    v = draft.get(LIBRARY_KEY) if isinstance(draft, dict) else None
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def conservation_check(snapshot_layout: dict[str, Any], draft: Any) -> dict[str, Any]:
    """Check a draft against the snapshot it was derived from.

    Every app and opaque item of the snapshot must appear exactly once in the draft
    (folders included), or, for an app only, in the draft's ``app_library`` list of
    apps to send to the App Library; nothing may be invented. Structural rules: no nested or empty
    folders, no widgets in folders or the Dock, page and folder capacity (widgets
    counted by footprint), Dock and page-count limits from the snapshot's grid.
    """
    violations: list[str] = []
    grid = snapshot_layout["device"]["grid"]
    page_cells = grid["cols"] * grid["rows"]
    folder_cells = grid["folder_cols"] * grid["folder_rows"]
    sizes = {
        it["opaque"]: it.get("size")
        for it in _all_items(snapshot_layout)
        if isinstance(it, dict) and "opaque" in it
    }
    originals = {
        it["opaque"]: it
        for it in _all_items(snapshot_layout)
        if isinstance(it, dict) and "opaque" in it
    }
    kinds = {oid: it.get("kind") for oid, it in originals.items()}

    if not isinstance(draft, dict):
        return {
            "ok": False,
            "missing": [],
            "duplicated": [],
            "unknown": [],
            "app_library": [],
            "violations": ["The draft is not a JSON object."],
        }
    dock = draft.get("dock")
    pages = draft.get("pages")
    if not isinstance(dock, list):
        violations.append("The draft has no 'dock' list.")
        dock = []
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        violations.append("The draft's 'pages' must be a list of lists.")
        pages = [p for p in pages if isinstance(p, list)] if isinstance(pages, list) else []

    seen: Counter[tuple[str, str]] = Counter()

    def visit(item: Any, where: str, in_folder: bool) -> int:
        """Record the item, check its structure, return the cells it occupies."""
        key = _key(item)
        if key is not None:
            seen[key] += 1
            kind, oid = key
            if kind == "opaque" and oid in originals and _edited(item, originals[oid]):
                violations.append(
                    f"{where}: opaque item {oid} was edited; move it but copy it unchanged."
                )
            # A widget, a stack, or any other opaque item with a grid size.
            if kind == "opaque" and (kinds.get(oid) in ("widget", "stack") or sizes.get(oid)):
                if in_folder or where.startswith("Dock"):
                    violations.append(f"{where}: widget {oid} cannot go in a folder or the Dock.")
                if sizes.get(oid) in (None, "unknown"):
                    violations.append(
                        f"{where}: widget {oid} has a size iphonectl does not know, so the "
                        "page cannot be checked. Report this; a draft with it cannot be applied."
                    )
                w, h = _footprint(sizes.get(oid))
                if w > grid["cols"] or h > grid["rows"]:
                    violations.append(f"{where}: widget {oid} ({w}x{h}) is larger than the grid.")
                return w * h
            return 1
        if isinstance(item, dict) and "folder" in item:
            name = item.get("folder")
            if not isinstance(name, str):
                violations.append(f"{where}: folder name {name!r} must be a string.")
            if in_folder:
                violations.append(f"{where}: folder {name!r} is nested inside another folder.")
            fpages = item.get("pages")
            if not isinstance(fpages, list) or not all(isinstance(p, list) for p in fpages):
                violations.append(f"{where}: folder {name!r} needs 'pages' as a list of lists.")
                return 1
            if not any(fpages):
                violations.append(f"{where}: folder {name!r} is empty.")
            if fpages and not all(fpages):
                violations.append(f"{where}: folder {name!r} has an empty page; remove it.")
            fmax = grid.get("folder_max_pages")
            if fmax and len(fpages) > fmax:
                violations.append(
                    f"{where}: folder {name!r} has {len(fpages)} pages; the limit is {fmax}."
                )
            for i, fp in enumerate(fpages, 1):
                cells = sum(visit(x, f"{where}, folder {name!r} page {i}", True) for x in fp)
                if cells > folder_cells:
                    violations.append(
                        f"{where}: folder {name!r} page {i} holds {cells} items; "
                        f"a folder page holds {folder_cells}."
                    )
            return 1
        violations.append(f"{where}: unrecognised item {item!r}.")
        return 1

    for i, item in enumerate(dock, 1):
        visit(item, f"Dock item {i}", False)
    if len(dock) > grid["dock"]:
        violations.append(f"The Dock has {len(dock)} items; the limit is {grid['dock']}.")
    for n, page in enumerate(pages, 1):
        if not page:
            violations.append(f"Page {n} is empty; delete it (iOS has no empty pages).")
        cells = sum(visit(x, f"Page {n}", False) for x in page)
        if cells > page_cells:
            violations.append(
                f"Page {n} needs {cells} cells; a page has {page_cells} "
                f"({grid['cols']}x{grid['rows']})."
            )
    if len(pages) > grid["max_pages"]:
        violations.append(f"The draft has {len(pages)} pages; the limit is {grid['max_pages']}.")

    expected: Counter[tuple[str, str]] = Counter(
        k for k in (_key(it) for it in _all_items(snapshot_layout)) if k is not None
    )
    library = draft.get(LIBRARY_KEY, [])
    if not isinstance(library, list) or not all(isinstance(x, str) for x in library):
        violations.append(f"'{LIBRARY_KEY}' must be a list of app bundle ids.")
        library = []
    for app, n in Counter(library).items():
        key = ("app", app)
        if n > 1:
            violations.append(f"app {app} is listed {n} times in '{LIBRARY_KEY}'.")
        if key not in expected:
            hint = (
                " (widgets, stacks and web clips cannot go there)"
                if ("opaque", app) in expected
                else ""
            )
            violations.append(
                f"app {app} in '{LIBRARY_KEY}' is not on the snapshot's Home Screen{hint}."
            )
        elif seen[key]:
            violations.append(
                f"app {app} is both placed in the draft and listed in '{LIBRARY_KEY}'."
            )
        else:
            seen[key] = expected[key]  # every copy of it leaves the Home Screen
    missing = sorted(k for k in expected if seen[k] < expected[k])
    duplicated = sorted(k for k in seen if k in expected and seen[k] > expected[k])
    unknown = sorted(k for k in seen if k not in expected)
    for kind, k in missing:
        violations.append(f"{kind} {k} from the snapshot is missing from the draft.")
    for kind, k in duplicated:
        violations.append(
            f"{kind} {k} appears {seen[kind, k]} times; the snapshot has {expected[kind, k]}."
        )
    for kind, k in unknown:
        hint = " (opaque items are written as objects)" if ("opaque", k) in expected else ""
        violations.append(f"{kind} {k} is not in the snapshot{hint}; items cannot be invented.")
    return {
        "ok": not violations,
        "missing": [k for _, k in missing],
        "duplicated": [k for _, k in duplicated],
        "unknown": [k for _, k in unknown],
        "app_library": sorted(set(library)),
        "violations": violations,
    }
