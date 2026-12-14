"""`layout diff`: what changes from one simplified layout to another.

Pure and read-only: compares two layouts (the snapshot and a draft, or for restore the
current phone and an older snapshot) and describes the change as data, as short lines
to show the user before a write, and as manual steps a person could follow on the phone.

Containers are the Dock, a Home Screen page (by number) and a folder. Folder names are
not unique, so a folder is never identified by name alone: folders are matched across
the two layouts by name and the items they hold (see ``_match_folders``). App names,
folder names and opaque labels are data from the phone: they are quoted, never
interpreted.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from iphonectl import confirm, layout, store
from iphonectl.layout_cmds import _load_draft, display_names, load_draft_snapshot

MAX_LINES = 60
GROUP_CHUNK = 8  # items per "Move to ..." line
NAME_MAX = 60

Key = tuple[str, str]  # ("app", bundle id) or ("opaque", id), as layout._key
Cid = tuple[str, Any]  # ("dock", 0), ("page", n) or ("folder", fid)

_KIND_WORD = {
    "widget": "widget",
    "stack": "widget stack",
    "webclip": "web clip",
    "unknown": "item",
}


def quote(text: Any) -> str:
    """Quote a phone-supplied string for display: escaped, one line, bounded length."""
    s = str(text)
    if len(s) > NAME_MAX:
        s = s[: NAME_MAX - 1] + "…"
    out = json.dumps(s, ensure_ascii=False)
    # json escapes only C0 controls; also escape what can break or disguise the line:
    # C1 controls, line/paragraph separators, bidi overrides and other format characters
    # (bar the joiners that emoji and some scripts need), and lone surrogates.
    return "".join(_esc(c) if _unsafe(c) else c for c in out)


_KEEP_FORMAT = {"\u200c", "\u200d"}  # zero-width non-joiner and joiner


def _unsafe(c: str) -> bool:
    cat = unicodedata.category(c)
    return cat in ("Cc", "Zl", "Zp", "Cs") or (cat == "Cf" and c not in _KEEP_FORMAT)


def _esc(c: str) -> str:
    o = ord(c)
    return f"\\u{o:04x}" if o <= 0xFFFF else f"\\U{o:08x}"


def _lists(value: Any) -> list[list[Any]]:
    return [p for p in value if isinstance(p, list)] if isinstance(value, list) else []


def _is_folder(item: Any) -> bool:
    return isinstance(item, dict) and "folder" in item and "opaque" not in item


def _where_str(where: Cid) -> str:
    return "Dock" if where[0] == "dock" else f"page {where[1]}"


@dataclass
class _Folder:
    ordinal: int  # reading order among this layout's folders
    name: str
    where: Cid  # ("dock", 0) or ("page", n)
    pos: int  # 1-based position in the Dock or page
    pages: list[list[Key]]
    desc: str = ""  # 'folder "X" (on page 2)', filled in by _Side
    fid: str = ""  # identity shared across the two layouts

    @property
    def members(self) -> list[Key]:
        return [k for p in self.pages for k in p]


@dataclass
class _Place:
    cid: Cid
    loc: str
    pos: int


@dataclass
class _Side:
    """One layout, indexed: folders, containers and where each item sits."""

    lay: dict[str, Any]
    folders: list[_Folder] = field(default_factory=list)
    top: dict[Cid, list[Any]] = field(default_factory=dict)  # tokens: Key or folder ordinal
    items: dict[Key, _Place] = field(default_factory=dict)
    order: list[Key] = field(default_factory=list)  # reading order
    opaque: dict[str, dict[str, Any]] = field(default_factory=dict)
    npages: int = 0

    def __post_init__(self) -> None:
        lay = self.lay if isinstance(self.lay, dict) else {}
        dock = lay.get("dock") if isinstance(lay.get("dock"), list) else []
        pages = _lists(lay.get("pages"))
        self.npages = len(pages)
        containers: list[tuple[Cid, list[Any]]] = [(("dock", 0), dock)]
        containers += [(("page", n), p) for n, p in enumerate(pages, 1)]
        for where, items in containers:
            toks: list[Any] = []
            for pos, it in enumerate(items, 1):
                k = layout._key(it)
                if k is not None:
                    toks.append(k)
                    self._note_opaque(it)
                elif _is_folder(it):
                    fpages = []
                    for fp in _lists(it.get("pages")):
                        keys = []
                        for x in fp:
                            fk = layout._key(x)
                            if fk is not None:
                                keys.append(fk)
                                self._note_opaque(x)
                        fpages.append(keys)
                    name = it.get("folder")
                    f = _Folder(
                        len(self.folders), "" if name is None else str(name), where, pos, fpages
                    )
                    self.folders.append(f)
                    toks.append(f.ordinal)
            self.top[where] = toks
        for f in self.folders:
            same = [g for g in self.folders if g.name == f.name and g.where == f.where]
            extra = f", position {f.pos}" if len(same) > 1 else ""
            where = "in the Dock" if f.where[0] == "dock" else f"on page {f.where[1]}"
            f.desc = f"folder {quote(f.name)} ({where}{extra})"

    def _note_opaque(self, item: Any) -> None:
        if isinstance(item, dict) and isinstance(item.get("opaque"), str):
            self.opaque.setdefault(item["opaque"], item)

    def index(self) -> None:
        """Place every item, once folder ids are assigned."""
        for where, toks in self.top.items():
            for pos, t in enumerate(toks, 1):
                if isinstance(t, int):
                    f = self.folders[t]
                    multi = len(f.pages) > 1
                    for pn, fp in enumerate(f.pages, 1):
                        loc = f.desc[:-1] + f", folder page {pn})" if multi else f.desc
                        for fpos, k in enumerate(fp, 1):
                            self._place(k, _Place(("folder", f.fid), loc, fpos))
                else:
                    self._place(t, _Place(where, _where_str(where), pos))

    def _place(self, key: Key, place: _Place) -> None:
        if key not in self.items:
            self.order.append(key)
        self.items[key] = place

    def tokens(self, where: Cid) -> list[Any]:
        return [
            ("folder", self.folders[t].fid) if isinstance(t, int) else t
            for t in self.top.get(where, [])
        ]

    def norm(self) -> Any:
        """The layout reduced to what a write would change."""

        def fol(f: _Folder) -> Any:
            return ("folder", f.name, tuple(tuple(p) for p in f.pages))

        return tuple(
            tuple(fol(self.folders[t]) if isinstance(t, int) else t for t in toks)
            for _, toks in sorted(self.top.items(), key=lambda kv: (kv[0][0] != "dock", kv[0][1]))
        )


def _match_folders(before: list[_Folder], after: list[_Folder]) -> dict[int, int]:
    """Map after-folder ordinal -> before-folder ordinal.

    Names come first, as in ``layout.to_raw`` (which reuses a folder's raw metadata by
    name), so the folder identity shown is the one a write keeps:

    1. same name and at least one shared item (largest overlap, then nearest order);
    2. a different name, sharing at least half of the smaller folder's items: a rename;
    3. any folders still unpaired with the same name, in reading order.

    Anything left is a created or a removed folder.
    """
    bsets = [set(f.members) for f in before]
    asets = [set(f.members) for f in after]
    out: dict[int, int] = {}
    used_b: set[int] = set()

    def take(cands: list[tuple]) -> None:
        cands.sort()
        for *_, b, a in cands:
            if a not in out and b not in used_b:
                out[a] = b
                used_b.add(b)

    def overlaps(same_name: bool) -> list[tuple]:
        cands = []
        for a in after:
            for b in before:
                if a.ordinal in out or b.ordinal in used_b or (a.name == b.name) != same_name:
                    continue
                aset, bset = asets[a.ordinal], bsets[b.ordinal]
                n = len(aset & bset)
                if not n or (not same_name and 2 * n < min(len(aset), len(bset))):
                    continue
                cands.append((-n, abs(a.ordinal - b.ordinal), b.ordinal, a.ordinal))
        return cands

    take(overlaps(True))
    take(overlaps(False))
    for a in after:
        if a.ordinal in out:
            continue
        for b in before:
            if b.ordinal not in used_b and b.name == a.name:
                out[a.ordinal] = b.ordinal
                used_b.add(b.ordinal)
                break
    return out


def _order_changed(before: list[Any], after: list[Any]) -> bool:
    """True if the items present on both sides appear in a different relative order."""
    common = set(before) & set(after)
    return [x for x in before if x in common] != [x for x in after if x in common]


def _chunks(seq: list[Any], n: int) -> list[list[Any]]:
    return [seq[i : i + n] for i in range(0, len(seq), n)]


def _list_text(parts: list[str], limit: int = GROUP_CHUNK) -> str:
    if len(parts) <= limit:
        return ", ".join(parts)
    return ", ".join(parts[:limit]) + f" and {len(parts) - limit} more"


def _out_of_order(old: list[Any], new: list[Any]) -> list[Any]:
    """Items of ``new`` (also in ``old``) that moved relative to the rest: those outside
    the longest run kept in the same relative order. In ``new``'s order."""
    import difflib

    common = set(old) & set(new)
    o = [t for t in old if t in common]
    n = [t for t in new if t in common]
    keep: set[Any] = set()
    for blk in difflib.SequenceMatcher(None, o, n, autojunk=False).get_matching_blocks():
        keep.update(n[blk.b : blk.b + blk.size])
    return [t for t in n if t not in keep]


def align_opaque_ids(
    base_side: dict[str, Any], other: dict[str, Any], other_side: dict[str, Any]
) -> dict[str, Any]:
    """Renumber ``other``'s opaque ids to match ``base``'s for the same raw item.

    Opaque ids are numbered by position within one snapshot, so two snapshots can give
    the same widget different ids. Diffing them as-is would report the wrong widgets as
    moved. Items are matched by their raw dict; unmatched ones get a ``*`` suffix so they
    never collide with a base id. Returns a renumbered copy of ``other``.
    """
    import copy

    base_ops = (base_side or {}).get("opaque") or {}
    other_ops = (other_side or {}).get("opaque") or {}
    pool: dict[bytes, list[str]] = {}
    for oid, raw in base_ops.items():
        pool.setdefault(store.dump_plist(raw), []).append(oid)
    mapping = {}
    for oid, raw in other_ops.items():
        ids = pool.get(store.dump_plist(raw))
        mapping[oid] = ids.pop(0) if ids else f"{oid}*"

    def walk(items: list[Any]) -> None:
        for i, it in enumerate(items):
            if isinstance(it, dict) and isinstance(it.get("opaque"), str):
                items[i] = {**it, "opaque": mapping.get(it["opaque"], it["opaque"])}
            elif isinstance(it, dict) and isinstance(it.get("pages"), list):
                for fp in it["pages"]:
                    if isinstance(fp, list):
                        walk(fp)

    out = copy.deepcopy(other)
    walk(out.get("dock") or [])
    for page in out.get("pages") or []:
        walk(page)
    return out


def diff_layouts(
    before: dict[str, Any],
    after: dict[str, Any],
    names: dict[str, str] | None = None,
    *,
    membership_lines: bool = True,
) -> dict[str, Any]:
    """Describe the change from ``before`` to ``after`` (both simplified layouts).

    ``names`` maps bundle id -> display name. Opaque items are labelled by their
    ``label`` in ``before`` (then ``after``, then the id). Tolerates a malformed
    ``after`` (a draft that fails the check): unrecognised entries are ignored.

    ``membership_lines=False`` leaves the draft wording for items in only one layout
    ("Not in the new layout", "Not in the current layout") out of ``lines``, for a
    caller that words ``added`` and ``dropped`` itself (restore, the write read-back).
    The structured ``added`` and ``dropped`` lists are the same either way.
    """
    names = names or {}
    b, a = _Side(before), _Side(after)
    match = _match_folders(b.folders, a.folders)
    for f in b.folders:
        f.fid = f"b{f.ordinal}"
    for f in a.folders:
        f.fid = f"b{match[f.ordinal]}" if f.ordinal in match else f"a{f.ordinal}"
    b.index()
    a.index()
    bfold = {f.fid: f for f in b.folders}
    afold = {f.fid: f for f in a.folders}

    def label(key: Key) -> str:
        kind, ident = key
        if kind == "app":
            return str(names.get(ident) or ident)
        src = b.opaque.get(ident) or a.opaque.get(ident) or {}
        return str(src.get("label") or ident)

    def kind_of(key: Key) -> str:
        if key[0] == "app":
            return "app"
        src = b.opaque.get(key[1]) or a.opaque.get(key[1]) or {}
        return _KIND_WORD.get(str(src.get("kind")), "item")

    def show(key: Key) -> str:
        k = kind_of(key)
        return quote(label(key)) if k == "app" else f"{k} {quote(label(key))}"

    def tok_show(side: _Side, tok: Any) -> str:
        if isinstance(tok, tuple) and tok[0] == "folder":
            f = {x.fid: x for x in side.folders}[tok[1]]
            return f"folder {quote(f.name)}"
        return show(tok)

    def item_rec(key: Key) -> dict[str, Any]:
        return {
            "id": key[1],
            "kind": "app" if key[0] == "app" else "opaque",
            "type": kind_of(key),
            "label": label(key),
        }

    # ---- moves
    moves = []
    for key in a.order:
        if key in b.items and b.items[key].cid != a.items[key].cid:
            bp, ap = b.items[key], a.items[key]
            src, dst = bp.loc, ap.loc
            if src == dst:  # two different folders that read the same; tell them apart
                src, dst = f"{src} as it was", f"{dst} as it will be"
            moves.append(
                {
                    **item_rec(key),
                    "from": src,
                    "to": dst,
                    "position": ap.pos,
                    "_cid": ap.cid,
                    "_key": key,
                }
            )

    added = [{**item_rec(k), "at": a.items[k].loc, "_key": k} for k in a.order if k not in b.items]
    # Apps the new layout sends to the App Library are not dropped: they stay installed.
    library = set(layout.library_ids(after))
    to_library = [
        {**item_rec(k), "was_at": b.items[k].loc, "_key": k}
        for k in b.order
        if k not in a.items and k[0] == "app" and k[1] in library
    ]
    sent_keys = {r["_key"] for r in to_library}
    dropped = [
        {**item_rec(k), "was_at": b.items[k].loc, "_key": k}
        for k in b.order
        if k not in a.items and k not in sent_keys
    ]

    # ---- folders
    created = [
        {
            "name": f.name,
            "at": _where_str(f.where),
            "position": f.pos,
            "items": [k[1] for k in f.members],
            "_f": f,
        }
        for f in a.folders
        if f.fid not in bfold
    ]
    removed = [
        {"name": f.name, "was_at": _where_str(f.where), "_f": f}
        for f in b.folders
        if f.fid not in afold
    ]
    renamed = []
    fmoved = []
    for f in a.folders:
        old = bfold.get(f.fid)
        if old is None:
            continue
        if old.name != f.name:
            renamed.append({"from": old.name, "to": f.name, "at": _where_str(f.where), "_old": old})
        if old.where != f.where:
            fmoved.append(
                {"name": f.name, "from": _where_str(old.where), "to": _where_str(f.where), "_f": f}
            )

    # ---- reorders
    reordered: list[str] = []
    reorder_detail: list[tuple[str, list[str]]] = []
    reorder_moved: dict[str, list[str]] = {}
    for where in a.top:
        if where in b.top and _order_changed(b.tokens(where), a.tokens(where)):
            name = _where_str(where)
            reordered.append(name)
            reorder_detail.append((name, [tok_show(a, t) for t in a.tokens(where)]))
            new = a.tokens(where)
            reorder_moved[name] = [
                f"{tok_show(a, t)} to position {new.index(t) + 1}"
                for t in _out_of_order(b.tokens(where), new)
            ]
    for f in a.folders:
        old = bfold.get(f.fid)
        if old is None:
            continue
        same_set = set(old.members) == set(f.members)
        split_changed = same_set and [len(p) for p in old.pages] != [len(p) for p in f.pages]
        if _order_changed(old.members, f.members) or split_changed:
            reordered.append(f.desc)
            reorder_detail.append((f.desc, [show(k) for k in f.members]))

    unchanged = b.norm() == a.norm()

    # ---- lines: (text, number of changes it stands for)
    created_keys = {k for c in created for k in c["_f"].members}
    lines: list[tuple[str, int]] = []
    for chunk in _chunks(to_library, GROUP_CHUNK):
        parts = [f"{show(r['_key'])} (from {r['was_at']})" for r in chunk]
        lines.append(
            (
                f"Send to the App Library (off the Home Screen, still installed): "
                f"{', '.join(parts)}.",
                len(chunk),
            )
        )
    for c in created:
        f = c["_f"]
        parts = [show(k) for k in f.members]
        lines.append(
            (f"Create folder {quote(f.name)} on {_where_str(f.where)} with {_list_text(parts)}.", 1)
        )

    def dest_order(m: dict[str, Any]) -> tuple:
        cid = m["_cid"]
        if cid[0] == "folder":
            f = afold[cid[1]]
            return (2, f.ordinal, 0)
        return (0 if cid[0] == "dock" else 1, cid[1], 0)

    groups: dict[str, list[dict[str, Any]]] = {}
    for m in sorted((m for m in moves if m["_key"] not in created_keys), key=dest_order):
        groups.setdefault(m["to"], []).append(m)
    for dest, ms in groups.items():
        for chunk in _chunks(ms, GROUP_CHUNK):
            parts = [f"{show(m['_key'])} (from {m['from']})" for m in chunk]
            lines.append((f"Move to {dest}: {', '.join(parts)}.", len(chunk)))
    for fm in fmoved:
        lines.append((f"Move folder {quote(fm['name'])} from {fm['from']} to {fm['to']}.", 1))
    for name in reordered:
        where = "the Dock" if name == "Dock" else name
        moved = reorder_moved.get(name)
        if moved:
            lines.append((f"Reorder {where}: {_list_text(moved, 6)}.", 1))
        else:
            lines.append((f"Reorder {where}.", 1))
    for r in renamed:
        lines.append((f"Rename {r['_old'].desc} to {quote(r['to'])}.", 1))
    for r in removed:
        lines.append((f"Remove {r['_f'].desc}; its items move elsewhere.", 1))
    if dropped and membership_lines:
        parts = [show(d["_key"]) for d in dropped]
        lines.append((f"Not in the new layout: {_list_text(parts)}.", len(dropped)))
    if added and membership_lines:
        parts = [show(d["_key"]) for d in added]
        lines.append((f"Not in the current layout: {_list_text(parts)}.", len(added)))
    if b.npages != a.npages:
        lines.append((f"Home Screen pages: {b.npages} before, {a.npages} after.", 1))
    if unchanged:
        lines = [("No changes: the layouts are the same.", 0)]
    elif not lines and (membership_lines or not (added or dropped)):
        lines = [("Small changes only (see the structured diff).", 0)]
    if len(lines) > MAX_LINES:
        kept, rest = lines[: MAX_LINES - 1], lines[MAX_LINES - 1 :]
        lines = kept + [(f"…and {sum(max(n, 1) for _, n in rest)} more changes", 0)]

    # ---- manual steps
    steps: list[str] = []
    if a.npages > b.npages:
        steps.append(
            f"Add {a.npages - b.npages} Home Screen page(s): drag an icon past the right edge "
            "of the last page."
        )
    for r in renamed:
        steps.append(
            f"Rename {r['_old'].desc} to {quote(r['to'])}: touch and hold it, then Rename."
        )
    for c in created:
        f = c["_f"]
        mem = [show(k) for k in f.members]
        at = _where_str(f.where)
        if len(mem) >= 2:
            steps.append(
                f"Make folder {quote(f.name)} on {at}: put {mem[0]} and {mem[1]} on {at}, drag "
                f"{mem[0]} onto {mem[1]}, and name the folder {quote(f.name)}."
            )
            if mem[2:]:
                steps.append(f"Drag {_list_text(mem[2:], 20)} into folder {quote(f.name)}.")
        elif mem:
            steps.append(
                f"Make folder {quote(f.name)} on {at}: drag {mem[0]} onto any other app, name "
                f"the folder {quote(f.name)}, then drag the other app back out."
            )
    for r in to_library:
        steps.append(
            f"Remove {show(r['_key'])} from the Home Screen ({r['was_at']}): touch and hold "
            "it, tap Remove App, then Remove from Home Screen."
        )
    for m in sorted((m for m in moves if m["_key"] not in created_keys), key=dest_order):
        steps.append(
            f"Move {show(m['_key'])} from {m['from']} to {m['to']} (position {m['position']})."
        )
    for fm in fmoved:
        steps.append(f"Move folder {quote(fm['name'])} from {fm['from']} to {fm['to']}.")
    for name, seq in reorder_detail:
        where = "the Dock" if name == "Dock" else name
        steps.append(f"Arrange {where} in this order: {_list_text(seq, 40)}.")
    for r in removed:
        steps.append(
            f"{r['_f'].desc[0].upper()}{r['_f'].desc[1:]} disappears once its last "
            "item is moved out."
        )
    if a.npages < b.npages:
        steps.append("Empty Home Screen pages disappear on their own.")

    def public(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if not k.startswith("_")} for r in recs]

    return {
        "unchanged": unchanged,
        "moves": public(moves),
        "reordered": reordered,
        "folders": {
            "created": public(created),
            "removed": public(removed),
            "renamed": public(renamed),
            "moved": public(fmoved),
        },
        "added": public(added),
        "dropped": public(dropped),
        "to_app_library": public(to_library),
        "pages": {"before": b.npages, "after": a.npages},
        "lines": [t for t, _ in lines],
        "manual_steps": [] if unchanged else steps,
    }


def cmd_diff(args, ctx) -> dict[str, Any]:
    """`layout diff DRAFT`: the change versus the draft's snapshot, and the apply token.

    The token is given only for a draft that passes the check, is based on the latest
    snapshot and changes something. No phone needed.
    """
    draft = _load_draft(args.draft)
    snap = load_draft_snapshot(draft)
    if getattr(args, "against_latest", False):
        return _diff_against_latest(draft, snap)
    check = layout.conservation_check(snap["layout"], draft)
    latest = store.latest_snapshot_id(snap["udid"])
    d = diff_layouts(snap["layout"], draft, display_names(snap["sidecar"]))

    out: dict[str, Any] = {
        "snapshot": draft["snapshot"],
        "latest": latest,
        "check": check,
        "diff": d,
        "token": None,
    }
    if not check.get("ok"):
        out["token_withheld"] = "The draft fails `layout check`; fix the violations first."
    elif latest != draft["snapshot"]:
        out["token_withheld"] = (
            f"The draft is based on snapshot {draft['snapshot']}, but the latest is {latest}. "
            "Run `layout read` and redo the draft from the new layout."
        )
    elif d["unchanged"]:
        out["token_withheld"] = "The draft makes no changes; there is nothing to apply."
    else:
        out["token"] = confirm.apply_token(draft)
        out["hidden_pages"] = layout.HIDDEN_PAGES_NOTE
    if d.get("to_app_library"):
        free = free_cells(draft, snap["layout"]["device"]["grid"])
        if free:
            out["app_library_warning"] = (
                f"The draft sends {len(d['to_app_library'])} app(s) to the App Library but "
                f"leaves {free} free Home Screen cell(s). In testing on iOS 27, iOS put "
                "every sent app straight back into free cells. Tell the user before the yes; "
                "the read-back's app_library.put_back names any that come back."
            )
    return out


def free_cells(draft: dict[str, Any], grid: dict[str, Any]) -> int:
    """Empty Home Screen cells in a draft: each page's cols x rows less its items
    (widgets and stacks by footprint). Pages that overflow count as 0."""
    cap = grid["cols"] * grid["rows"]
    total = 0
    for page in draft.get("pages") or []:
        used = 0
        for it in page if isinstance(page, list) else []:
            size = it.get("size") if isinstance(it, dict) and "opaque" in it else None
            try:
                w, h = (int(n) for n in str(size).split("x")) if size else (1, 1)
            except ValueError:
                w, h = 1, 1
            used += w * h
        total += max(cap - used, 0)
    return total


def _diff_against_latest(draft: dict[str, Any], snap: dict[str, Any]) -> dict[str, Any]:
    """What still differs between the latest snapshot and a draft made from an older one.

    For checking changes the user made by hand: run `layout read`, then this. Opaque ids
    are renumbered by raw content, since they are numbered per snapshot. Never gives a
    token: a draft is applied only from the snapshot it was made from.
    """
    latest_id = store.latest_snapshot_id(snap["udid"])
    latest = store.load_snapshot(latest_id, snap["udid"]) if latest_id else snap
    rebased = align_opaque_ids(latest["sidecar"], draft, snap["sidecar"])
    rebased["snapshot"] = latest["meta"]["id"]
    names = {**display_names(snap["sidecar"]), **display_names(latest["sidecar"])}
    d = diff_layouts(latest["layout"], rebased, names)
    return {
        "snapshot": draft["snapshot"],
        "latest": latest["meta"]["id"],
        "against_latest": True,
        "check": layout.conservation_check(latest["layout"], rebased),
        "diff": d,
        "token": None,
        "token_withheld": "--against-latest only compares; it never gives an apply token.",
    }
