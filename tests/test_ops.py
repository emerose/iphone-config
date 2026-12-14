"""ops.py: pure draft edits and `layout edit` (cmd_edit). Synthetic data only."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

import pytest
from conftest import MAIN, run_cli
from iphonectl import errors, layout_cmds, ops, store
from iphonectl.errors import IphoneError

GRID = {
    "cols": 4,
    "rows": 6,
    "dock": 4,
    "folder_cols": 3,
    "folder_rows": 3,
    "max_pages": 15,
    "folder_max_pages": 3,
}


def mk(dock, pages, **grid) -> dict:
    return {
        "version": 1,
        "snapshot": "S",
        "device": {"grid": {**GRID, **grid}},
        "dock": dock,
        "pages": pages,
    }


def W(oid="w1", kind="widget"):
    return {"opaque": oid, "kind": kind, "label": "Weather", "size": "2x2"}


def F(name, *pages):
    return {"folder": name, "pages": [list(p) for p in pages]}


def apps(prefix: str, n: int) -> list[str]:
    return [f"com.example.{prefix}{i}" for i in range(1, n + 1)]


def bad(fn, *a, **kw) -> IphoneError:
    with pytest.raises(IphoneError) as e:
        fn(*a, **kw)
    assert e.value.code == errors.BAD_INPUT
    return e.value


def base() -> dict:
    return mk(
        ["d1", "d2"],
        [
            [W(), "a1", "a2", F("Tools", ["f1", "f2"])],
            ["b1", "b2"],
        ],
    )


# --------------------------------------------------------------------------- locations


def test_parse_loc():
    assert ops.parse_loc("dock") == ops.Loc("dock")
    assert ops.parse_loc("page:3") == ops.Loc("page", page=3)
    assert ops.parse_loc("folder:2.5") == ops.Loc("folder", page=2, item=5)
    assert ops.parse_loc("folder:2.5/3") == ops.Loc("folder", page=2, item=5, fpage=3)
    assert ops.parse_loc("folder:dock.1") == ops.Loc("folder", page="dock", item=1)
    for t in ("page:0", "page:x", "folder:0.1", "folder:1.0", "folder:1.1/0", "Dock", "p:1"):
        bad(ops.parse_loc, t)


# --------------------------------------------------------------------------- move


def test_move_appends_and_does_not_mutate_input():
    d = base()
    before = copy.deepcopy(d)
    new, info = ops.move(d, "a1", "page:2")
    assert d == before
    assert new["pages"][1] == ["b1", "b2", "a1"]
    assert info["from"] == {"in": "page:1", "index": 2}
    assert info["to"] == {"in": "page:2", "index": 3}


def test_move_index_is_final_position():
    new, info = ops.move(base(), "b2", "page:2", index=1)
    assert new["pages"][1] == ["b2", "b1"]
    new, _ = ops.move(base(), "a1", "page:1", index=4)
    assert new["pages"][0][1:] == ["a2", F("Tools", ["f1", "f2"]), "a1"]


def test_move_index_out_of_range_is_an_error():
    e = bad(ops.move, base(), "a1", "page:2", index=4)
    assert "out of range" in e.message
    bad(ops.move, base(), "a1", "page:2", index=0)
    ops.move(base(), "a1", "page:2", index=3)  # one past the end is fine


def test_moving_last_app_off_a_page_removes_the_page():
    d = mk([], [["x"], ["y"]])
    new, info = ops.move(d, "x", "page:2")
    assert new["pages"] == [["y", "x"]]
    assert info["removed"]["pages"] == [1]
    assert info["to"] == {"in": "page:1", "index": 2}  # position after clean-up


def test_move_to_new_last_page():
    new, info = ops.move(base(), "a1", "page:3")
    assert new["pages"][2] == ["a1"]
    bad(ops.move, base(), "a1", "page:4")
    full = mk([], [["x", "w"], ["y"]], max_pages=2)
    assert "limit" in bad(ops.move, full, "x", "page:3").message
    emptied = mk([], [["x"], ["y"]], max_pages=2)  # page 1 empties: still 2 pages
    assert ops.move(emptied, "x", "page:3")[0]["pages"] == [["y"], ["x"]]


def test_moving_folders_last_item_out_removes_the_folder():
    d = mk([], [["a", F("Solo", ["z"])]])
    new, info = ops.move(d, "z", "page:1", index=1)
    assert new["pages"] == [["z", "a"]]
    # Reported at its place after the edit, before clean-up.
    assert info["removed"]["folders"] == [{"folder": "Solo", "at": "folder:1.3"}]
    assert info["from"] == {"in": "folder:1.2/1", "index": 1}


def test_move_into_folder_first_page_with_room_then_overflow():
    full = apps("p", 9)
    d = mk([], [["a", "b", F("Big", full, ["q1"])]])
    new, info = ops.move(d, "a", "folder:1.3")
    assert new["pages"][0][1]["pages"][1] == ["q1", "a"]
    assert info["to"] == {"in": "folder:1.2/2", "index": 2}

    d = mk([], [["a", F("Big", full)]])
    new, info = ops.move(d, "a", "folder:1.2")
    assert new["pages"][0][0]["pages"] == [full, ["a"]]
    assert info["removed"]["pages"] == []


def test_move_into_folder_explicit_page_and_limit():
    full = apps("p", 9)
    d = mk([], [["a", F("Big", full, ["q1"])]])
    new, _ = ops.move(d, "a", "folder:1.2/1", index=1)
    assert new["pages"][0][0]["pages"][0][0] == "a"  # capacity is layout check's job
    new, _ = ops.move(d, "a", "folder:1.2/3")
    assert new["pages"][0][0]["pages"][2] == ["a"]
    bad(ops.move, d, "a", "folder:1.2/4")
    capped = mk([], [["a", F("Big", full, apps("q", 9), apps("r", 9))]])
    assert "full" in bad(ops.move, capped, "a", "folder:1.2").message


def test_move_into_folder_with_index_uses_first_page():
    d = mk([], [["a", F("T", ["x", "y"], ["z"])]])
    new, _ = ops.move(d, "a", "folder:1.2", index=2)
    assert new["pages"][0][0]["pages"] == [["x", "a", "y"], ["z"]]


def test_move_into_folder_with_index_skips_full_first_page():
    full = apps("x", 9)
    d = mk([], [[F("A", full, ["y"])], ["a1"]])
    new, info = ops.move(d, "a1", "folder:1.1", index=2)
    assert new["pages"] == [[F("A", full, ["y", "a1"])]]
    assert info["to"] == {"in": "folder:1.1/2", "index": 2}
    d = mk([], [[F("A", full)], ["a1"]])
    new, _ = ops.move(d, "a1", "folder:1.1", index=1)  # all full: a new page
    assert new["pages"] == [[F("A", full, ["a1"])]]
    bad(ops.move, d, "a1", "folder:1.1", index=2)


def test_limits_are_checked_after_cleanup():
    solo = mk(["d1", "d2", "d3", F("Solo", ["x"])], [["a1"]])
    new, _ = ops.move(solo, "x", "dock")
    assert new["dock"] == ["d1", "d2", "d3", "x"]
    pair = mk(["d1", "d2", "d3", F("Pair", ["x", "y"])], [["a1"]])
    new, info = ops.apply(pair, "create-folder", ["New", "x", "y"])
    assert new["dock"] == ["d1", "d2", "d3", F("New", ["x", "y"])]
    capped = mk([], [["a"], ["b"], ["c"]], max_pages=3)
    new, _ = ops.apply(capped, "create-folder", ["N", "b", "c", "--at", "page:4"])
    assert new["pages"] == [["a"], [F("N", ["b", "c"])]]
    new, _ = ops.move(capped, "c", "page:4")
    assert new["pages"] == [["a"], ["b"], ["c"]]
    assert (
        "limit is 2"
        in bad(ops.move, mk([], [["a", "b"], ["c"]], max_pages=2), "a", "page:3").message
    )
    assert "limit" in bad(ops.move, pair, "a1", "dock").message


def test_huge_location_numbers_are_bad_input():
    d = mk([], [["a1"]])
    big = "9" * 5000
    bad(ops.apply, d, "move", ["a1", "page:" + big])
    bad(ops.apply, d, "rename-folder", ["folder:1." + big, "N"])
    bad(ops.apply, d, "sort", ["page:" + big])
    bad(ops.parse_loc, "folder:1.1/" + big)


def test_dock_limits():
    d = mk(["d1", "d2", "d3", "d4"], [["a"]])
    assert "limit" in bad(ops.move, d, "a", "dock").message
    new, _ = ops.move(d, "d4", "dock", index=1)  # reorder within a full Dock is fine
    assert new["dock"] == ["d4", "d1", "d2", "d3"]


def test_widgets_refused_in_dock_and_folders():
    d = base()
    assert "widget" in bad(ops.move, d, "w1", "dock").message
    bad(ops.move, d, "w1", "folder:1.4")
    abbreviated = mk([], [[{"opaque": "s1"}, "a"]])
    bad(ops.move, abbreviated, "s1", "dock")
    new, _ = ops.move(d, "w1", "page:2")
    assert new["pages"][1][-1] == W()  # moved whole, unchanged


def test_webclip_may_go_in_folder():
    d = mk([], [[{"opaque": "c1", "kind": "webclip", "label": "Clip"}, F("T", ["x"])]])
    new, _ = ops.move(d, "c1", "folder:1.2")
    assert new["pages"][0][0]["pages"][0][-1]["opaque"] == "c1"


def test_move_folder_by_location():
    new, info = ops.move(base(), "folder:1.4", "dock")
    assert new["dock"][-1] == F("Tools", ["f1", "f2"])
    assert info["item"] == {"folder": "Tools"}
    d = mk([], [[F("A", ["x"]), F("B", ["y"])]])
    assert "inside folders" in bad(ops.move, d, "folder:1.1", "folder:1.2").message


def test_unknown_and_duplicate_items():
    assert "No app" in bad(ops.move, base(), "com.nope", "page:1").message
    d = mk([], [["x", "x"]])
    assert "2 times" in bad(ops.move, d, "x", "page:1").message
    bad(ops.move, base(), "folder:1.1", "page:2")  # item 1 is a widget, not a folder
    bad(ops.move, base(), "folder:9.1", "page:2")


def test_opaque_id_wins_over_same_named_app():
    d = mk([], [[W(), "w1", "a"]])  # "w1" as a string would be an app id
    new, info = ops.move(d, "w1", "page:2")
    assert info["item"] == {"opaque": "w1"}
    assert new["pages"] == [["w1", "a"], [W()]]
    new, info = ops.move(mk([], [["w1", "a"]]), "w1", "page:2")
    assert info["item"] == "w1"


def test_bad_draft_shape():
    bad(ops.move, {"dock": [], "pages": "x"}, "a", "page:1")
    bad(ops.move, mk([], [[{"folder": "X", "pages": "no"}]]), "a", "page:1")
    bad(ops.move, {"dock": [], "pages": [["a"]]}, "a", "page:1")  # no grid


def test_cleanup_removes_preexisting_empties():
    d = mk([], [["a", F("T", ["x"], [])], [], ["b"]])
    new, info = ops.move(d, "a", "page:3")
    assert new["pages"] == [[F("T", ["x"])], ["b", "a"]]
    assert info["removed"]["folder_pages"] == [{"folder": "T", "at": "folder:1.1", "pages": [2]}]
    assert info["removed"]["pages"] == [2]


# --------------------------------------------------------------------------- swap


def test_swap_across_folder_and_page():
    new, info = ops.swap(base(), "a1", "f2")
    assert new["pages"][0][1] == "f2"
    assert new["pages"][0][3]["pages"] == [["f1", "a1"]]
    assert info["a_was"] == {"in": "page:1", "index": 2}
    assert info["b_was"] == {"in": "folder:1.4/1", "index": 2}


def test_swap_refusals():
    d = base()
    bad(ops.swap, d, "w1", "d1")  # widget into the Dock
    bad(ops.swap, d, "f1", "w1")  # widget into a folder
    bad(ops.swap, d, "a1", "a1")
    assert "inside folder" in bad(ops.swap, d, "folder:1.4", "f1").message
    d2 = mk([], [[F("A", ["x"]), F("B", ["y"])]])
    bad(ops.swap, d2, "folder:1.1", "y")  # folder into a folder
    new, _ = ops.swap(d2, "folder:1.1", "folder:1.2")
    assert [f["folder"] for f in new["pages"][0]] == ["B", "A"]


# --------------------------------------------------------------------------- create-folder


def test_create_folder_where_first_item_was():
    new, info = ops.create_folder(base(), "Mine", ["a2", "d1", "b1"])
    assert new["pages"][0] == [W(), "a1", F("Mine", ["a2", "d1", "b1"]), F("Tools", ["f1", "f2"])]
    assert new["dock"] == ["d2"] and new["pages"][1] == ["b2"]
    assert info["at"] == {"in": "page:1", "index": 3}
    assert info["items"] == ["a2", "d1", "b1"] and info["pages"] == 1


def test_create_folder_first_item_in_a_folder_goes_after_it():
    new, info = ops.create_folder(base(), "New", ["f1", "f2"])
    # Tools is emptied and removed; the new folder takes its place.
    assert new["pages"][0] == [W(), "a1", "a2", F("New", ["f1", "f2"])]
    assert info["removed"]["folders"] == [{"folder": "Tools", "at": "folder:1.4"}]


def test_create_folder_at_and_index():
    new, info = ops.create_folder(base(), "X", ["a1", "a2"], at="page:2", index=1)
    assert new["pages"][1][0] == F("X", ["a1", "a2"])
    new, _ = ops.create_folder(base(), "X", ["a1"], at="page:3")
    assert new["pages"][2] == [F("X", ["a1"])]
    new, _ = ops.create_folder(base(), "X", ["d1", "d2"], at="dock")
    assert new["dock"] == [F("X", ["d1", "d2"])]
    bad(ops.create_folder, base(), "X", ["a1"], at="folder:1.4")
    bad(ops.create_folder, base(), "X", ["a1"], index=1)
    bad(ops.create_folder, base(), "X", ["a1"], at="page:2", index=9)


def test_create_folder_overflow_pages_and_limit():
    many = apps("m", 20)
    d = mk([], [many])
    new, info = ops.create_folder(d, "Lots", many)
    assert [len(p) for p in new["pages"][0][0]["pages"]] == [9, 9, 2]
    assert info["pages"] == 3
    d = mk([], [apps("m", 28)])
    assert "limit" in bad(ops.create_folder, d, "Lots", apps("m", 28)).message


def test_create_folder_refusals():
    d = base()
    bad(ops.create_folder, d, "X", ["w1", "a1"])
    bad(ops.create_folder, d, "X", ["folder:1.4"])
    bad(ops.create_folder, d, "X", ["a1", "a1"])
    bad(ops.create_folder, d, "  ", ["a1"])
    bad(ops.create_folder, d, "X", [])
    bad(ops.create_folder, d, "X", ["nope"])
    full = mk(["d1", "d2", "d3", "d4"], [["a", "b"]])
    assert "Dock" in bad(ops.create_folder, full, "X", ["a"], at="dock").message


def test_duplicate_folder_names_are_kept_apart():
    new, _ = ops.create_folder(base(), "Tools", ["b1", "b2"])
    assert new["pages"][1] == [F("Tools", ["b1", "b2"])]
    new2, info = ops.rename_folder(new, "folder:2.1", "Renamed")
    assert new2["pages"][0][3]["folder"] == "Tools"
    assert new2["pages"][1][0]["folder"] == "Renamed"
    assert info["old"] == "Tools" and info["at"] == {"in": "page:2", "index": 1}


# --------------------------------------------------------------------------- rename / dissolve


def test_rename_folder_refusals():
    bad(ops.rename_folder, base(), "folder:1.1", "X")  # a widget
    bad(ops.rename_folder, base(), "folder:1.9", "X")
    bad(ops.rename_folder, base(), "folder:1.4/1", "X")
    bad(ops.rename_folder, base(), "page:1", "X")
    bad(ops.rename_folder, base(), "folder:1.4", "")


def test_dissolve_folder_in_place_in_order():
    d = mk([], [["a", F("T", ["x", "y"], ["z"]), "b"]])
    new, info = ops.dissolve_folder(d, "folder:1.2")
    assert new["pages"] == [["a", "x", "y", "z", "b"]]
    assert info["items"] == ["x", "y", "z"] and info["folder"] == "T"


def test_dissolve_folder_in_dock_respects_limit():
    d = mk(["d1", F("T", ["x", "y"])], [["a"]])
    new, _ = ops.dissolve_folder(d, "folder:dock.2")
    assert new["dock"] == ["d1", "x", "y"]
    d = mk(["d1", "d2", "d3", F("T", ["x", "y"])], [["a"]])
    assert "Dock" in bad(ops.dissolve_folder, d, "folder:dock.4").message


# --------------------------------------------------------------------------- set-dock


def test_set_dock_moves_leftovers_to_page_one():
    new, info = ops.set_dock(base(), ["b1", "d2", "f1"])
    assert new["dock"] == ["b1", "d2", "f1"]
    assert new["pages"][0][:2] == ["d1", W()]
    assert new["pages"][0][-1] == F("Tools", ["f2"])
    assert info["to_page_1"] == ["d1"]


def test_set_dock_refusals_and_new_page():
    bad(ops.set_dock, base(), ["a1", "a2", "b1", "b2", "d1"])
    bad(ops.set_dock, base(), ["w1"])
    bad(ops.set_dock, base(), [])
    d = mk(["d1", "d2"], [["a"]])
    new, info = ops.set_dock(d, ["a"])
    assert new["pages"] == [["d1", "d2"]]
    assert info["removed"]["pages"] == []
    d = mk(["d1", "d2"], [])
    new, _ = ops.set_dock(d, ["d2"])
    assert new["pages"] == [["d1"]]


def test_set_dock_takes_folder_and_empties_source_folder():
    d = mk(["d1"], [[F("Solo", ["z"]), "a"]])
    new, info = ops.set_dock(d, ["z", "d1"])
    assert new["dock"] == ["z", "d1"] and new["pages"] == [["a"]]
    assert info["removed"]["folders"][0]["folder"] == "Solo"
    new, _ = ops.set_dock(d, ["folder:1.1"])
    assert new["dock"] == [F("Solo", ["z"])] and new["pages"] == [["d1", "a"]]


# --------------------------------------------------------------------------- sort


def test_sort_page_by_name_keeps_fixed_items_first():
    d = mk([], [["c", W(), "a", F("T", ["x"]), "b"]])
    names = {"a": "zeta", "b": "Alpha", "c": "mike"}
    new, info = ops.sort(d, "page:1", names=names)
    assert new["pages"][0] == [W(), F("T", ["x"]), "b", "c", "a"]
    new, _ = ops.sort(d, "page:1", by="id", desc=True)
    assert new["pages"][0][2:] == ["c", "b", "a"]
    assert info["order"][:2] == [{"opaque": "w1"}, {"folder": "T"}]


def test_sort_name_falls_back_to_id():
    d = mk(["b", "a", "c"], [["x"]])
    new, _ = ops.sort(d, "dock", names={"c": "0 first"})
    assert new["dock"] == ["c", "a", "b"]


def test_sort_folder_refills_pages():
    clip = {"opaque": "c1", "kind": "webclip", "label": "Clip"}
    d = mk([], [[F("T", ["k", "j", clip], apps("z", 6), ["a"])]])
    new, _ = ops.sort(d, "folder:1.1", by="id")
    pages = new["pages"][0][0]["pages"]
    assert [len(p) for p in pages] == [9, 1]
    assert pages[0][0] == clip and pages[0][1] == "a"
    bad(ops.sort, d, "folder:1.1/1")
    bad(ops.sort, d, "page:2")
    bad(ops.sort, d, "page:1", by="size")


# --------------------------------------------------------------------------- apply (argv parsing)


def test_apply_parses_op_arguments():
    new, info = ops.apply(base(), "move", ["a1", "page:2", "--index", "1"])
    assert new["pages"][1][0] == "a1"
    new, _ = ops.apply(base(), "create-folder", ["My Stuff", "b1", "b2", "--at", "page:1"])
    assert new["pages"][0][-1] == F("My Stuff", ["b1", "b2"])
    new, _ = ops.apply(base(), "sort", ["page:2", "--by", "id", "--desc"])
    assert new["pages"][1] == ["b2", "b1"]


def test_apply_argument_errors_are_bad_input_not_exit():
    bad(ops.apply, base(), "move", ["a1"])
    bad(ops.apply, base(), "move", ["a1", "page:2", "--index", "two"])
    bad(ops.apply, base(), "sort", ["page:1", "--by", "size"])
    bad(ops.apply, base(), "swap", ["a1", "a2", "--frobnicate"])
    bad(ops.apply, base(), "move", ["a1", "page:2", "--help"])
    bad(ops.apply, base(), "explode", [])


# --------------------------------------------------------------------------- cmd_edit end to end


@pytest.fixture
def fake(fake_phone, tmp_path, capsys):
    fake_phone(MAIN)
    path = tmp_path / "draft.json"
    assert run_cli(capsys, "layout", "read", "--out", path)[0] == 0
    return path


def edit(path: Path, op: str, *args: str) -> dict:
    return ops.cmd_edit(argparse.Namespace(draft=str(path), op=op, args=list(args)), None)


def test_cmd_edit_move_writes_draft_and_checks(fake):
    before = json.loads(fake.read_text())
    out = edit(fake, "move", "com.example.app052", "page:6", "--index", "2")
    assert out["draft"] == str(fake.resolve()) and out["op"] == "move"
    assert out["check"]["ok"], out["check"]["violations"]
    after = json.loads(fake.read_text())
    assert after["pages"][5][1] == "com.example.app052"
    assert after["snapshot"] == before["snapshot"] and after["device"] == before["device"]
    text = fake.read_text()
    assert text == json.dumps(after, indent=1, ensure_ascii=False) + "\n"


def test_cmd_edit_check_reports_capacity_violation(fake):
    # Page 1 holds a 4x4 widget plus 8 apps (24 cells); one more overflows it.
    out = edit(fake, "move", "com.example.app150", "page:1")
    assert not out["check"]["ok"]
    assert any("Page 1 needs" in v for v in out["check"]["violations"])


def test_cmd_edit_duplicate_folder_names_by_location(fake):
    lay = json.loads(fake.read_text())
    assert lay["pages"][2][2]["folder"] == lay["pages"][4][0]["folder"]  # two "Folder 3"s
    out = edit(fake, "rename-folder", "folder:5.1", "Renamed")
    after = json.loads(fake.read_text())
    assert after["pages"][4][0]["folder"] == "Renamed"
    assert after["pages"][2][2]["folder"] == lay["pages"][2][2]["folder"]
    assert out["check"]["ok"]


def test_cmd_edit_sort_uses_snapshot_display_names(fake):
    out = edit(fake, "sort", "page:6", "--desc")
    snap = store.load_snapshot(json.loads(fake.read_text())["snapshot"])
    names = layout_cmds.display_names(snap["sidecar"])
    page = json.loads(fake.read_text())["pages"][5]
    keys = [(names.get(a, a).casefold(), a) for a in page]
    assert keys == sorted(keys, reverse=True)
    assert out["check"]["ok"]


def test_cmd_edit_dissolve_and_widget_refusal(fake):
    edit(fake, "move", "folder:5.1", "page:6")
    out = edit(fake, "dissolve-folder", "folder:6.11")
    assert out["check"]["ok"], out["check"]["violations"]
    assert len(out["changed"]["items"]) == 6
    before = fake.read_text()
    with pytest.raises(IphoneError) as e:
        edit(fake, "move", "w1", "dock")
    assert e.value.code == errors.BAD_INPUT
    assert fake.read_text() == before  # a refused op leaves the draft alone


def test_cmd_edit_errors(fake, tmp_path):
    with pytest.raises(IphoneError) as e:
        edit(tmp_path / "nope.json", "move", "a", "dock")
    assert e.value.code == errors.NOT_FOUND
    with pytest.raises(IphoneError) as e:
        edit(fake, "teleport", "a")
    assert e.value.code == errors.BAD_INPUT
    lay = json.loads(fake.read_text())
    lay["snapshot"] = "20990101T000000Z-deadbeef"
    other = tmp_path / "stale.json"
    other.write_text(json.dumps(lay))
    with pytest.raises(IphoneError) as e:
        edit(other, "move", "com.example.app150", "page:1")
    assert e.value.code == errors.NOT_FOUND


# --------------------------------------------------------------------------- App Library


def test_to_library_takes_apps_off_the_home_screen():
    d, info = ops.to_library(base(), ["a1", "f1", "b1"])
    assert d["app_library"] == ["a1", "f1", "b1"]
    assert d["pages"][0] == [W(), "a2", F("Tools", ["f2"])] and d["pages"][1] == ["b2"]
    assert [s["item"] for s in info["sent"]] == ["a1", "f1", "b1"]


def test_to_library_takes_apps_only():
    bad(ops.to_library, base(), ["w1"])
    bad(ops.to_library, base(), ["folder:1.4"])
    bad(ops.to_library, base(), ["com.example.nope"])
    bad(ops.to_library, base(), ["a1", "a1"])


def test_from_library_brings_an_app_back():
    d, _ = ops.to_library(base(), ["a1", "b1"])
    d, info = ops.from_library(d, "a1", "page:2", 1)
    assert d["pages"][1] == ["a1", "b2"] and d["app_library"] == ["b1"]
    assert info["op"] == "from-library" and d["dock"] == ["d1", "d2"]
    d, _ = ops.from_library(d, "b1", "dock")
    assert "app_library" not in d and d["dock"] == ["d1", "d2", "b1"]


def test_from_library_refuses_unknown_apps_and_a_full_dock():
    bad(ops.from_library, base(), "a1", "page:1")
    d = mk(["d1", "d2", "d3", "d4"], [["a1", "a2"]])
    d, _ = ops.to_library(d, ["a1"])
    bad(ops.from_library, d, "a1", "dock")


def test_edit_ops_route_to_library(capsys):
    d, _ = ops.apply(base(), "to-library", ["a1", "a2"])
    d, _ = ops.apply(d, "from-library", ["a2", "page:2", "--index", "1"])
    assert d["app_library"] == ["a1"] and d["pages"][1][0] == "a2"
