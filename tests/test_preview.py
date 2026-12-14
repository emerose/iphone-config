"""Tests for the HTML preview. No device needed: the fake device replays the fixture."""

from __future__ import annotations

import json
import plistlib
import re
from argparse import Namespace
from pathlib import Path

import pytest
from iphonectl import preview, store
from iphonectl.cli import Context
from iphonectl.device import FAKE_ENV
from iphonectl.errors import IphoneError

FIXTURE = Path(__file__).parent / "fixtures" / "main"
SIZES = {"small": "2x2", "medium": "4x2", "large": "4x4", "extraLarge": "4x6"}
PNG = b"\x89PNG\r\n\x1a\nfake"


def _load(name):
    with (FIXTURE / name).open("rb") as f:
        return plistlib.load(f)


def _simplify(raw, apps):
    """A minimal raw -> simplified conversion, independent of layout.py."""
    counters = {"w": 0, "s": 0, "c": 0, "u": 0}

    def opaque(prefix, kind, label, size=None):
        counters[prefix] += 1
        out = {"opaque": f"{prefix}{counters[prefix]}", "kind": kind, "label": label}
        if size:
            out["size"] = size
        return out

    def item(it):
        if it.get("listType") == "folder":
            return {
                "folder": it["displayName"],
                "pages": [[item(x) for x in p] for p in it["iconLists"]],
            }
        if it.get("iconType") == "custom":
            size = SIZES[it["gridSize"]]
            if "elements" in it:
                return opaque("s", "stack", "Stack", size)
            container = it.get("containerBundleIdentifier", "")
            label = (apps.get(container) or {}).get("CFBundleDisplayName") or container
            return opaque("w", "widget", label, size)
        if "webClipURL" in it:
            return opaque("c", "webclip", it.get("displayName", ""))
        return it.get("bundleIdentifier") or it["displayIdentifier"]

    return [item(x) for x in raw[0]], [[item(x) for x in p] for p in raw[1:]]


@pytest.fixture
def fixture_layout():
    m = _load("metrics.plist")
    apps = _load("apps.plist")
    dock, pages = _simplify(_load("icon_state.plist"), apps)
    layout = {
        "version": 1,
        "snapshot": "20261206T130401Z-deadbeef",
        "device": {
            "udid": "00000000-0000000000000000",
            "name": "Test iPhone",
            "ios": "27.2.1",
            "grid": {
                "cols": m["homeScreenIconColumns"],
                "rows": m["homeScreenIconRows"],
                "dock": m["homeScreenIconDockMaxCount"],
                "folder_cols": m["homeScreenIconFolderColumns"],
                "folder_rows": m["homeScreenIconFolderRows"],
                "max_pages": m["homeScreenIconMaxPages"],
            },
        },
        "dock": dock,
        "pages": pages,
    }
    return layout, apps


def _small_layout(items, cols=4, rows=6, dock=None):
    return {
        "version": 1,
        "snapshot": "s",
        "device": {
            "udid": "u",
            "name": "n",
            "ios": "1",
            "grid": {
                "cols": cols,
                "rows": rows,
                "dock": 4,
                "folder_cols": 3,
                "folder_rows": 3,
                "max_pages": 15,
            },
        },
        "dock": dock or [],
        "pages": [items],
    }


def test_fixture_renders_every_page_and_folder(fixture_layout):
    layout, apps = fixture_layout
    names, offloaded = preview.names_and_offloaded(apps)
    page = preview.render(layout, names, {}, offloaded)
    assert page.count('class="phone"') == len(layout["pages"]) == 6
    n_folders = sum(
        1 for p in layout["pages"] for it in p if isinstance(it, dict) and "folder" in it
    )
    assert n_folders == 8
    assert page.count('class="fpanel"') == n_folders
    assert page.count('class="cloud"') > 0
    assert "http" not in page.replace("http-equiv", "")  # nothing fetched from the network
    assert "<script" not in page


def test_grid_dimensions_come_from_metrics(fixture_layout):
    layout, apps = fixture_layout
    page = preview.render(layout, {}, {})
    assert 'class="grid page" style="--cols:4;--rows:6"' in page
    layout["device"]["grid"]["cols"] = 5
    page = preview.render(layout, {}, {})
    assert 'class="grid page" style="--cols:5;--rows:6"' in page
    assert 'class="dock"><div class="grid" style="--cols:4"' in page  # the Dock limit is still 4


def _sized(layout, width, height, icon=64.0, cols=4, rows=6):
    layout["device"]["screen"] = {"width": width, "height": height, "icon": icon}
    layout["device"]["grid"].update(cols=cols, rows=rows)
    return preview.render(layout, {}, {})


def _screen_vars(page: str) -> dict[str, float]:
    m = re.search(r"\.screen\.sized\{([^}]*)\}", page)
    assert m, "no screen size rule"
    return {k.strip("-"): float(v[:-2]) for k, v in (d.split(":") for d in m.group(1).split(";"))}


def test_every_page_is_drawn_at_the_phone_screen_size(fixture_layout):
    layout, _ = fixture_layout
    page = _sized(layout, 400.0, 860.0)
    pages = len(layout["pages"])
    assert pages > 1 and page.count('class="screen sized"') == pages
    v = _screen_vars(page)
    assert (v["w"], v["h"]) == (400 * preview.PX_PER_PT, 860 * preview.PX_PER_PT)
    # The grid's rows and the Dock fit inside the screen, whatever a page holds.
    rows_bottom = v["top"] + 6 * v["rowh"]
    assert rows_bottom <= v["h"] - v["dockh"] - v["dockb"]
    assert v["side"] * 2 + 4 * v["colw"] == pytest.approx(v["w"])
    assert "Screen 400x860 pt" in page


@pytest.mark.parametrize(
    "screen",
    [
        (466.0, 678.0, 64.0, 4, 5),  # a short, wide screen (a fold's outer display)
        (669.0, 951.0, 72.0, 6, 6),  # a large, nearly square screen (a fold's inner display)
        (375.0, 667.0, 60.0, 4, 5),
    ],
)
def test_screen_shape_and_grid_come_from_the_phone(fixture_layout, screen):
    layout, _ = fixture_layout
    width, height, icon, cols, rows = screen
    v = _screen_vars(_sized(layout, width, height, icon, cols, rows))
    assert v["w"] / v["h"] == pytest.approx(width / height, rel=1e-3)
    assert v["side"] * 2 + cols * v["colw"] == pytest.approx(v["w"], rel=1e-3)
    assert v["top"] + rows * v["rowh"] <= v["h"] - v["dockh"] - v["dockb"] + 0.01
    assert v["icon"] <= v["colw"] and v["icon"] < v["rowh"]


@pytest.mark.parametrize(
    "screen",
    [None, {}, {"width": 400}, {"width": "x", "height": 800, "icon": 60},
     {"width": 400, "height": 800, "icon": 0}, {"width": 400, "height": 80, "icon": 60}],
)  # fmt: skip
def test_without_a_usable_screen_size_pages_still_get_the_full_grid(fixture_layout, screen):
    layout, _ = fixture_layout
    layout["device"]["screen"] = screen
    page = preview.render(layout, {}, {})
    assert "screen sized" not in page and ".screen.sized{" not in page
    assert page.count('class="grid page"') == len(layout["pages"])


def test_untrusted_text_is_escaped():
    evil = '<script>alert("x")</script>'
    layout = _small_layout(
        [
            "com.evil",
            {"folder": evil, "pages": [["com.evil"]]},
            {"opaque": "w1", "kind": "widget", "label": evil, "size": "2x2"},
            {"opaque": "c1", "kind": "webclip", "label": evil},
        ]
    )
    layout["device"]["name"] = evil
    page = preview.render(layout, {"com.evil": evil}, {}, {"com.evil"})
    assert "<script" not in page
    assert "&lt;script&gt;" in page
    assert '"x"' not in page


def test_template_markers_in_names_are_not_expanded():
    layout = _small_layout(["a"])
    page = preview.render(layout, {"a": "{{BODY}}"}, {})
    assert "{{BODY}}" in page
    assert page.count('class="phone"') == 1


def test_widget_footprint_placement():
    items = ["a", {"opaque": "w1", "kind": "widget", "label": "W", "size": "2x2"}, "b", "c", "d"]
    placed = {
        (it if isinstance(it, str) else it["opaque"]): (r, c, w, h)
        for it, r, c, w, h in preview.place(items, 4)
    }
    assert placed["a"] == (0, 0, 1, 1)
    assert placed["w1"] == (0, 1, 2, 2)
    assert placed["b"] == (0, 3, 1, 1)
    assert placed["c"] == (1, 0, 1, 1)
    assert placed["d"] == (1, 3, 1, 1)


def test_medium_widget_wraps_to_next_row_and_overflow_is_flagged():
    items = ["a", {"opaque": "w1", "kind": "widget", "label": "W", "size": "4x2"}]
    placed = preview.place(items, 4)
    assert placed[1][1:] == (1, 0, 4, 2)
    assert preview.rows_used(placed) == 3
    page = preview.render(_small_layout(items, rows=2), {}, {})
    assert "grid overflowed" in page
    assert "grid-row:2/span 2;grid-column:1/span 4" in page


def test_icons_embedded_and_missing_icons_get_letters():
    layout = _small_layout(["com.a", "com.b"], dock=["com.a"])
    page = preview.render(
        layout, {"com.a": "Alpha", "com.b": "beta"}, {"com.a": PNG, "com.b": None}
    )
    assert page.count("data:image/png;base64,") == 1  # defined once, reused by class
    assert ">B</div>" in page


def test_cmd_preview_uses_cache_and_latest_snapshot(tmp_path, monkeypatch, fixture_layout):
    layout, _ = fixture_layout
    fake = tmp_path / "device"
    fake.mkdir()
    for f in FIXTURE.iterdir():
        (fake / f.name).write_bytes(f.read_bytes())
    (fake / "icons").mkdir()
    (fake / "icons" / "com.apple.mobilesafari.png").write_bytes(PNG)
    home = tmp_path / "home"
    shrunk = []
    monkeypatch.setattr(preview, "shrink_icons", shrunk.extend)
    monkeypatch.setenv(FAKE_ENV, str(fake))
    monkeypatch.setenv(store.HOME_ENV, str(home))
    udid = layout["device"]["udid"]

    ctx = Context(None)
    with pytest.raises(IphoneError) as e:
        preview.cmd_preview(Namespace(draft=None, out=None), ctx)
    assert e.value.code == "NOT_FOUND"

    for n, sid in enumerate(("20261205T000000Z-00000000", "20261206T130401Z-deadbeef")):
        meta = {"time": f"2026-12-0{5 + n}T00:00:00Z"}
        store.save_snapshot(udid, sid, [], layout | {"snapshot": sid}, {}, meta)

    first = preview.cmd_preview(Namespace(draft=None, out=None), ctx)
    assert first["path"].endswith("previews/20261206T130401Z-deadbeef.html")
    assert first["pages"] == 6
    assert first["icons_fetched"] == 1
    assert first["icons_missing"] == len(preview.app_ids(layout)) - 1
    assert (home / udid / "icons" / "com.apple.mobilesafari.png").read_bytes() == PNG
    assert shrunk == [home / udid / "icons" / "com.apple.mobilesafari.png"]
    html = Path(first["path"]).read_text()
    assert "20261206T130401Z-deadbeef" in html

    draft = tmp_path / "plan.json"
    draft.write_text(json.dumps(layout))
    out = tmp_path / "out" / "x.html"
    second = preview.cmd_preview(Namespace(draft=str(draft), out=str(out)), ctx)
    assert second["path"] == str(out.resolve())
    assert second["icons_cached"] == 1 and second["icons_fetched"] == 0
    assert "warnings" not in second
    assert len(shrunk) == 1  # cached icons are not shrunk again


def test_cmd_preview_rejects_bad_draft(tmp_path, monkeypatch):
    monkeypatch.setenv(FAKE_ENV, str(FIXTURE))
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(IphoneError) as e:
        preview.cmd_preview(Namespace(draft=str(bad), out=None), Context(None))
    assert e.value.code == "BAD_INPUT"


def test_unsafe_ids_are_not_used_as_cache_paths(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: None)

    class S:
        def icon_png(self, bid):
            return PNG

    icons, stats = preview.fetch_icons(S(), "u", ["../../evil", "com.ok"])
    assert icons["../../evil"] == PNG
    assert stats["icons_fetched"] == 2
    assert sorted(p.name for p in (tmp_path / "u" / "icons").iterdir()) == ["com.ok.png"]
    assert not re.search("evil", " ".join(str(p) for p in tmp_path.rglob("*")))


def test_a_lost_connection_stops_the_icon_fetch(tmp_path, monkeypatch):
    # One clear error instead of a page of missing icons; icons cached before it are
    # still shrunk.
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    shrunk: list[str] = []
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: shrunk.extend(p.name for p in paths))
    asked: list[str] = []

    class S:
        def icon_png(self, bid):
            asked.append(bid)
            if bid == "com.b":
                raise IphoneError("CONNECTION_FAILED", "Lost the connection.", "Check the cable.")
            return PNG

    with pytest.raises(IphoneError) as e:
        preview.fetch_icons(S(), "u", ["com.a", "com.b", "com.c"])
    assert e.value.code == "CONNECTION_FAILED"
    assert asked == ["com.a", "com.b"] and shrunk == ["com.a.png"]


# --------------------------------------------------------------------------- review fixes


def _grid_layout(**grid):
    layout = _small_layout(["a"])
    layout["device"]["grid"].update(grid)
    return layout


@pytest.mark.parametrize(
    "grid",
    [{"cols": 0}, {"cols": -1}, {"rows": 0}, {"folder_cols": 0}, {"dock": "4"}, {"cols": True}],
)
def test_bad_grid_is_bad_input_not_a_hang(grid):
    # cols=0 used to loop forever in place(); folder_cols=0 silently became 3.
    with pytest.raises(IphoneError) as e:
        preview.render(_grid_layout(**grid), {}, {})
    assert e.value.code == "BAD_INPUT"


def test_missing_folder_grid_is_not_a_constant():
    layout = _small_layout(["a"])
    del layout["device"]["grid"]["folder_cols"]
    with pytest.raises(IphoneError) as e:
        preview.render(layout, {}, {})
    assert e.value.code == "BAD_INPUT"


@pytest.mark.parametrize(
    "change",
    [
        {"pages": [5]},
        {"pages": ["abc"]},
        {"dock": "abc"},
        {"device": [1]},
        {"pages": [[{"folder": "F", "pages": "xy"}]]},
        {"pages": [[{"folder": "F", "pages": [5]}]]},
    ],
)
def test_malformed_containers_are_bad_input(change):
    layout = _small_layout(["a"]) | change
    with pytest.raises(IphoneError) as e:
        preview.render(layout, {}, {})
    assert e.value.code == "BAD_INPUT"


def test_overflowing_dock_folder_and_page_count_are_flagged():
    folder = {"folder": "F", "pages": [[f"f{i}" for i in range(10)], ["g"]]}
    layout = _small_layout([folder], dock=["a", "b", "c", "d", "e"])
    layout["device"]["grid"]["max_pages"] = 1
    layout["pages"].append(["h"])
    r = preview._Renderer(layout, {}, {}, frozenset())
    page = r.render(preview.TEMPLATE.read_text())
    text = " ".join(r.warnings)
    assert "Dock has 5 items" in text
    assert "Folder 'F' page 1 has 10 items" in text
    assert "page 2" not in text  # the folder's second page fits
    assert "2 pages" in text
    assert page.count('class="grid overflowed"') == 3  # Dock on each of 2 pages + folder
    assert "does not fit the folder grid" in page


def test_widget_and_webclip_inside_folder_and_empty_pages():
    folder = {
        "folder": "F",
        "pages": [[], [{"opaque": "c1", "kind": "webclip", "label": "Clip"}, "a"]],
    }
    layout = _small_layout([folder, {"opaque": "s1", "kind": "stack", "label": "S", "size": "2x2"}])
    layout["pages"].append([])
    page = preview.render(layout, {}, {})
    assert page.count('class="phone"') == 2
    assert "Folder page 2" in page and ">Clip<" in page
    assert "stack 2x2" in page


def test_huge_widget_size_does_not_stall():
    items = [{"opaque": "w1", "kind": "widget", "label": "W", "size": "4x99999999"}]
    placed = preview.place(items, 4, 6)
    assert placed[0][1:] == (0, 0, 4, 7)
    assert "grid overflowed" in preview.render(_small_layout(items), {}, {})


def test_lone_surrogate_in_draft_does_not_crash(tmp_path, monkeypatch):
    monkeypatch.setenv(FAKE_ENV, str(FIXTURE))
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: None)
    draft = tmp_path / "d.json"
    draft.write_text(json.dumps(_small_layout(["\ud800"])))  # valid JSON, invalid UTF-8
    out = preview.cmd_preview(Namespace(draft=str(draft), out=None), Context(None))
    assert Path(out["path"]).exists()


def test_store_home_with_tilde_is_shared_with_layout_read(tmp_path, monkeypatch, fixture_layout):
    # store.root() expands "~"; preview must look in the same place.
    layout, _ = fixture_layout
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(FAKE_ENV, str(FIXTURE))
    monkeypatch.setenv(store.HOME_ENV, "~/store")
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: None)
    udid = layout["device"]["udid"]
    store.save_snapshot(udid, "20261206T130401Z-deadbeef", [], layout, {}, {"time": "t"})
    out = preview.cmd_preview(Namespace(draft=None, out=None), Context(None))
    assert out["path"].startswith(str(tmp_path / "store"))


def test_partial_or_null_grid_is_filled_from_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv(FAKE_ENV, str(FIXTURE))
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: None)
    m = _load("metrics.plist")
    for device in (None, {"grid": {"cols": m["homeScreenIconColumns"]}}):
        layout = _small_layout(["a"]) | {"device": device}
        draft = tmp_path / "d.json"
        draft.write_text(json.dumps(layout))
        out = preview.cmd_preview(Namespace(draft=str(draft), out=None), Context(None))
        assert "warnings" not in out
        html = Path(out["path"]).read_text()
        assert f"--fcols:{m['homeScreenIconFolderColumns']}" not in html  # no folders here
        assert f"Grid {m['homeScreenIconColumns']}x{m['homeScreenIconRows']}" in html


def test_cmd_preview_reports_overflow_warnings(tmp_path, monkeypatch):
    monkeypatch.setenv(FAKE_ENV, str(FIXTURE))
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(preview, "shrink_icons", lambda paths: None)
    draft = tmp_path / "d.json"
    draft.write_text(json.dumps(_small_layout([str(i) for i in range(25)])))
    out = preview.cmd_preview(Namespace(draft=str(draft), out=None), Context(None))
    assert any("Page 1 does not fit" in w for w in out["warnings"])
    json.dumps(out)  # JSON-able
