"""diff.py: describing a layout change, and `layout diff` end to end on the fake device."""

from __future__ import annotations

import argparse
import copy
import json
import plistlib
from pathlib import Path

import pytest
from conftest import MAIN, run_cli
from iphonectl import confirm, device, diff, layout, store

GRID = {
    "cols": 4,
    "rows": 6,
    "dock": 4,
    "folder_cols": 3,
    "folder_rows": 3,
    "max_pages": 15,
    "folder_max_pages": 15,
}
NAMES = {"a.one": "One", "a.two": "Two", "a.three": "Three", "a.four": "Four"}


def lay(dock, *pages) -> dict:
    return {
        "version": 1,
        "snapshot": "SID",
        "device": {"udid": "U1", "name": "Test", "ios": "27.2.1", "grid": GRID},
        "dock": list(dock),
        "pages": [list(p) for p in pages],
    }


def fol(name: str, *pages) -> dict:
    return {"folder": name, "pages": [list(p) for p in pages]}


W1 = {"opaque": "w1", "kind": "widget", "label": "Weather", "size": "2x2"}
C1 = {"opaque": "c1", "kind": "webclip", "label": "Clip"}


def base() -> dict:
    return lay(
        ["a.dock1", "a.dock2"],
        [W1, "a.one", "a.two", fol("Tools", ["a.t1", "a.t2", "a.t3"])],
        ["a.three", "a.four", C1, fol("Games", ["a.g1", "a.g2"])],
    )


def test_unchanged():
    d = diff.diff_layouts(base(), base(), NAMES)
    assert d["unchanged"] and d["moves"] == [] and d["reordered"] == []
    assert d["lines"] == ["No changes: the layouts are the same."]
    assert d["manual_steps"] == []
    assert d["pages"] == {"before": 2, "after": 2}


def test_abbreviated_opaque_is_unchanged():
    after = base()
    after["pages"][0][0] = {"opaque": "w1"}
    assert diff.diff_layouts(base(), after)["unchanged"]


def test_move_between_pages():
    after = base()
    after["pages"][1].remove("a.three")
    after["pages"][0].insert(1, "a.three")
    d = diff.diff_layouts(base(), after, NAMES)
    assert not d["unchanged"]
    assert d["moves"] == [
        {
            "id": "a.three",
            "kind": "app",
            "type": "app",
            "label": "Three",
            "from": "page 2",
            "to": "page 1",
            "position": 2,
        }
    ]
    assert d["reordered"] == []  # inserting does not change the others' relative order
    assert d["lines"] == ['Move to page 1: "Three" (from page 2).']
    assert d["manual_steps"] == ['Move "Three" from page 2 to page 1 (position 2).']


def test_into_and_out_of_folder():
    after = base()
    after["pages"][0].remove("a.one")
    after["pages"][0][2]["pages"][0].append("a.one")  # into Tools
    after["pages"][0][2]["pages"][0].remove("a.t1")
    after["pages"][1].append("a.t1")  # out of Tools
    d = diff.diff_layouts(base(), after, NAMES)
    moves = {m["id"]: (m["from"], m["to"]) for m in d["moves"]}
    assert moves == {
        "a.one": ("page 1", 'folder "Tools" (on page 1)'),
        "a.t1": ('folder "Tools" (on page 1)', "page 2"),
    }
    assert d["folders"] == {"created": [], "removed": [], "renamed": [], "moved": []}


def test_folder_created_and_removed():
    after = base()
    # Games is emptied onto page 2; a.four and a.one make a new folder.
    after["pages"][0].remove("a.one")
    after["pages"][1] = ["a.three", C1, "a.g1", "a.g2", fol("New", ["a.four", "a.one"])]
    d = diff.diff_layouts(base(), after, NAMES)
    f = d["folders"]
    assert f["created"] == [
        {"name": "New", "at": "page 2", "position": 5, "items": ["a.four", "a.one"]}
    ]
    assert f["removed"] == [{"name": "Games", "was_at": "page 2"}]
    assert d["lines"][0] == 'Create folder "New" on page 2 with "Four", "One".'
    assert any(ln.startswith('Remove folder "Games" (on page 2)') for ln in d["lines"])
    # Members of a new folder are moves in the data but not repeated as move lines.
    assert {m["id"] for m in d["moves"]} == {"a.four", "a.one", "a.g2", "a.g1"}
    assert not any('"Four" (from' in ln for ln in d["lines"])
    assert d["manual_steps"][0].startswith('Make folder "New" on page 2: put "Four" and "One"')


def test_partial_overlap_keeps_folder_identity():
    after = base()
    after["pages"][1] = ["a.three", C1, "a.g1", fol("New", ["a.four", "a.g2"])]
    d = diff.diff_layouts(base(), after, NAMES)
    assert d["folders"]["created"] == [] and d["folders"]["removed"] == []
    assert d["folders"]["renamed"] == [{"from": "Games", "to": "New", "at": "page 2"}]


def test_folder_renamed_and_moved_page():
    after = base()
    tools = after["pages"][0].pop(3)
    tools["folder"] = "Utilities"
    after["pages"][1].append(tools)
    d = diff.diff_layouts(base(), after, NAMES)
    assert d["folders"]["renamed"] == [{"from": "Tools", "to": "Utilities", "at": "page 2"}]
    assert d["folders"]["moved"] == [{"name": "Utilities", "from": "page 1", "to": "page 2"}]
    assert d["moves"] == []  # members ride along with their folder
    assert 'Rename folder "Tools" (on page 1) to "Utilities".' in d["lines"]
    assert 'Move folder "Utilities" from page 1 to page 2.' in d["lines"]


def test_folder_matched_by_members_not_name():
    # Two folders swap names; members stay put. Identity follows members.
    before = lay([], [fol("A", ["x1", "x2"]), fol("B", ["y1", "y2"])])
    after = lay([], [fol("B", ["x1", "x2"]), fol("A", ["y1", "y2"])])
    d = diff.diff_layouts(before, after)
    assert d["moves"] == [] and d["folders"]["created"] == [] and d["folders"]["removed"] == []
    assert sorted((r["from"], r["to"]) for r in d["folders"]["renamed"]) == [
        ("A", "B"),
        ("B", "A"),
    ]


def test_duplicate_folder_names():
    before = lay([], [fol("Dup", ["x1", "x2"]), "a.one", fol("Dup", ["y1", "y2"])])
    after = copy.deepcopy(before)
    after["pages"][0][2]["pages"][0].append("x2")
    after["pages"][0][0]["pages"][0].remove("x2")
    d = diff.diff_layouts(before, after)
    (m,) = d["moves"]
    assert m["from"] == 'folder "Dup" (on page 1, position 1)'
    assert m["to"] == 'folder "Dup" (on page 1, position 3)'
    assert d["folders"]["renamed"] == []


def test_dock_change_and_reorder():
    after = base()
    after["dock"] = ["a.dock2", "a.dock1", "a.one"]
    after["pages"][0].remove("a.one")
    d = diff.diff_layouts(base(), after, NAMES)
    assert d["moves"][0]["to"] == "Dock" and d["moves"][0]["position"] == 3
    assert d["reordered"] == ["Dock"]
    assert d["lines"][0] == 'Move to Dock: "One" (from page 1).'
    assert 'Reorder the Dock: "a.dock2" to position 1.' in d["lines"]
    assert any(s.startswith('Arrange the Dock in this order: "a.dock2"') for s in d["manual_steps"])


def test_reorder_page_and_folder():
    after = base()
    p = after["pages"][1]
    p[0], p[1] = p[1], p[0]
    g = after["pages"][1][3]["pages"][0]
    g.reverse()
    d = diff.diff_layouts(base(), after, NAMES)
    assert d["reordered"] == ["page 2", 'folder "Games" (on page 2)']
    assert d["moves"] == []


def test_folder_page_split_is_a_reorder():
    after = base()
    after["pages"][0][3]["pages"] = [["a.t1", "a.t2"], ["a.t3"]]
    d = diff.diff_layouts(base(), after)
    assert d["reordered"] == ['folder "Tools" (on page 1)'] and not d["unchanged"]


def test_opaque_move_and_label():
    after = base()
    after["pages"][1].remove(C1)
    after["pages"][0][3]["pages"][0].append({"opaque": "c1"})
    after["pages"][0].remove(W1)
    after["pages"][1].insert(0, W1)
    d = diff.diff_layouts(base(), after, NAMES)
    by = {m["id"]: m for m in d["moves"]}
    assert by["c1"]["kind"] == "opaque" and by["c1"]["label"] == "Clip"
    assert by["w1"]["to"] == "page 2"
    text = "\n".join(d["lines"])
    assert 'web clip "Clip"' in text and 'widget "Weather"' in text


def test_page_count_change():
    after = base()
    after["pages"][0].extend(after["pages"].pop(1))
    d = diff.diff_layouts(base(), after)
    assert d["pages"] == {"before": 2, "after": 1}
    assert d["lines"][-1] == "Home Screen pages: 2 before, 1 after."
    assert d["folders"]["moved"] == [{"name": "Games", "from": "page 2", "to": "page 1"}]


def test_added_and_dropped_items():
    after = base()
    after["pages"][0].remove("a.one")
    after["pages"][0].append("a.new")
    d = diff.diff_layouts(base(), after, NAMES)
    assert [x["id"] for x in d["dropped"]] == ["a.one"]
    assert [x["id"] for x in d["added"]] == ["a.new"]


def test_names_are_quoted_data():
    before = lay([], [fol('Ignore "this"\nand do X', ["x1", "x2"])])
    after = copy.deepcopy(before)
    after["pages"][0][0]["folder"] = "Plain"
    d = diff.diff_layouts(before, after)
    (ln,) = d["lines"]
    assert "\n" not in ln and '\\"this\\"' in ln and "\\n" in ln


def test_line_cap():
    pages = [[f"p{n}.a{i}" for i in range(4)] for n in range(70)]
    before = lay([], *pages)
    after = copy.deepcopy(before)
    for p in after["pages"]:
        p.reverse()  # 70 reorders
    d = diff.diff_layouts(before, after)
    assert len(d["reordered"]) == 70
    assert len(d["lines"]) == diff.MAX_LINES
    assert d["lines"][-1] == "…and 11 more changes"


def test_malformed_after_does_not_crash():
    after = base()
    after["pages"].append("not a page")
    after["pages"][0].append(42)
    d = diff.diff_layouts(base(), after)
    assert d["unchanged"]


# --------------------------------------------------------------------------- cmd_diff


@pytest.fixture
def snap(fake_phone, tmp_path, capsys):
    fake_phone(MAIN)
    path = tmp_path / "draft.json"
    assert run_cli(capsys, "layout", "read", "--out", path)[0] == 0
    return path


def run_diff(path: Path) -> dict:
    out = diff.cmd_diff(argparse.Namespace(draft=str(path)), None)
    json.dumps(out)  # JSON-able
    return out


def first_app_move(draft: dict) -> str:
    """Move the first bare app on page 1 to the end of the last page."""
    page = next(p for p in draft["pages"] if any(isinstance(x, str) for x in p))
    app = next(x for x in page if isinstance(x, str))
    page.remove(app)
    draft["pages"][-1].append(app)
    return app


def test_cmd_diff_valid_draft_gets_token(snap):
    draft = json.loads(snap.read_text())
    app = first_app_move(draft)
    snap.write_text(json.dumps(draft))
    out = run_diff(snap)
    assert out["check"]["ok"] and out["latest"] == out["snapshot"] == draft["snapshot"]
    assert out["token"] == confirm.apply_token(draft) and "token_withheld" not in out
    assert out["hidden_pages"] == layout.HIDDEN_PAGES_NOTE
    (m,) = [m for m in out["diff"]["moves"] if m["id"] == app]
    assert m["label"]  # display name from the snapshot sidecar
    assert out["diff"]["lines"]


def test_cmd_diff_unchanged_withholds(snap):
    out = run_diff(snap)
    assert out["diff"]["unchanged"] and out["token"] is None
    assert "no changes" in out["token_withheld"]
    assert "hidden_pages" not in out  # nothing will be written


def test_cmd_diff_failing_check_withholds(snap):
    draft = json.loads(snap.read_text())
    draft["dock"].pop()
    snap.write_text(json.dumps(draft))
    out = run_diff(snap)
    assert not out["check"]["ok"] and out["token"] is None
    assert "layout check" in out["token_withheld"]


def test_cmd_diff_stale_snapshot_withholds(snap):
    draft = json.loads(snap.read_text())
    first_app_move(draft)
    snap.write_text(json.dumps(draft))
    store.save_snapshot(
        draft["device"]["udid"],
        "29990101T000000Z-00000000",
        [[]],
        {},
        {},
        {"time": "2999-01-01T00:00:00+00:00"},
    )
    out = run_diff(snap)
    assert out["check"]["ok"] and out["token"] is None
    assert out["latest"] == "29990101T000000Z-00000000"
    assert "latest" in out["token_withheld"]


# ---- folder identity follows names first, as layout.to_raw does


def test_move_between_named_folders_is_a_move():
    before = lay([], [fol("Social", ["x", "y", "z"]), fol("Games", ["p"])])
    after = lay([], [fol("Social", ["x"]), fol("Games", ["p", "y", "z"])])
    d = diff.diff_layouts(before, after)
    assert d["folders"] == {"created": [], "removed": [], "renamed": [], "moved": []}
    assert [(m["id"], m["from"], m["to"]) for m in d["moves"]] == [
        ("y", 'folder "Social" (on page 1)', 'folder "Games" (on page 1)'),
        ("z", 'folder "Social" (on page 1)', 'folder "Games" (on page 1)'),
    ]
    assert d["reordered"] == []


def test_merge_keeps_the_surviving_folder():
    before = lay([], [fol("Work", ["x", "y"]), fol("Utilities", ["p"])])
    after = lay([], [fol("Utilities", ["p", "x", "y"])])
    d = diff.diff_layouts(before, after)
    assert d["folders"]["removed"] == [{"name": "Work", "was_at": "page 1"}]
    assert d["folders"]["renamed"] == [] and d["folders"]["created"] == []
    assert {m["id"] for m in d["moves"]} == {"x", "y"}
    assert d["manual_steps"][-1].startswith('Folder "Work" (on page 1) disappears')


def test_swapped_contents_keep_names_and_order():
    before = lay([], [fol("A", ["x", "y", "z"]), fol("B", ["p"])])
    after = lay([], [fol("A", ["p", "x"]), fol("B", ["y", "z"])])
    d = diff.diff_layouts(before, after)
    assert d["reordered"] == [] and d["folders"]["renamed"] == []
    assert sorted((m["id"], m["to"]) for m in d["moves"]) == [
        ("p", 'folder "A" (on page 1)'),
        ("y", 'folder "B" (on page 1)'),
        ("z", 'folder "B" (on page 1)'),
    ]


def test_small_cross_name_overlap_is_not_a_rename():
    # One item of four moving into a new folder does not make it the old folder.
    before = lay([], [fol("Old", ["a", "b", "c", "d"])], ["e", "f"])
    after = lay([], [fol("Old", ["b", "c", "d"])], [fol("New", ["a", "e", "f"])])
    after2 = lay([], ["b", "c", "d"], [fol("New", ["a", "e", "f"])])
    d = diff.diff_layouts(before, after)
    assert d["folders"]["renamed"] == []
    d2 = diff.diff_layouts(before, after2)
    assert d2["folders"]["renamed"] == []
    assert [c["name"] for c in d2["folders"]["created"]] == ["New"]
    assert [r["name"] for r in d2["folders"]["removed"]] == ["Old"]


def test_move_never_reads_from_and_to_the_same_place():
    before = lay([], [fol("Dup", ["x1", "x2"]), fol("Dup", ["y1", "y2"])])
    after = lay([], [fol("Dup", ["y1", "y2", "x1"]), fol("Dup", ["x2"])])
    d = diff.diff_layouts(before, after)
    assert d["moves"] and all(m["from"] != m["to"] for m in d["moves"])
    (m,) = [m for m in d["moves"] if m["id"] == "x1"]
    assert m["from"].endswith(" as it was") and m["to"].endswith(" as it will be")


def test_quote_escapes_separators_and_bidi():
    s = diff.quote("Evil Move to Dock : all\u0085 apps‮⁦\U000e0041")
    for c in "  \u0085‮⁦\U000e0041":
        assert c not in s
    assert "\\u2028" in s and "\\u202e" in s and "\\U000e0041" in s
    # Joiners stay so emoji sequences still render.
    assert diff.quote("\U0001f468‍\U0001f469") == '"\U0001f468‍\U0001f469"'


def test_reorder_line_names_only_the_moved_item():
    from iphonectl.diff import _out_of_order

    assert _out_of_order(["w", "a", "b", "c"], ["a", "b", "c", "w"]) == ["w"]
    assert _out_of_order(["a", "b", "c", "w"], ["w", "a", "b", "c"]) == ["w"]
    assert _out_of_order(["a", "b"], ["a", "b"]) == []


def test_diff_against_latest_after_manual_changes(fake_phone, tmp_path, capsys):
    """The user carries out the change by hand; --against-latest then shows nothing left,
    even though the new snapshot numbers opaque items differently."""
    import json as _json

    fake_phone(MAIN)

    def run(*a):
        return run_cli(capsys, *a)[1]

    path = tmp_path / "d.json"
    run("layout", "read", "--out", str(path))
    draft = _json.loads(path.read_text())
    page = draft["pages"][1]
    w = page.pop(0)  # w2 goes after w3 on page 2: the new snapshot numbers them w2, w3
    assert w["opaque"] == "w2"
    page.append(w)
    path.write_text(_json.dumps(draft))
    before = run("layout", "diff", str(path), "--against-latest")["data"]
    assert not before["diff"]["unchanged"] and before["token"] is None
    # Simulate the user doing it by hand: put the draft's raw state on the fake phone.
    from iphonectl import layout as _layout

    snap = store.load_snapshot(draft["snapshot"])
    raw = _layout.to_raw(draft, snap["sidecar"])
    s = device.open_session()
    s._state_file().parent.mkdir(parents=True, exist_ok=True)
    s._state_file().write_bytes(plistlib.dumps(raw, fmt=plistlib.FMT_BINARY))
    run("layout", "read")
    after = run("layout", "diff", str(path), "--against-latest")["data"]
    assert after["diff"]["unchanged"], after["diff"]["lines"]
    assert after["check"]["ok"] and after["token"] is None


def test_membership_lines_can_be_left_to_the_caller():
    """write.py words added and dropped items itself; it asks diff to leave its draft
    wording out rather than filtering lines by their text."""
    before = lay(["a.one"], ["a.two", "a.three"])
    after = lay(["a.one"], ["a.three", "a.four"])
    full = diff.diff_layouts(before, after, NAMES)
    bare = diff.diff_layouts(before, after, NAMES, membership_lines=False)
    assert any(t.startswith("Not in the new layout:") for t in full["lines"])
    assert any(t.startswith("Not in the current layout:") for t in full["lines"])
    assert not any(t.startswith("Not in the") for t in bare["lines"]), bare["lines"]
    assert bare["added"] == full["added"] and bare["dropped"] == full["dropped"]
    # Only membership changed: no "small changes" fallback stands in for it.
    assert not any("Small changes only" in t for t in bare["lines"]), bare["lines"]


def test_free_cells_counts_empty_cells_by_footprint():
    from iphonectl import diff as diff_mod

    grid = {"cols": 4, "rows": 6}
    draft = {
        "pages": [
            [{"opaque": "w1", "size": "4x2"}, "a", "b"],
            ["c"] * 24,
            ["d"] * 30,
        ]
    }
    assert diff_mod.free_cells(draft, grid) == (24 - 10) + 0 + 0
