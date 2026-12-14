"""`layout preview`: render a simplified layout to a self-contained HTML page.

The page is offline: icons are embedded as base64 data URIs, there is no script and
no network access. Every piece of text in it comes from the phone or from a draft
and is escaped with ``html.escape``.

Items flow in row-major order. Widgets and stacks take their ``WxH`` footprint; each
item goes in the first free cell where it fits, which approximates SpringBoard.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from iphonectl import apps as apps_mod
from iphonectl import errors, store
from iphonectl import layout as layout_mod
from iphonectl.errors import IphoneError

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "preview-template.html"
GRID_KEYS = ("cols", "rows", "dock", "folder_cols", "folder_rows")

# Bundle ids from the phone become cache file names only if they look like bundle ids.
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

# Phone icons are ~200 px and ~80 KB; 128 px is enough for a 64 px tile at 2x and keeps
# a 500-icon page around 12 MB instead of 50 MB.
ICON_PX = 128

CLOUD_SVG = (
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 18H7a5 5 0 0 1-.6-9.96A6 6 0 0 1 '
    '18 9a4.5 4.5 0 0 1 1 9z"/></svg>'
)

# --widgets: planned widgets are drawn as opaque items of this kind; existing widgets and
# stacks may carry note lines under NOTES_KEY. Neither ever reaches a draft or the phone.
PLANNED = "planned"
NOTES_KEY = "_notes"
MAX_LINES = 4
MAX_TEXT = 80

# Pages are drawn at the phone's own size in points (device.screen), at this many CSS
# pixels per point, so every page of one phone is the same size and models compare true
# to scale. The insets below are proportions of the icon size or screen height that
# approximate SpringBoard; the sizes themselves always come from the phone.
PX_PER_PT = 0.75


def screen_geometry(screen: Any, cols: int, rows: int, dock: int) -> dict[str, float] | None:
    """CSS pixel sizes for drawing a page at the phone's size, or None without one."""
    if not isinstance(screen, dict):
        return None
    try:
        w, h, icon = (float(screen[k]) for k in ("width", "height", "icon"))
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 < w < 10_000 and 0 < h < 10_000 and 0 < icon < min(w, h)):
        return None
    side, top = icon * 0.4, h * 0.07
    dock_h, dock_b, dock_gap = icon * 1.45, icon * 0.2, icon * 0.35
    font = max(icon * 0.17, 9.0)
    label = font * 1.3 + 4
    colw = (w - 2 * side) / cols
    rowh = (h - top - dock_h - dock_b - dock_gap) / rows
    if rowh <= label:
        return None
    icon = min(icon, colw * 0.9, (rowh - label) * 0.95)
    dock_side = side / 2
    dcolw = (w - 2 * dock_side - icon * 0.4) / max(dock, 1)
    wmt = max((rowh - icon - label) / 2, 0)
    g = {
        "w": w, "h": h, "icon": icon, "side": side, "top": top, "colw": colw, "rowh": rowh,
        "font": font, "dockh": dock_h, "dockb": dock_b, "dockside": dock_side, "dcolw": dcolw,
        "wmx": (colw - icon) / 2, "wmt": wmt, "wmb": wmt + label,
    }  # fmt: skip
    return {k: round(v * PX_PER_PT, 2) for k, v in g.items()}


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


# --------------------------------------------------------------------------- placement


def footprint(item: Any, cols: int, rows: int | None = None) -> tuple[int, int]:
    """Cells (w, h) an item covers. Apps, folders and clips are 1x1.

    Width is capped at ``cols``; height at ``rows + 1``, enough to show an overflow
    without letting a silly size like ``4x99999999`` stall placement.
    """
    if isinstance(item, dict) and "opaque" in item:
        m = re.fullmatch(r"(\d+)x(\d+)", str(item.get("size", "")))
        if m:
            h = max(1, int(m.group(2)))
            if rows is not None:
                h = min(h, rows + 1)
            return max(1, min(int(m.group(1)), cols)), h
    return 1, 1


def place(
    items: list[Any], cols: int, rows: int | None = None
) -> list[tuple[Any, int, int, int, int]]:
    """Greedy row-major placement: each item goes in the first free cell where it fits.

    Returns (item, row, col, w, h) with zero-based row and col. Rows are unbounded,
    so a page that overflows the grid still places everything; callers compare the
    used rows against the grid.
    """
    taken: set[tuple[int, int]] = set()
    out = []
    for item in items:
        w, h = footprint(item, cols, rows)
        r = 0
        while True:
            spot = next(
                (
                    c
                    for c in range(cols - w + 1)
                    if all((r + dr, c + dc) not in taken for dr in range(h) for dc in range(w))
                ),
                None,
            )
            if spot is not None:
                break
            r += 1
        for dr in range(h):
            for dc in range(w):
                taken.add((r + dr, spot + dc))
        out.append((item, r, spot, w, h))
    return out


def rows_used(placed: list[tuple[Any, int, int, int, int]]) -> int:
    return max((r + h for _, r, _, _, h in placed), default=0)


# --------------------------------------------------------------------------- rendering


def _bad_shape(where: str, what: str) -> IphoneError:
    return IphoneError(
        errors.BAD_INPUT,
        f"The layout's {where} is not {what}.",
        "Keep the shape of `layout read` output: 'dock' is a list of items, 'pages' a list "
        "of lists, and each folder's 'pages' a list of lists.",
    )


def check_shape(layout: Any) -> None:
    """Raise BAD_INPUT unless the containers have the simplified layout's shape."""
    if not isinstance(layout, dict):
        raise _bad_shape("top level", "an object")
    if not isinstance(layout.get("device") or {}, dict):
        raise _bad_shape("device", "an object")
    if not isinstance(layout.get("dock") or [], list):
        raise _bad_shape("dock", "a list")
    pages = layout.get("pages")
    if not isinstance(pages, list):
        raise _bad_shape("pages", "a list")

    def check_items(items: Any, where: str) -> None:
        if not isinstance(items, list):
            raise _bad_shape(where, "a list")
        for n, it in enumerate(items):
            if isinstance(it, dict) and "folder" in it:
                fpages = it.get("pages") or []
                if not isinstance(fpages, list):
                    raise _bad_shape(f"{where}[{n}].pages", "a list")
                for k, fp in enumerate(fpages):
                    check_items(fp, f"{where}[{n}].pages[{k}]")

    check_items(layout.get("dock") or [], "dock")
    for i, page in enumerate(pages):
        check_items(page, f"pages[{i}]")


def app_ids(layout: dict[str, Any]) -> list[str]:
    """Every app id in the layout (Dock, pages, folders), first occurrence order."""
    seen: dict[str, None] = {}

    def walk(items: list[Any]) -> None:
        for it in items:
            if isinstance(it, str):
                seen.setdefault(it, None)
            elif isinstance(it, dict) and "folder" in it:
                for page in it.get("pages") or []:
                    walk(page)

    walk(layout.get("dock") or [])
    for page in layout.get("pages") or []:
        walk(page)
    return list(seen)


class _Renderer:
    def __init__(self, layout, names, icons, offloaded) -> None:
        self.layout = layout
        self.names = names
        self.icons = icons
        self.offloaded = offloaded
        check_shape(layout)
        grid = (layout.get("device") or {}).get("grid") or {}
        if not isinstance(grid, dict):
            grid = {}
        sizes = {}
        for key in GRID_KEYS:
            v = grid.get(key)
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise IphoneError(
                    errors.BAD_INPUT,
                    f"The layout's device.grid.{key} is {v!r}; it must be a positive integer.",
                    "Preview a layout produced by `layout read`, or keep the draft's "
                    "device.grid unchanged.",
                )
            sizes[key] = v
        self.cols, self.rows = sizes["cols"], sizes["rows"]
        self.dock_max = sizes["dock"]
        self.fcols, self.frows = sizes["folder_cols"], sizes["folder_rows"]
        max_pages = grid.get("max_pages")
        self.max_pages = max_pages if isinstance(max_pages, int) and max_pages > 0 else None
        screen = (layout.get("device") or {}).get("screen")
        self.geometry = screen_geometry(screen, self.cols, self.rows, self.dock_max)
        self.page_titles: dict[int, str] = {}  # from --widgets
        self.icon_class: dict[str, str] = {}  # app id -> CSS class holding its data URI
        self.folders: list[dict[str, Any]] = []  # in page order, for the expanded section
        self.warnings: list[str] = []  # things that would not fit on the phone

    def name(self, app_id: str) -> str:
        return self.names.get(app_id) or app_id

    def icon_css(self, app_id: str) -> str | None:
        """CSS class for an app's icon, or None when there is no icon."""
        if not self.icons.get(app_id):
            return None
        if app_id not in self.icon_class:
            self.icon_class[app_id] = f"i{len(self.icon_class)}"
        return self.icon_class[app_id]

    def letter_icon(self, app_id: str) -> str:
        digest = hashlib.sha1(app_id.encode("utf-8", "surrogatepass")).hexdigest()
        hue = int(digest[:4], 16) % 360
        initial = (self.name(app_id).strip()[:1] or "?").upper()
        return f'<div class="icon" style="background:hsl({hue},55%,50%)">{esc(initial)}</div>'

    # -- items
    def app(self, app_id: str, style: str = "") -> str:
        cls = self.icon_css(app_id)
        icon = f'<div class="icon {cls}"></div>' if cls else self.letter_icon(app_id)
        off = app_id in self.offloaded
        cloud = f'<span class="cloud" title="Offloaded">{CLOUD_SVG}</span>' if off else ""
        name = self.name(app_id)
        title = f"{name} ({app_id})" + (" - offloaded" if off else "")
        return (
            f'<div class="tile app{" offloaded" if off else ""}" style="{style}" '
            f'title="{esc(title)}">{icon}{cloud}<div class="label">{esc(name)}</div></div>'
        )

    def lines(self, item: dict[str, Any]) -> str:
        return "".join(f'<div class="wline">{esc(x)}</div>' for x in item.get(NOTES_KEY) or [])

    def planned(self, item: dict[str, Any], style: str = "") -> str:
        """A widget the user will add by hand (``--widgets``): dashed, with a badge."""
        app = item.get("app")
        cls = self.icon_css(app) if isinstance(app, str) else None
        head = f'<div class="wicon {cls}"></div>' if cls else ""
        title = str(item.get("title") or "")
        size = item.get("size", "")
        return (
            f'<div class="tile widget planned" style="{style}" '
            f'title="{esc(f"planned widget {size}: {title}")}">'
            f'<div class="whead">{head}<span class="wlabel">{esc(title)}</span></div>'
            f'{self.lines(item)}<span class="badge">add by hand</span></div>'
        )

    def opaque(self, item: dict[str, Any], style: str = "") -> str:
        kind = str(item.get("kind", "unknown"))
        label = str(item.get("label") or item.get("opaque") or "")
        if kind == PLANNED:
            return self.planned(item, style)
        if kind in ("widget", "stack"):
            size = item.get("size", "")
            return (
                f'<div class="tile widget {"stack" if kind == "stack" else ""}" style="{style}" '
                f'title="{esc(f"{kind} {size}: {label}")}"><div class="kind">{esc(kind)} '
                f'{esc(size)}</div><div class="wlabel">{esc(label)}</div>{self.lines(item)}</div>'
            )
        short = "web" if kind == "webclip" else "?"
        return (
            f'<div class="tile clip" style="{style}" title="{esc(f"{kind}: {label}")}">'
            f'<div class="icon">{esc(short)}</div><div class="label">{esc(label)}</div></div>'
        )

    def folder(self, item: dict[str, Any], style: str = "") -> str:
        self.folders.append(item)
        anchor = f"f{len(self.folders)}"
        pages = item.get("pages") or []
        first = [it for page in pages for it in page][: self.fcols * self.frows]
        minis = []
        for it in first:
            cls = self.icon_css(it) if isinstance(it, str) else None
            minis.append(f'<div class="mini {cls}"></div>' if cls else '<div class="mini"></div>')
        name = str(item.get("folder", ""))
        count = sum(len(p) for p in pages)
        return (
            f'<a class="tile folder" href="#{anchor}" style="{style}" '
            f'title="{esc(f"Folder {name}: {count} items")}">'
            f'<div class="icon" style="--fcols:{self.fcols}">{"".join(minis)}</div>'
            f'<div class="label">{esc(name)}</div></a>'
        )

    def item(self, it: Any, style: str = "") -> str:
        if isinstance(it, str):
            return self.app(it, style)
        if isinstance(it, dict) and "folder" in it:
            return self.folder(it, style)
        if isinstance(it, dict) and "opaque" in it:
            return self.opaque(it, style)
        return self.opaque({"kind": "unknown", "label": json.dumps(it)[:40]}, style)

    # -- containers
    def grid(self, items: list[Any], cols: int, rows: int, kind: str = "") -> tuple[str, bool]:
        placed = place(items, cols, rows)
        tiles = [
            self.item(it, f"grid-row:{r + 1}/span {h};grid-column:{c + 1}/span {w}")
            for it, r, c, w, h in placed
        ]
        overflow = rows_used(placed) > rows
        cls = " ".join(x for x in ("grid", "overflowed" if overflow else "", kind) if x)
        style = f"--cols:{cols};--rows:{rows}"
        return f'<div class="{cls}" style="{style}">{"".join(tiles)}</div>', overflow

    def dock(self) -> str:
        dock = self.layout.get("dock") or []
        tiles = "".join(self.item(it) for it in dock)
        cols = max(self.dock_max, len(dock), 1)
        cls = "grid"
        if len(dock) > self.dock_max:
            cls = "grid overflowed"
            self.warnings.append(
                f"The Dock has {len(dock)} items but holds at most {self.dock_max}."
            )
        return f'<div class="dock"><div class="{cls}" style="--cols:{cols}">{tiles}</div></div>'

    def page(self, index: int, items: list[Any], dock_html: str) -> str:
        grid, overflow = self.grid(items, self.cols, self.rows, "page")
        if overflow:
            self.warnings.append(f"Page {index} does not fit the {self.cols}x{self.rows} grid.")
        warn = ' <span class="warn">does not fit the grid</span>' if overflow else ""
        title = self.page_titles.get(index)
        name = f"Page {index}" + (f" · {esc(title)}" if title else "")
        return (
            f'<section class="phone" id="p{index}"><h3>{name} - {len(items)} items{warn}'
            f'</h3><div class="{self.screen_class()}">{grid}{dock_html}</div></section>'
        )

    def folder_panels(self) -> str:
        out = []
        for i, f in enumerate(self.folders, 1):
            pages = f.get("pages") or []
            body = []
            for n, page in enumerate(pages, 1):
                grid, overflow = self.grid(page, self.fcols, self.frows)
                warn = ""
                if overflow:
                    warn = ' <span class="warn">does not fit the folder grid</span>'
                    self.warnings.append(
                        f"Folder {f.get('folder', '')!r} page {n} has {len(page)} items but "
                        f"holds at most {self.fcols * self.frows}."
                    )
                body.append(
                    f'<div class="fpage"><div class="fpage-title">Folder page {n}{warn}</div>'
                    f"{grid}</div>"
                )
            if not body:
                body.append('<p class="empty">Empty folder</p>')
            out.append(
                f'<section class="fpanel" id="f{i}"><h3>{esc(f.get("folder", ""))}</h3>'
                f"{''.join(body)}</section>"
            )
        return "".join(out)

    def screen_class(self) -> str:
        return "screen sized" if self.geometry else "screen"

    def screen_style(self) -> str:
        """One rule sizing every page's screen to the phone's own size."""
        if not self.geometry:
            return ""
        vars_ = ";".join(f"--{k}:{v}px" for k, v in self.geometry.items())
        return f"<style>.screen.sized{{{vars_}}}</style>"

    def icon_styles(self) -> str:
        rules = []
        for app_id, cls in self.icon_class.items():
            data = base64.b64encode(self.icons[app_id]).decode("ascii")
            rules.append(f'.{cls}{{background-image:url("data:image/png;base64,{data}")}}')
        return "<style>" + "\n".join(rules) + "</style>"

    def render(self, template: str) -> str:
        device = self.layout.get("device") or {}
        pages = self.layout.get("pages") or []
        if self.max_pages is not None and len(pages) > self.max_pages:
            self.warnings.append(
                f"The layout has {len(pages)} pages but the phone holds at most {self.max_pages}."
            )
        dock_html = self.dock()
        page_html = "".join(self.page(i, p, dock_html) for i, p in enumerate(pages, 1))
        folders = self.folder_panels()
        library = layout_mod.library_ids(self.layout)
        library_html = "".join(self.app(a) for a in library)
        n_widgets = sum(
            1
            for p in pages
            for it in p
            if isinstance(it, dict) and it.get("kind") in ("widget", "stack")
        )
        n_planned = sum(
            1 for p in pages for it in p if isinstance(it, dict) and it.get("kind") == PLANNED
        )
        title = f"Home Screen - {device.get('name') or 'iPhone'}"
        sub = (
            f"{len(pages)} pages, {len(self.folders)} folders, {n_widgets} widgets, "
            + (f"{n_planned} planned widgets (added by hand), " if n_planned else "")
            + f"{len(app_ids(self.layout))} apps"
            + (f" ({len(library)} more sent to the App Library)" if library else "")
            + f". Grid {self.cols}x{self.rows}, "
            f"Dock {self.dock_max}. "
            + (
                f"Screen {device['screen']['width']:g}x{device['screen']['height']:g} pt. "
                if self.geometry
                else ""
            )
            + f"iOS {device.get('ios') or '?'}. "
            f"Snapshot {self.layout.get('snapshot') or '?'}."
        )
        body = (
            f'<h1>{esc(title)}</h1><p class="sub">{esc(sub)}</p>'
            f'<div class="pages">{page_html}</div>'
            + (f'<h2>Folders</h2><div class="folders">{folders}</div>' if folders else "")
            + (
                f"<h2>Sent to the App Library ({len(library)})</h2>"
                '<p class="sub">Off the Home Screen, still installed: find them in the App '
                f'Library or search.</p><div class="library">{library_html}</div>'
                if library
                else ""
            )
            + self.screen_style()
            + self.icon_styles()
        )
        values = {"TITLE": esc(title), "BODY": body}
        # One pass, so text substituted for one marker is never re-scanned for another.
        return re.sub(r"\{\{(TITLE|BODY)\}\}", lambda m: values[m.group(1)], template)


def render(
    layout: dict[str, Any],
    names: dict[str, str],
    icons: dict[str, bytes | None],
    offloaded: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Render a simplified layout to a self-contained HTML page."""
    return _Renderer(layout, names, icons, offloaded).render(TEMPLATE.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- command


def latest_snapshot_layout(udid: str) -> Path | None:
    """The newest snapshot's layout.json, as `layout snapshots` orders them."""
    sid = store.latest_snapshot_id(udid)
    return store.snapshot_path(udid, sid) / "layout.json" if sid else None


def load_layout(path: Path) -> dict[str, Any]:
    try:
        layout = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise IphoneError(errors.NOT_FOUND, f"No such draft: {path}", "Check the path.") from e
    except (OSError, ValueError) as e:
        raise IphoneError(
            errors.BAD_INPUT, f"Cannot read {path} as JSON: {e}", "Fix the draft's JSON syntax."
        ) from e
    if not isinstance(layout, dict) or not isinstance(layout.get("pages"), list):
        raise IphoneError(
            errors.BAD_INPUT,
            f"{path} is not a layout: expected an object with 'pages' and 'dock'.",
            "Start the draft from the output of `layout read`.",
        )
    check_shape(layout)
    return layout


def fetch_icons(session, udid: str, ids: list[str]) -> tuple[dict[str, bytes | None], dict]:
    """Icons for ids, from the on-disk cache or the phone. Only uncached ids are fetched.
    An error from the phone (``device.ICON_FATAL``) stops the fetch and is raised."""
    cache = store.icons_dir(udid)
    icons: dict[str, bytes | None] = {}
    stats = {"icons_fetched": 0, "icons_cached": 0, "icons_missing": 0}
    new: list[Path] = []
    started = time.monotonic()
    try:
        for app_id in ids:
            path = cache / f"{app_id}.png" if SAFE_ID.fullmatch(app_id) else None
            if path is not None and path.exists():
                icons[app_id] = path.read_bytes()
                stats["icons_cached"] += 1
                continue
            # A lost connection or a locked phone raises here and ends the preview.
            data = session.icon_png(app_id)
            if data:
                stats["icons_fetched"] += 1
                if path is not None:
                    path.write_bytes(data)
                    new.append(path)
            else:
                stats["icons_missing"] += 1
            icons[app_id] = data or None
    finally:
        # Icons cached before an error are shrunk too, so the cache holds only small ones.
        if new:
            shrink_icons(new)
    for path in new:
        icons[path.stem] = path.read_bytes()
    stats["fetch_seconds"] = round(time.monotonic() - started, 1)
    return icons, stats


def shrink_icons(paths: list[Path]) -> None:
    """Downscale cached icons in place with macOS ``sips``; leave them as-is without it."""
    sips = shutil.which("sips")
    if sips:
        subprocess.run(
            [sips, "-Z", str(ICON_PX), *map(str, paths)], capture_output=True, check=False
        )


def names_and_offloaded(apps: dict[str, dict[str, Any]]) -> tuple[dict[str, str], set[str]]:
    names = {}
    offloaded = set()
    for bid, info in apps.items():
        names[bid] = apps_mod.display_name(info, bid)
        if info.get("IsDemotedApp") or info.get("IsPlaceholder"):
            offloaded.add(bid)
    return names, offloaded


def _restore_opaque(layout: dict[str, Any], warnings: list[str]) -> None:
    """Draw opaque items as the snapshot has them: a draft may move them, never edit them."""
    sid = layout.get("snapshot")
    if not isinstance(sid, str):
        return
    try:
        snap = store.load_snapshot(sid, (layout.get("device") or {}).get("udid"))
    except IphoneError:
        try:
            snap = store.load_snapshot(sid)
        except IphoneError:
            return
    originals = {}

    def collect(items):
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("opaque"), str):
                originals[it["opaque"]] = it
            elif isinstance(it, dict) and isinstance(it.get("pages"), list):
                for p in it["pages"]:
                    if isinstance(p, list):
                        collect(p)

    snap_layout = snap["layout"]
    collect(snap_layout.get("dock") or [])
    for p in snap_layout.get("pages") or []:
        collect(p)
    edited: list[str] = []

    def fix(items):
        for i, it in enumerate(items):
            if isinstance(it, dict) and isinstance(it.get("opaque"), str):
                orig = originals.get(it["opaque"])
                if orig is not None:
                    if any(orig.get(k) != v for k, v in it.items()):
                        edited.append(it["opaque"])
                    items[i] = orig
            elif isinstance(it, dict) and isinstance(it.get("pages"), list):
                for p in it["pages"]:
                    if isinstance(p, list):
                        fix(p)

    if isinstance(layout.get("dock"), list):
        fix(layout["dock"])
    for p in layout.get("pages") or []:
        if isinstance(p, list):
            fix(p)
    if edited:
        warnings.append(
            f"Opaque items {', '.join(sorted(edited))} were edited in the draft; "
            "drawn as the snapshot has them."
        )


def _bad_widgets(message: str) -> IphoneError:
    return IphoneError(
        errors.BAD_INPUT,
        f"--widgets: {message}",
        "Fix the widgets file; its format is in references/home-cleanup.md, 'Mockups'.",
    )


def _text_lines(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise _bad_widgets(f"{where} must be a list of strings.")
    return [x[:MAX_TEXT] for x in value[:MAX_LINES]]


def load_widgets(path: str) -> dict[str, Any]:
    p = Path(path).expanduser()
    try:
        spec = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise IphoneError(errors.NOT_FOUND, f"No widgets file at {p}.", "Check the path.") from e
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise _bad_widgets(f"{p} is not readable JSON: {e}") from e
    if not isinstance(spec, dict) or not isinstance(spec.get("pages", {}), dict):
        raise _bad_widgets("expected an object with 'pages' keyed by page number.")
    return spec


def apply_widgets(layout: dict[str, Any], spec: dict[str, Any], cols: int, rows: int):
    """Put planned widgets, replacements and notes from ``spec`` into ``layout`` (a copy
    used only for drawing). Returns (page titles, app ids whose icons the widgets use)."""
    pages = layout.get("pages") or []
    titles: dict[int, str] = {}
    icon_ids: list[str] = []

    def planned(w: Any, where: str, size: str | None = None) -> dict[str, Any]:
        if not isinstance(w, dict) or not isinstance(w.get("title"), str):
            raise _bad_widgets(f"{where} must be an object with a 'title'.")
        size = size or f"{w.get('cols')}x{w.get('rows')}"
        m = re.fullmatch(r"(\d+)x(\d+)", size)
        if not m or not (1 <= int(m.group(1)) <= cols and 1 <= int(m.group(2)) <= rows):
            raise _bad_widgets(f"{where}: size {size} does not fit a {cols}x{rows} page.")
        app = w.get("app")
        if app is not None and not (isinstance(app, str) and SAFE_ID.fullmatch(app)):
            raise _bad_widgets(f"{where}: 'app' must be a bundle id.")
        if app:
            icon_ids.append(app)
        return {
            "opaque": f"+{len(icon_ids)}-{where}",
            "kind": PLANNED,
            "size": size,
            "title": w["title"][:MAX_TEXT],
            "app": app,
            NOTES_KEY: _text_lines(w.get("lines"), f"{where}.lines"),
        }

    for key, ps in spec.get("pages", {}).items():
        if not (isinstance(key, str) and key.isdigit() and 1 <= int(key) <= len(pages)):
            raise _bad_widgets(f"page {key!r} is not a page of this layout (1-{len(pages)}).")
        if not isinstance(ps, dict):
            raise _bad_widgets(f"page {key} must be an object.")
        n = int(key)
        page = pages[n - 1]
        if isinstance(ps.get("title"), str):
            titles[n] = ps["title"][:MAX_TEXT]
        by_id = {
            it["opaque"]: i
            for i, it in enumerate(page)
            if isinstance(it, dict) and isinstance(it.get("opaque"), str)
        }
        for oid, w in (ps.get("replace") or {}).items():
            if oid not in by_id:
                raise _bad_widgets(f"page {key} has no widget or stack {oid!r} to replace.")
            orig = page[by_id[oid]]
            page[by_id[oid]] = planned(w, f"page {key} replace {oid}", str(orig.get("size")))
        for oid, lines in (ps.get("notes") or {}).items():
            if oid not in by_id:
                raise _bad_widgets(f"page {key} has no widget or stack {oid!r} to annotate.")
            i = by_id[oid]
            page[i] = {**page[i], NOTES_KEY: _text_lines(lines, f"page {key} notes {oid}")}
        added = ps.get("add") or []
        if not isinstance(added, list):
            raise _bad_widgets(f"page {key} 'add' must be a list.")
        page[:0] = [planned(w, f"page {key} add {i + 1}") for i, w in enumerate(added)]
    return titles, icon_ids


def cmd_preview(args, ctx) -> dict[str, Any]:
    # Refuse a repo path before the phone is read or icons are cached.
    out_arg = store.guard_destination(args.out, "--out") if args.out else None
    session = ctx.session()
    udid = session.ref.udid
    warnings = []
    if args.draft:
        src = Path(args.draft)
        layout = load_layout(src)
        stem = src.stem
        draft_udid = (layout.get("device") or {}).get("udid")
        if draft_udid and draft_udid != udid:
            warnings.append(
                f"The draft is for device {draft_udid} but {udid} is connected; names and "
                "icons come from the connected phone."
            )
    else:
        src = latest_snapshot_layout(udid)
        if src is None:
            raise IphoneError(
                errors.NOT_FOUND,
                "No snapshot of this phone yet.",
                "Run `scripts/iphone layout read` first, or pass a draft file.",
            )
        layout = load_layout(src)
        stem = src.parent.name

    _restore_opaque(layout, warnings)

    # Grid and screen sizes come from the phone's metrics for anything the layout lacks
    # (a layout read before the screen size was recorded has no device.screen).
    if not isinstance(layout.get("device"), dict):
        layout["device"] = {}
    grid = layout["device"].get("grid")
    grid = dict(grid) if isinstance(grid, dict) else {}
    screen = layout["device"].get("screen")
    if any(grid.get(k) is None for k in layout_mod.METRIC_KEYS) or not screen:
        m = session.icon_metrics()
        for key, metric in layout_mod.METRIC_KEYS.items():
            if grid.get(key) is None and m.get(metric) is not None:
                grid[key] = m[metric]
        if not screen:
            layout["device"]["screen"] = layout_mod.screen_from_metrics(m)
    layout["device"]["grid"] = grid

    names, offloaded = names_and_offloaded(session.apps())
    renderer = _Renderer(layout, names, {}, offloaded)  # validates the grid before fetching
    extra: list[str] = []
    widgets_path = getattr(args, "widgets", None)
    if widgets_path:
        renderer.page_titles, extra = apply_widgets(
            layout, load_widgets(widgets_path), renderer.cols, renderer.rows
        )
    library = layout_mod.library_ids(layout)
    ids = list(dict.fromkeys([*app_ids(layout), *library, *extra]))
    icons, stats = fetch_icons(session, udid, ids)
    renderer.icons = icons
    page = renderer.render(TEMPLATE.read_text(encoding="utf-8"))
    warnings.extend(renderer.warnings)

    out = out_arg if out_arg is not None else store.previews_dir(udid) / f"{stem}.html"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        store.write_replace(out, page.encode("utf-8", errors="replace"))
    except OSError as e:
        raise IphoneError(
            errors.BAD_INPUT if args.out else errors.STORE_UNWRITABLE,
            f"Cannot write {out}: {e}",
            "Pick a writable --out path."
            if args.out
            else "Check that the store directory is writable (`layout snapshots` shows its root).",
        ) from e
    data: dict[str, Any] = {"path": str(out.resolve()), "pages": len(layout["pages"]), **stats}
    data["size_mb"] = round(len(page) / 1e6, 1)
    if warnings:
        data["warnings"] = warnings
    return data
