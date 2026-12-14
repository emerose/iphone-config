"""layout read / snapshots / check end to end through cli.main on the fake device."""

from __future__ import annotations

import copy
import json
import plistlib
from pathlib import Path

import pytest
from conftest import MAIN, run_cli
from iphonectl import errors, layout, store


@pytest.fixture
def fake(fake_phone, tmp_path):
    fake_phone(MAIN)
    return tmp_path


def test_read_end_to_end(fake, capsys):
    code, obj = run_cli(capsys, "layout", "read", "--out", str(fake / "out" / "draft.json"))
    assert code == 0 and obj["ok"]
    d = obj["data"]
    assert "layout" not in d  # with --out the layout goes to the file only
    written = json.loads(Path(d["out"]).read_text())
    assert d["snapshot"] == written["snapshot"] and not d["reused"]
    assert d["summary"]["pages"] == 6 and d["summary"]["offloaded"] == 43
    assert Path(d["layout_path"]).is_file()
    assert Path(d["layout_path"]).is_relative_to(fake / "home")
    assert written == json.loads(Path(d["layout_path"]).read_text())

    # The stored snapshot rebuilds the fixture's raw state exactly.
    snap = store.load_snapshot(d["snapshot"])
    with (MAIN / "icon_state.plist").open("rb") as f:
        assert layout.to_raw(snap["layout"], snap["sidecar"]) == plistlib.load(f) == snap["raw"]


def test_read_twice_reuses_unchanged_snapshot(fake, capsys):
    _, first = run_cli(capsys, "layout", "read")
    _, second = run_cli(capsys, "layout", "read")
    assert second["data"]["reused"]
    assert second["data"]["snapshot"] == first["data"]["snapshot"]
    _, listed = run_cli(capsys, "layout", "snapshots")
    rows = listed["data"]["snapshots"]
    assert [r["id"] for r in rows] == [first["data"]["snapshot"]]
    assert rows[0]["time"] and rows[0]["summary"]["folders"] == 8


def test_snapshots_empty(fake, capsys):
    code, obj = run_cli(capsys, "layout", "snapshots")
    assert code == 0 and obj["data"]["snapshots"] == []


def write(path: Path, obj) -> str:
    path.write_text(json.dumps(obj))
    return str(path)


def test_check_pass_and_fail(fake, capsys):
    _, obj = run_cli(capsys, "layout", "read")
    lay = obj["data"]["layout"]
    code, ok = run_cli(capsys, "layout", "check", write(fake / "same.json", lay))
    assert code == 0 and ok["data"]["ok"] and ok["data"]["warnings"] == []

    bad = copy.deepcopy(lay)
    dropped = bad["dock"].pop()
    code, res = run_cli(capsys, "layout", "check", write(fake / "bad.json", bad))
    assert code == 0 and res["ok"]  # the envelope is ok; the check result fails
    assert not res["data"]["ok"] and res["data"]["missing"] == [dropped]


def test_check_stale_draft_warns(fake, capsys):
    _, obj = run_cli(capsys, "layout", "read")
    lay = obj["data"]["layout"]
    # A newer snapshot appears (as if the phone changed).
    store.save_snapshot(
        lay["device"]["udid"],
        "29990101T000000Z-00000000",
        [[]],
        {},
        {},
        {"time": "2999-01-01T00:00:00+00:00"},
    )
    _, res = run_cli(capsys, "layout", "check", write(fake / "d.json", lay))
    assert res["data"]["ok"] and res["data"]["latest"] == "29990101T000000Z-00000000"
    assert res["data"]["warnings"]


def test_check_unknown_snapshot(fake, capsys):
    path = write(
        fake / "d.json", {"snapshot": "20000101T000000Z-00000000", "dock": [], "pages": []}
    )
    code, obj = run_cli(capsys, "layout", "check", path)
    assert code == 1 and obj["error"]["code"] == errors.NOT_FOUND


def test_check_bad_json(fake, capsys):
    p = fake / "broken.json"
    p.write_text("{not json")
    code, obj = run_cli(capsys, "layout", "check", str(p))
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    code, obj = run_cli(capsys, "layout", "check", write(fake / "nosnap.json", {"dock": []}))
    assert obj["error"]["code"] == errors.BAD_INPUT
    code, obj = run_cli(capsys, "layout", "check", str(fake / "absent.json"))
    assert obj["error"]["code"] == errors.NOT_FOUND
