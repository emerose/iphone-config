"""layout.py: raw <-> simplified conversion, summary, conservation check."""

from __future__ import annotations

import copy
import json
import plistlib
from datetime import datetime
from pathlib import Path

import pytest
from iphonectl import layout
from iphonectl.errors import IphoneError

FIXTURE = Path(__file__).parent / "fixtures" / "main"
DEVICE = {"udid": "U1", "name": "Test iPhone", "ios": "27.2.1"}


def load(name: str):
    with (FIXTURE / name).open("rb") as f:
        return plistlib.load(f)


@pytest.fixture(scope="module")
def metrics():
    return load("metrics.plist")


def app(bid: str, name: str = "") -> dict:
    return {
        "bundleIdentifier": bid,
        "bundleVersion": "1",
        "displayIdentifier": bid,
        "displayName": name or bid,
        "iconModDate": datetime(2026, 1, 2, 3, 4, 5),
    }


def offloaded(bid: str) -> dict:
    return {"displayIdentifier": bid, "displayName": bid}


def folder(name: str, *pages: list) -> dict:
    return {"displayName": name, "listType": "folder", "iconLists": list(pages)}


def widget(size: str = "small", container: str = "com.apple.weather") -> dict:
    return {
        "iconType": "custom",
        "elementType": "widget",
        "gridSize": size,
        "widgetIdentifier": "w",
        "bundleIdentifier": container + ".widget",
        "containerBundleIdentifier": container,
        "displayIdentifier": "00000000-0000-0000-0000-00000000000A",
        "allowsSuggestions": True,
        "allowsExternalSuggestions": False,
        "iconLists": [],
    }


def stack() -> dict:
    return {
        "iconType": "custom",
        "gridSize": "medium",
        "elements": [
            {
                "elementType": "widget",
                "widgetIdentifier": "a",
                "containerBundleIdentifier": "com.apple.mobiletimer",
                "uniqueIdentifier": "u1",
                "bundleIdentifier": "com.apple.mobiletimer.w",
            }
        ],
        "userSelectedElementIdentifier": "u1",
        "displayIdentifier": "00000000-0000-0000-0000-00000000000B",
        "allowsSuggestions": True,
        "allowsExternalSuggestions": False,
        "iconLists": [],
    }


def webclip(name: str = "Clip") -> dict:
    return {
        "displayIdentifier": "clip-1",
        "displayName": name,
        "iconModDate": datetime(2026, 1, 1),
        "webClipURL": "https://example.com/clip",
    }


def roundtrip(raw, metrics, apps=None):
    lay, side = layout.from_raw(copy.deepcopy(raw), metrics, DEVICE, "SID", apps)
    json.dumps(lay)  # the layout must be JSON-able
    # Through a plist as the store does, to be sure the sidecar survives serialisation.
    side = plistlib.loads(plistlib.dumps(side, fmt=plistlib.FMT_BINARY))
    assert layout.to_raw(lay, side) == raw
    return lay, side


# ---- round trip


def test_fixture_roundtrip(metrics):
    raw = load("icon_state.plist")
    lay, _ = roundtrip(raw, metrics, load("apps.plist"))
    assert lay["version"] == 1 and lay["snapshot"] == "SID"
    assert lay["device"]["grid"] == {
        "cols": 4,
        "rows": 6,
        "dock": 4,
        "folder_cols": 3,
        "folder_rows": 3,
        "max_pages": 15,
        "folder_max_pages": 15,
    }
    assert len(lay["dock"]) == 4 and len(lay["pages"]) == 6


def test_fixture_summary(metrics):
    apps = load("apps.plist")
    lay, _ = layout.from_raw(load("icon_state.plist"), metrics, DEVICE, "SID", apps)
    s = layout.summarize(lay, apps)
    assert s["pages"] == 6 and s["dock"] == 4
    assert s["folders"] == 8 and s["stacks"] == 1 and s["webclips"] == 2
    assert s["widgets"] == 3 and s["offloaded"] == 43 and s["unknown"] == 0
    assert "offloaded" not in layout.summarize(lay)


def test_fixture_opaque_items(metrics):
    lay, side = layout.from_raw(
        load("icon_state.plist"), metrics, DEVICE, "SID", load("apps.plist")
    )
    first, second = lay["pages"][0], lay["pages"][1]
    assert first[0] == {"opaque": "w1", "kind": "widget", "label": "Calendar", "size": "4x4"}
    assert second[0] == {"opaque": "w2", "kind": "widget", "label": "Weather", "size": "2x2"}
    assert second[1]["opaque"] == "s1" and second[1]["kind"] == "stack"
    assert second[2]["size"] == "4x2"
    assert set(side["opaque"]) == {"w1", "w2", "w3", "s1", "c1", "c2"}


def test_grid_comes_from_metrics(metrics):
    m = dict(metrics, homeScreenIconColumns=5, homeScreenIconRows=7)
    lay, _ = layout.from_raw([[]], m, DEVICE, "SID")
    assert lay["device"]["grid"]["cols"] == 5 and lay["device"]["grid"]["rows"] == 7


def test_screen_size_comes_from_metrics(metrics):
    m = dict(metrics, homeScreenWidth=669.0, homeScreenHeight=951.0, homeScreenIconWidth=72.0)
    lay, _ = layout.from_raw([[]], m, DEVICE, "SID")
    assert lay["device"]["screen"] == {"width": 669.0, "height": 951.0, "icon": 72.0}


@pytest.mark.parametrize("drop", ["homeScreenWidth", "homeScreenHeight", "homeScreenIconWidth"])
def test_screen_size_is_optional(metrics, drop):
    m = {k: v for k, v in metrics.items() if k != drop}
    lay, _ = layout.from_raw([[]], m, DEVICE, "SID")
    assert lay["device"]["screen"] == {}


def test_missing_metrics_is_an_error():
    with pytest.raises(IphoneError):
        layout.from_raw([[]], {}, DEVICE, "SID")


def test_synthetic_roundtrips(metrics):
    raw = [
        [app("com.apple.mobilephone"), folder("Dock folder", [app("a.dock")])],
        [],  # empty page
        [stack(), widget("large"), app("a.one"), offloaded("a.off")],
        [folder("Mixed", [app("a.two"), webclip()], [offloaded("a.three")])],  # multi-page
        [{"iconType": "custom", "mystery": 1}, {"something": "else"}, "not-a-dict"],
        [folder("Nested", [folder("Inner", [app("a.inner")])])],
    ]
    lay, side = roundtrip(raw, metrics, {"com.apple.weather": {"CFBundleDisplayName": "Weather"}})
    assert lay["dock"][0] == "com.apple.mobilephone"
    assert lay["dock"][1] == {"folder": "Dock folder", "pages": [["a.dock"]]}
    assert lay["pages"][0] == []
    p = lay["pages"][1]
    assert p[0]["kind"] == "stack" and p[0]["size"] == "4x2" and "Clock" not in p[0]["label"]
    assert p[1] == {"opaque": "w1", "kind": "widget", "label": "Weather", "size": "4x4"}
    assert p[2:] == ["a.one", "a.off"]
    mixed = lay["pages"][2][0]
    assert mixed["pages"][0][1] == {"opaque": "c1", "kind": "webclip", "label": "Clip"}
    assert mixed["pages"][1] == ["a.three"]
    assert [x["kind"] for x in lay["pages"][3]] == ["unknown"] * 3
    assert [x["opaque"] for x in lay["pages"][3]] == ["u1", "u2", "u3"]
    # A nested folder is kept opaque so it survives untouched.
    assert lay["pages"][4][0]["pages"][0][0]["kind"] == "unknown"
    assert layout.summarize(lay)["empty_pages"] == 1


def test_to_raw_follows_edits(metrics):
    raw = [[app("a.1")], [app("a.2"), widget(), folder("F", [app("a.3")])]]
    lay, side = layout.from_raw(raw, metrics, DEVICE, "SID")
    lay["dock"], lay["pages"] = (
        ["a.2"],
        [[{"opaque": "w1"}, "a.1"], [{"folder": "Renamed", "pages": [["a.3"]]}]],
    )
    out = layout.to_raw(lay, side)
    assert out[0] == [app("a.2")]
    assert out[1] == [widget(), app("a.1")]
    assert out[2] == [folder("Renamed", [app("a.3")])]


def test_to_raw_rejects_invented_items(metrics):
    lay, side = layout.from_raw([[app("a.1")]], metrics, DEVICE, "SID")
    lay["dock"].append("com.invented")
    with pytest.raises(IphoneError):
        layout.to_raw(lay, side)


# ---- conservation check


def snapshot(metrics):
    raw = [
        [app("d.1")],
        [widget("medium"), app("a.1"), folder("F", [app("a.2"), webclip()])],
        [app("a.3")],
    ]
    return layout.from_raw(raw, metrics, DEVICE, "SID")[0]


def test_check_identical_is_ok(metrics):
    snap = snapshot(metrics)
    r = layout.conservation_check(snap, copy.deepcopy(snap))
    assert r == {
        "ok": True,
        "missing": [],
        "duplicated": [],
        "unknown": [],
        "app_library": [],
        "violations": [],
    }


def test_check_reorganised_is_ok(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["dock"] = ["a.3"]
    draft["pages"] = [
        [{"opaque": "w1"}, {"folder": "G", "pages": [["d.1", "a.1"], ["a.2"]]}],
        [{"opaque": "c1"}],
    ]
    assert layout.conservation_check(snap, draft)["ok"]


def test_check_missing_duplicated_unknown(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"][1] = ["a.1", "com.new", {"opaque": "w9"}]  # drops a.3, dupes a.1
    r = layout.conservation_check(snap, draft)
    assert not r["ok"]
    assert r["missing"] == ["a.3"]
    assert r["duplicated"] == ["a.1"]
    assert r["unknown"] == ["com.new", "w9"]
    assert all(isinstance(v, str) for v in r["violations"])


def test_check_missing_inside_folder(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"][0][2]["pages"] = [["a.2"]]  # web clip dropped from the folder
    assert layout.conservation_check(snap, draft)["missing"] == ["c1"]


def test_check_structure(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["dock"] = ["d.1", "a.3", {"opaque": "w1"}, "x", "y"]
    draft["pages"] = [
        [{"folder": "Outer", "pages": [[{"folder": "Inner", "pages": [["a.1"]]}]]}],
        [{"folder": "Empty", "pages": [[]]}],
        [{"folder": "Big", "pages": [["a.2"] + [f"f{i}" for i in range(9)]]}],
        [{"opaque": "c1"}, 42],
    ]
    v = " | ".join(layout.conservation_check(snap, draft)["violations"])
    assert "nested" in v
    assert "'Empty' is empty" in v
    assert "folder page holds 9" in v
    assert "cannot go in a folder or the Dock" in v
    assert "The Dock has 5 items" in v
    assert "unrecognised item 42" in v


def test_check_page_capacity_counts_widget_footprint(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    # medium widget (8 cells) + 17 apps = 25 > 24
    extra = [f"z.{i}" for i in range(14)]
    draft["pages"] = [
        [{"opaque": "w1"}, "a.1", "a.3", {"folder": "F", "pages": [["a.2"]]}] + extra,
        [{"opaque": "c1"}],
    ]
    r = layout.conservation_check(snap, draft)
    assert any("Page 1 needs 25 cells; a page has 24" in v for v in r["violations"])


def test_check_page_limit(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"] += [[] for _ in range(20)]
    r = layout.conservation_check(snap, draft)
    assert any("limit is 15" in v for v in r["violations"])


def test_check_bad_shapes(metrics):
    snap = snapshot(metrics)
    assert not layout.conservation_check(snap, [])["ok"]
    r = layout.conservation_check(snap, {"dock": "x", "pages": "y"})
    assert not r["ok"] and len(r["missing"]) == 6


# ---- checks added after the skill evals


def _opaque_paths(lay):
    for p in lay["pages"]:
        for i, it in enumerate(p):
            if isinstance(it, dict) and "opaque" in it:
                yield p, i


def test_check_flags_edited_opaque_fields(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    page, i = next(_opaque_paths(draft))
    draft_item = dict(page[i], kind="webclip", label="HACK")
    page[i] = draft_item
    r = layout.conservation_check(snap, draft)
    assert not r["ok"]
    assert any("was edited" in v for v in r["violations"])


def test_check_allows_abbreviated_opaque_reference(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    page, i = next(_opaque_paths(draft))
    page[i] = {"opaque": page[i]["opaque"]}
    assert layout.conservation_check(snap, draft)["ok"]


def test_check_rejects_empty_page(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"].append([])
    r = layout.conservation_check(snap, draft)
    assert not r["ok"] and any("is empty" in v for v in r["violations"])


def test_check_folder_page_limit(metrics):
    snap = snapshot(metrics)
    snap["device"]["grid"]["folder_max_pages"] = 1
    draft = copy.deepcopy(snap)
    apps = [it for p in draft["pages"] for it in p if isinstance(it, str)][:2]
    draft["pages"] = [[it for it in p if it not in apps] for p in draft["pages"]]
    draft["pages"] = [p for p in draft["pages"] if p]
    draft["pages"][0].append({"folder": "F", "pages": [[apps[0]], [apps[1]]]})
    r = layout.conservation_check(snap, draft)
    assert any("the limit is 1" in v for v in r["violations"])


@pytest.mark.parametrize(
    "library, needle",
    [
        ("a.1", "must be a list"),
        ([1], "must be a list"),
        (["com.example.nope"], "not on the snapshot's Home Screen"),
        (["a.3", "a.3"], "listed 2 times"),
    ],
)
def test_check_refuses_a_bad_app_library_list(metrics, library, needle):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"] = [[x for x in p if x != "a.3"] for p in draft["pages"]]
    draft["pages"] = [p for p in draft["pages"] if p]
    draft[layout.LIBRARY_KEY] = library
    r = layout.conservation_check(snap, draft)
    assert not r["ok"] and any(needle in v for v in r["violations"]), r["violations"]


def test_check_accepts_apps_sent_to_the_app_library(metrics):
    snap = snapshot(metrics)
    draft = copy.deepcopy(snap)
    draft["pages"] = [[x for x in p if x != "a.3"] for p in draft["pages"]]
    draft["pages"] = [p for p in draft["pages"] if p]
    draft[layout.LIBRARY_KEY] = ["a.3"]
    r = layout.conservation_check(snap, draft)
    assert r["ok"] and r["app_library"] == ["a.3"], r["violations"]
    # Placed and listed at once is refused.
    draft["pages"][0].append("a.3")
    r = layout.conservation_check(snap, draft)
    assert not r["ok"] and any("both placed" in v for v in r["violations"])
    # The draft without the app and without the list is missing it.
    draft["pages"][0].remove("a.3")
    del draft[layout.LIBRARY_KEY]
    assert layout.conservation_check(snap, draft)["missing"] == ["a.3"]
