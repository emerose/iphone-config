"""Pure edits on a draft layout, and `layout edit DRAFT OP [ARGS...]`.

Every op takes a draft dict, works on a deep copy and returns ``(new_draft, info)``;
``info`` describes what changed. Nothing here talks to the phone.

Locations (1-based, as written on the command line):

* ``dock``
* ``page:N``: Home Screen page N. A move or new folder may target ``page:<last+1>``,
  which creates a page (up to the grid's ``max_pages``).
* ``folder:N.I``: the folder that is item I on page N; ``folder:dock.I`` for one in the
  Dock. A move target may add ``/P`` for folder page P (``P`` may be one past the last
  page to add one). Without ``/P`` the item goes to the folder's first page with room,
  or a new page if all are full; ``--index`` applies on that page. Folder names are not
  unique, so a folder is always named by place.

Items: a bundle id, an opaque id (``w1``, ``s1``, ``c1``, ``u1``) or, where a whole
folder can be moved (``move``, ``swap``, ``set-dock``), a ``folder:N.I`` location. A
token that matches an opaque item in the draft is that opaque item; otherwise it is an
app id. Items are found anywhere: Dock, pages, inside folders.

Index ``--index K`` is the item's final 1-based position in the target list. ``K`` must
be between 1 and one past the end; out of range is an error, never clamped.

After every op, empty folder pages, folders left empty and empty Home Screen pages are
removed and reported under ``info["removed"]`` (positions as they were after the
edit, before that clean-up).

Ops refuse what cannot work (a widget in the Dock or a folder, a folder in a folder, a
Dock or page count over its limit after clean-up, a folder over ``folder_max_pages``)
but do not check page capacity: ``layout check`` does.
Text from the phone (app and folder names) is data only.
"""

from __future__ import annotations

import argparse
import copy
import re
from dataclasses import dataclass
from typing import Any

from iphonectl import errors, layout, layout_cmds, store
from iphonectl.errors import IphoneError

OP_NAMES = (
    "move",
    "swap",
    "create-folder",
    "rename-folder",
    "dissolve-folder",
    "set-dock",
    "sort",
    "to-library",
    "from-library",
)

_FIX = "Run `layout check` on the draft, or edit the JSON by hand."
_LOC_FIX = "Locations are dock, page:N or folder:N.I (folder:dock.I), 1-based."


def _bad(message: str, fix: str = _FIX) -> IphoneError:
    return IphoneError(errors.BAD_INPUT, message, fix)


# --------------------------------------------------------------------------- shape


def _grid(draft: dict[str, Any], grid: dict[str, Any] | None) -> dict[str, Any]:
    g = grid if grid is not None else (draft.get("device") or {}).get("grid")
    if not isinstance(g, dict) or not all(
        isinstance(g.get(k), int) for k in ("cols", "rows", "dock", "folder_cols", "folder_rows")
    ):
        raise _bad("The draft has no usable device.grid.", "Start from `layout read --out FILE`.")
    return g


def _is_folder(item: Any) -> bool:
    return isinstance(item, dict) and "folder" in item


def _is_opaque(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("opaque"), str)


def _check_shape(d: dict[str, Any]) -> None:
    if not isinstance(d.get("dock"), list):
        raise _bad("The draft has no 'dock' list.")
    pages = d.get("pages")
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        raise _bad("The draft's 'pages' must be a list of lists.")
    for container in [d["dock"], *pages]:
        for it in container:
            if _is_folder(it):
                fp = it.get("pages")
                if not isinstance(fp, list) or not all(isinstance(p, list) for p in fp):
                    raise _bad(f"Folder {it.get('folder')!r} needs 'pages' as a list of lists.")


def _kind(item: Any) -> str:
    """app, folder, widget, stack, webclip or unknown. Abbreviated opaque references
    ({"opaque": "w1"}) fall back to the id prefix."""
    if isinstance(item, str):
        return "app"
    if _is_folder(item):
        return "folder"
    if _is_opaque(item):
        k = item.get("kind")
        if isinstance(k, str):
            return k
        return {"w": "widget", "s": "stack", "c": "webclip"}.get(item["opaque"][:1], "unknown")
    return "unknown"


def _label(item: Any) -> Any:
    """A JSON-able name for an item in ``info``."""
    if isinstance(item, str):
        return item
    if _is_opaque(item):
        return {"opaque": item["opaque"]}
    if _is_folder(item):
        return {"folder": item.get("folder")}
    return repr(item)


# --------------------------------------------------------------------------- locations


@dataclass
class Loc:
    kind: str  # "dock" | "page" | "folder"
    page: int | str | None = None  # 1-based page number, or "dock" for a folder in the Dock
    item: int | None = None  # 1-based item on that page (folders only)
    fpage: int | None = None  # 1-based folder page, if given


# Numbers are bounded so int() never sees a huge digit string (Python's 4300-digit limit).
_PAGE_RE = re.compile(r"page:(\d{1,6})")
_FOLDER_RE = re.compile(r"folder:(dock|\d{1,6})\.(\d{1,6})(?:/(\d{1,6}))?")


def parse_loc(text: str) -> Loc:
    """Parse ``dock``, ``page:N`` or ``folder:N.I[/P]``. Numbers are 1-based."""
    if text == "dock":
        return Loc("dock")
    m = _PAGE_RE.fullmatch(text)
    if m and int(m[1]) >= 1:
        return Loc("page", page=int(m[1]))
    m = _FOLDER_RE.fullmatch(text)
    if m and int(m[2]) >= 1 and (m[3] is None or int(m[3]) >= 1):
        page = "dock" if m[1] == "dock" else int(m[1])
        if page != 0:
            return Loc("folder", page=page, item=int(m[2]), fpage=int(m[3]) if m[3] else None)
    raise _bad(f"Bad location {text!r}.", _LOC_FIX)


@dataclass
class Slot:
    """Where an item sits: ``container[index]``; ``parent`` is the folder it is in."""

    container: list[Any]
    index: int
    parent: dict[str, Any] | None
    where: str  # "dock", "page:N" or "folder:N.I/P"

    @property
    def item(self) -> Any:
        return self.container[self.index]

    def info(self) -> dict[str, Any]:
        return {"in": self.where, "index": self.index + 1}


def _top_containers(d: dict[str, Any]):
    yield d["dock"], "dock", "dock"
    for n, page in enumerate(d["pages"], 1):
        yield page, f"page:{n}", str(n)


def _slots(d: dict[str, Any]):
    """Every item with its place, descending into folders."""
    for container, where, key in _top_containers(d):
        for i, it in enumerate(container):
            yield Slot(container, i, None, where)
            if _is_folder(it):
                for p, fpage in enumerate(it["pages"], 1):
                    for j in range(len(fpage)):
                        yield Slot(fpage, j, it, f"folder:{key}.{i + 1}/{p}")


def _locate(d: dict[str, Any], obj: Any) -> Slot | None:
    for s in _slots(d):
        if s.item is obj:
            return s
    return None


def _index_of(container: list[Any], obj: Any) -> int:
    return next(i for i, x in enumerate(container) if x is obj)


def _folder_slot(d: dict[str, Any], loc: Loc) -> Slot:
    if loc.page == "dock":
        container, where = d["dock"], "the Dock"
    else:
        if loc.page > len(d["pages"]):
            raise _bad(f"There is no page {loc.page}; the draft has {len(d['pages'])}.", _LOC_FIX)
        container, where = d["pages"][loc.page - 1], f"page {loc.page}"
    if loc.item > len(container):
        raise _bad(f"{where} has {len(container)} items; there is no item {loc.item}.", _LOC_FIX)
    it = container[loc.item - 1]
    if not _is_folder(it):
        raise _bad(
            f"Item {loc.item} on {where} is {_label(it)!r}, not a folder.",
            "Name a folder by its place: folder:PAGE.ITEM, as `layout read` lists it.",
        )
    top = "dock" if loc.page == "dock" else f"page:{loc.page}"
    return Slot(container, loc.item - 1, None, top)


def _resolve_folder(d: dict[str, Any], text: str, allow_page: bool = False) -> Slot:
    loc = parse_loc(text)
    if loc.kind != "folder":
        raise _bad(f"{text!r} is not a folder location.", _LOC_FIX)
    if loc.fpage is not None and not allow_page:
        raise _bad(f"{text!r}: a folder page (/P) is not allowed here.", "Drop the /P suffix.")
    return _folder_slot(d, loc)


def find_item(d: dict[str, Any], token: str, allow_folder: bool = False) -> Slot:
    """Find an item by bundle id, opaque id or (if allowed) folder location."""
    if token.startswith("folder:"):
        if not allow_folder:
            raise _bad(f"{token!r} is a folder; this op takes apps and opaque items.")
        return _resolve_folder(d, token)
    opaque = [s for s in _slots(d) if _is_opaque(s.item) and s.item["opaque"] == token]
    if len(opaque) > 1:
        raise _bad(f"Opaque item {token} appears {len(opaque)} times in the draft.")
    if opaque:
        return opaque[0]
    apps = [s for s in _slots(d) if s.item == token and isinstance(s.item, str)]
    if not apps:
        raise _bad(
            f"No app or opaque item {token!r} in the draft.",
            "Use a bundle id or opaque id (w1, s1, c1, u1) exactly as the draft has it.",
        )
    if len(apps) > 1:
        raise _bad(
            f"App {token} appears {len(apps)} times in the draft; ops cannot tell them apart.",
            "Edit the draft JSON by hand to remove the extra copy, then run `layout check`.",
        )
    return apps[0]


def _find_all(d: dict[str, Any], tokens: list[str], allow_folder: bool) -> list[Slot]:
    if len(set(tokens)) != len(tokens):
        raise _bad("An item is named more than once.", "Name each item once.")
    slots = [find_item(d, t, allow_folder) for t in tokens]
    for i, s in enumerate(slots):
        for t in slots[i + 1 :]:
            if s.item is t.item:
                raise _bad("An item is named more than once.", "Name each item once.")
        if _is_folder(s.item):
            for t in slots:
                if t.parent is s.item:
                    raise _bad(
                        f"{_label(t.item)!r} is inside folder {s.item.get('folder')!r}, "
                        "which is also named.",
                        "Name the folder or its items, not both.",
                    )
    return slots


def _remove(obj: Any, container: list[Any]) -> None:
    del container[_index_of(container, obj)]


def _insert(container: list[Any], obj: Any, index: int | None) -> None:
    if index is None:
        container.append(obj)
        return
    if not 1 <= index <= len(container) + 1:
        raise _bad(
            f"--index {index} is out of range; the target holds {len(container)} items "
            f"(use 1 to {len(container) + 1}).",
            "Pick an index in range, or leave --index out to append.",
        )
    container.insert(index - 1, obj)


def _new_page(d: dict[str, Any], g: dict[str, Any], n: int) -> list[Any]:
    """Home Screen page n (1-based); n may be one past the last to add a page.

    The ``max_pages`` limit is checked in ``_finish``, after clean-up, so an op that
    empties a page may still add one."""
    pages = d["pages"]
    if n <= len(pages):
        return pages[n - 1]
    if n > len(pages) + 1:
        raise _bad(
            f"There is no page {n}; the draft has {len(pages)} (page:{len(pages) + 1} adds one).",
            _LOC_FIX,
        )
    page: list[Any] = []
    pages.append(page)
    return page


def _no_widget(obj: Any, where: str) -> None:
    if _kind(obj) in ("widget", "stack"):
        raise _bad(
            f"{_label(obj)!r} is a {_kind(obj)}; widgets and stacks cannot go in {where}.",
            "Move widgets and stacks only between Home Screen pages.",
        )


def _limit_guard(d: dict[str, Any], g: dict[str, Any], dock_before: int, pages_before: int) -> None:
    """Run on the cleaned draft. A count over its limit is refused only if the op grew it,
    so a draft that was already over can still be edited down."""
    n = len(d["dock"])
    if n > g["dock"] and n > dock_before:
        raise _bad(
            f"The Dock would hold {n} items; the limit is {g['dock']}.",
            "Move something out of the Dock first, or use set-dock.",
        )
    n, mx = len(d["pages"]), g.get("max_pages")
    if mx and n > mx and n > pages_before:
        raise _bad(f"The draft would have {n} pages; the limit is {mx}.", "Use an existing page.")


def _fill_pages(items: list[Any], g: dict[str, Any], name: Any) -> list[list[Any]]:
    cap = g["folder_cols"] * g["folder_rows"]
    pages = [items[i : i + cap] for i in range(0, len(items), cap)] or [[]]
    fmax = g.get("folder_max_pages")
    if fmax and len(pages) > fmax:
        raise _bad(
            f"Folder {name!r} would need {len(pages)} pages; the limit is {fmax} "
            f"({cap} items a page).",
            "Split the apps across two folders.",
        )
    return pages


# --------------------------------------------------------------------------- clean-up


def _cleanup(d: dict[str, Any]) -> dict[str, list[Any]]:
    removed: dict[str, list[Any]] = {"folder_pages": [], "folders": [], "pages": []}
    for container, _where, key in list(_top_containers(d)):
        keep = []
        for i, it in enumerate(container, 1):
            if _is_folder(it):
                at = f"folder:{key}.{i}"
                empty = [p for p, fp in enumerate(it["pages"], 1) if not fp]
                if not any(it["pages"]):
                    removed["folders"].append({"folder": it.get("folder"), "at": at})
                    continue
                if empty:
                    removed["folder_pages"].append(
                        {"folder": it.get("folder"), "at": at, "pages": empty}
                    )
                    it["pages"] = [fp for fp in it["pages"] if fp]
            keep.append(it)
        container[:] = keep
    removed["pages"] = [n for n, p in enumerate(d["pages"], 1) if not p]
    d["pages"] = [p for p in d["pages"] if p]
    return removed


def _start(draft: dict[str, Any], grid: dict[str, Any] | None):
    if not isinstance(draft, dict):
        raise _bad("The draft is not a JSON object.")
    d = copy.deepcopy(draft)
    _check_shape(d)
    return d, _grid(d, grid), (len(d["dock"]), len(d["pages"]))


def _finish(d: dict[str, Any], g: dict[str, Any], before: tuple[int, int], info: dict[str, Any]):
    """Clean up, then check the Dock and page limits against the cleaned draft."""
    info["removed"] = _cleanup(d)
    _limit_guard(d, g, *before)
    return d, info


# --------------------------------------------------------------------------- ops


def move(
    draft: dict[str, Any],
    item: str,
    to: str,
    index: int | None = None,
    *,
    grid: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Move an app, opaque item or folder (``folder:N.I``) to a location."""
    d, g, before = _start(draft, grid)
    src = find_item(d, item, allow_folder=True)
    obj, origin = src.item, src.info()
    loc = parse_loc(to)
    folder_target = None
    if loc.kind == "dock":
        _no_widget(obj, "the Dock")
        target = d["dock"]
    elif loc.kind == "page":
        target = _new_page(d, g, loc.page)
    else:
        _no_widget(obj, "a folder")
        if _is_folder(obj):
            raise _bad("Folders cannot go inside folders.", "Move the folder to a page or Dock.")
        folder_target = _folder_slot(d, loc).item
        target = None
    _remove(obj, src.container)

    if folder_target is not None:
        fpages = folder_target["pages"]
        cap = g["folder_cols"] * g["folder_rows"]
        fmax = g.get("folder_max_pages")
        p = loc.fpage
        if p is None:  # first page with room, else a new page; --index applies there
            p = next((n for n, fp in enumerate(fpages, 1) if len(fp) < cap), len(fpages) + 1)
        if p > len(fpages) + 1:
            raise _bad(
                f"Folder {folder_target.get('folder')!r} has {len(fpages)} pages; "
                f"there is no page {p}.",
                _LOC_FIX,
            )
        if p == len(fpages) + 1:
            if fmax and len(fpages) >= fmax:
                raise _bad(
                    f"Folder {folder_target.get('folder')!r} is full ({fmax} pages).",
                    "Move something out of the folder first.",
                )
            fpages.append([])
        target = fpages[p - 1]
    _insert(target, obj, index)
    d, info = _finish(d, g, before, {"op": "move", "item": _label(obj), "from": origin})
    dest = _locate(d, obj)
    info["to"] = dest.info() if dest else None
    return d, info


def swap(
    draft: dict[str, Any], a: str, b: str, *, grid: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Exchange the places of two items (apps, opaque items or folders)."""
    d, g, before = _start(draft, grid)
    sa, sb = _find_all(d, [a, b], allow_folder=True)
    for x, y in ((sa, sb), (sb, sa)):
        if y.parent is not None:
            _no_widget(x.item, "a folder")
            if _is_folder(x.item):
                raise _bad("Folders cannot go inside folders.", "Swap the folder with a page item.")
        if y.container is d["dock"]:
            _no_widget(x.item, "the Dock")
    oa, ob = sa.item, sb.item
    info = {"op": "swap", "a": _label(oa), "b": _label(ob), "a_was": sa.info(), "b_was": sb.info()}
    sa.container[sa.index], sb.container[sb.index] = ob, oa
    return _finish(d, g, before, info)


def create_folder(
    draft: dict[str, Any],
    name: str,
    items: list[str],
    at: str | None = None,
    index: int | None = None,
    *,
    grid: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Put ``items`` (apps and web clips, in order) in a new folder.

    The folder goes at ``at`` (``dock`` or ``page:N``; ``index`` its position, default
    last) or, without ``at``, where the first item was. If the first item was inside a
    folder, the new folder goes right after that folder.
    """
    if not isinstance(name, str) or not name.strip():
        raise _bad("A folder needs a non-empty name.", "Give the folder a name.")
    if not items:
        raise _bad("A folder needs at least one item.", "Name the apps to put in it.")
    if index is not None and at is None:
        raise _bad("--index needs --at.", "Add --at page:N (or dock), or drop --index.")
    d, g, before = _start(draft, grid)
    slots = _find_all(d, items, allow_folder=False)
    for s in slots:
        _no_widget(s.item, "a folder")
    objs = [s.item for s in slots]
    pages = _fill_pages(objs, g, name)

    placeholder: dict[str, Any] = {"placeholder": True}
    if at is not None:
        loc = parse_loc(at)
        if loc.kind == "folder":
            raise _bad("Folders cannot go inside folders.", "Use --at dock or --at page:N.")
        target = d["dock"] if loc.kind == "dock" else _new_page(d, g, loc.page)
    else:
        first = slots[0]
        if first.parent is None:
            first.container[first.index] = placeholder
        else:
            outer = _locate(d, first.parent)
            outer.container.insert(outer.index + 1, placeholder)
        target = None
    for o in objs:
        here = _locate(d, o)  # None for the first item when the placeholder took its slot
        if here is not None:
            _remove(o, here.container)
    new = {"folder": name, "pages": pages}
    if target is None:
        container = _locate(d, placeholder).container
        container[_index_of(container, placeholder)] = new
    else:
        _insert(target, new, index)
    info = {"op": "create-folder", "folder": name, "items": [_label(o) for o in objs]}
    d, info = _finish(d, g, before, info)
    dest = _locate(d, new)
    info["at"] = dest.info() if dest else None
    info["pages"] = len(pages)
    return d, info


def rename_folder(
    draft: dict[str, Any], folder: str, new_name: str, *, grid: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Rename the folder at ``folder`` (``folder:N.I``)."""
    if not isinstance(new_name, str) or not new_name.strip():
        raise _bad("A folder needs a non-empty name.", "Give the folder a name.")
    d, g, before = _start(draft, grid)
    s = _resolve_folder(d, folder)
    old = s.item.get("folder")
    s.item["folder"] = new_name
    return _finish(
        d,
        g,
        before,
        {"op": "rename-folder", "at": s.info(), "old": old, "new": new_name},
    )


def dissolve_folder(
    draft: dict[str, Any], folder: str, *, grid: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replace the folder with its items, in folder order (page by page)."""
    d, g, before = _start(draft, grid)
    s = _resolve_folder(d, folder)
    f = s.item
    items = [x for fp in f["pages"] for x in fp]
    if s.container is d["dock"]:
        for x in items:
            _no_widget(x, "the Dock")
    s.container[s.index : s.index + 1] = items
    info = {
        "op": "dissolve-folder",
        "folder": f.get("folder"),
        "at": s.info(),
        "items": [_label(x) for x in items],
    }
    return _finish(d, g, before, info)


def set_dock(
    draft: dict[str, Any], items: list[str], *, grid: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The Dock becomes exactly ``items``, in order. Dock items not listed go to the
    front of page 1 (created if there are no pages), in their Dock order."""
    if not items:
        raise _bad("set-dock needs at least one item.", "Name the Dock items in order.")
    d, g, before = _start(draft, grid)
    if len(items) > g["dock"]:
        raise _bad(
            f"{len(items)} items named; the Dock holds {g['dock']}.", "Name fewer Dock items."
        )
    slots = _find_all(d, items, allow_folder=True)
    for s in slots:
        _no_widget(s.item, "the Dock")
    objs = [s.item for s in slots]
    for o in objs:
        _remove(o, _locate(d, o).container)
    rest = list(d["dock"])
    d["dock"][:] = objs
    if rest:
        if not d["pages"]:
            d["pages"].append([])
        d["pages"][0][0:0] = rest
    info = {
        "op": "set-dock",
        "dock": [_label(o) for o in objs],
        "to_page_1": [_label(o) for o in rest],
    }
    # The Dock size was checked above; a Dock already over the limit may only shrink.
    return _finish(d, g, (max(before[0], len(d["dock"])), before[1]), info)


def _library(d: dict[str, Any]) -> list[str]:
    lib = d.setdefault(layout.LIBRARY_KEY, [])
    if not isinstance(lib, list) or not all(isinstance(x, str) for x in lib):
        raise _bad(f"The draft's '{layout.LIBRARY_KEY}' must be a list of app bundle ids.")
    return lib


def to_library(
    draft: dict[str, Any], items: list[str], *, grid: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send apps to the App Library: off the Home Screen, still installed. Apply leaves
    them out of the state it writes; only apps can go there."""
    d, g, before = _start(draft, grid)
    lib = _library(d)
    slots = _find_all(d, items, allow_folder=False)
    for sl in slots:
        if not isinstance(sl.item, str):
            raise _bad(
                f"{_label(sl.item)!r} is a {_kind(sl.item)}; only apps can go to the App Library.",
                "Name apps by bundle id.",
            )
    # Slots are positions: take every item and its place before removing any.
    taken = [(sl.item, sl.container, sl.info()) for sl in slots]
    sent = []
    for obj, container, origin in taken:
        sent.append({"item": obj, "from": origin})
        _remove(obj, container)
        lib.append(obj)
    return _finish(d, g, before, {"op": "to-library", "sent": sent})


def from_library(
    draft: dict[str, Any],
    app: str,
    to: str,
    index: int | None = None,
    *,
    grid: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Take an app the draft sends to the App Library back onto the Home Screen."""
    d, g, before = _start(draft, grid)
    lib = _library(d)
    if app not in lib:
        raise _bad(
            f"{app!r} is not in the draft's '{layout.LIBRARY_KEY}' list.",
            "Only apps this draft sends to the App Library can be brought back; apps that "
            "were App Library-only before the snapshot are not in the draft.",
        )
    lib.remove(app)
    if not lib:
        del d[layout.LIBRARY_KEY]
    # Park it at the end of the Dock, then use move for the destination and its checks.
    d["dock"].append(app)
    d, info = move(d, app, to, index, grid=grid)
    _limit_guard(d, g, *before)  # against the draft before the app was parked
    info.update(op="from-library", **{"from": "the App Library"})
    return d, info


def _sort_key(by: str, names: dict[str, str] | None):
    if by == "id":
        return lambda a: (a.casefold(), a)
    if by == "name":
        return lambda a: (str((names or {}).get(a) or a).casefold(), a)
    raise _bad(f"Unknown sort key {by!r}.", "Use --by name or --by id.")


def sort(
    draft: dict[str, Any],
    loc: str,
    by: str = "name",
    desc: bool = False,
    *,
    names: dict[str, str] | None = None,
    grid: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sort the apps of a page, the Dock or a folder by display name or bundle id.

    Only apps are sorted. Folders and opaque items stay in front of the apps, in their
    existing order. A folder is sorted across all its pages and refilled page by page.
    ``names`` maps bundle id to display name; ids without a name sort by id.
    """
    key = _sort_key(by, names)
    d, g, before = _start(draft, grid)
    where = parse_loc(loc)

    def arrange(items: list[Any]) -> list[Any]:
        fixed = [x for x in items if not isinstance(x, str)]
        apps = sorted((x for x in items if isinstance(x, str)), key=key, reverse=desc)
        return fixed + apps

    if where.kind == "folder":
        s = _resolve_folder(d, loc)
        f = s.item
        out = arrange([x for fp in f["pages"] for x in fp])
        f["pages"] = _fill_pages(out, g, f.get("folder"))
        place = s.info()
    else:
        if where.kind == "dock":
            container, place = d["dock"], {"in": "dock"}
        else:
            if where.page > len(d["pages"]):
                raise _bad(f"There is no page {where.page}.", _LOC_FIX)
            container, place = d["pages"][where.page - 1], {"in": f"page:{where.page}"}
        out = arrange(container)
        container[:] = out
    info = {
        "op": "sort",
        "sorted": place,
        "by": by,
        "desc": desc,
        "order": [_label(x) for x in out],
    }
    return _finish(d, g, before, info)


# --------------------------------------------------------------------------- CLI


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # never SystemExit
        raise _bad(f"{self.prog}: {message}", f"Usage: {self.format_usage().strip()}")


def _parser(op: str) -> argparse.ArgumentParser:
    p = _Parser(prog=f"layout edit DRAFT {op}", add_help=False, allow_abbrev=False)
    if op == "move":
        p.add_argument("item")
        p.add_argument("to")
        p.add_argument("--index", type=int)
    elif op == "swap":
        p.add_argument("a")
        p.add_argument("b")
    elif op == "create-folder":
        p.add_argument("name")
        p.add_argument("items", nargs="+")
        p.add_argument("--at")
        p.add_argument("--index", type=int)
    elif op == "rename-folder":
        p.add_argument("folder")
        p.add_argument("name")
    elif op == "dissolve-folder":
        p.add_argument("folder")
    elif op in ("set-dock", "to-library"):
        p.add_argument("items", nargs="+")
    elif op == "from-library":
        p.add_argument("item")
        p.add_argument("to")
        p.add_argument("--index", type=int)
    elif op == "sort":
        p.add_argument("loc")
        p.add_argument("--by", choices=("name", "id"), default="name")
        p.add_argument("--desc", action="store_true")
    else:
        raise _bad(f"Unknown edit op {op!r}.", f"Ops: {', '.join(OP_NAMES)}.")
    return p


def apply(
    draft: dict[str, Any],
    op: str,
    argv: list[str],
    *,
    grid: dict[str, Any] | None = None,
    names: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse an op's command-line arguments and apply it."""
    a = _parser(op).parse_args(list(argv))
    if op == "move":
        return move(draft, a.item, a.to, a.index, grid=grid)
    if op == "swap":
        return swap(draft, a.a, a.b, grid=grid)
    if op == "create-folder":
        return create_folder(draft, a.name, a.items, a.at, a.index, grid=grid)
    if op == "rename-folder":
        return rename_folder(draft, a.folder, a.name, grid=grid)
    if op == "dissolve-folder":
        return dissolve_folder(draft, a.folder, grid=grid)
    if op == "set-dock":
        return set_dock(draft, a.items, grid=grid)
    if op == "to-library":
        return to_library(draft, a.items, grid=grid)
    if op == "from-library":
        return from_library(draft, a.item, a.to, a.index, grid=grid)
    return sort(draft, a.loc, a.by, a.desc, names=names, grid=grid)


def cmd_edit(args, ctx) -> dict[str, Any]:
    """`layout edit DRAFT OP [ARGS...]`: apply one op to the draft file in place."""
    if args.op not in OP_NAMES:
        raise _bad(f"Unknown edit op {args.op!r}.", f"Ops: {', '.join(OP_NAMES)}.")
    draft = layout_cmds._load_draft(args.draft)
    snap = layout_cmds.load_draft_snapshot(draft)
    new, info = apply(
        draft,
        args.op,
        list(args.args or []),
        grid=snap["layout"]["device"]["grid"],
        names=layout_cmds.display_names(snap["sidecar"]),
    )
    path = layout_cmds._write_json(args.draft, new, "draft file")
    out = {
        "draft": path,
        "op": args.op,
        "changed": info,
        "check": layout.conservation_check(snap["layout"], new),
    }
    latest = store.latest_snapshot_id(snap["udid"])
    if latest != draft["snapshot"]:
        out["warnings"] = [
            f"The draft is based on snapshot {draft['snapshot']}, but the latest is {latest}. "
            "Apply will refuse it: run `layout read` and redo the draft."
        ]
    return out
