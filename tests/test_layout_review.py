"""Adversarial cases for layout.py, store.py and layout_cmds.py found in review."""

from __future__ import annotations

import copy
import json
import plistlib
from pathlib import Path

import pytest
from conftest import MAIN, run_cli
from iphonectl import errors, layout, store
from iphonectl.errors import IphoneError

DEVICE = {"udid": "U1", "name": "Test iPhone", "ios": "27.2.1"}


@pytest.fixture(scope="module")
def metrics():
    with (MAIN / "metrics.plist").open("rb") as f:
        return plistlib.load(f)


WIDGET = {
    "iconType": "custom",
    "elementType": "widget",
    "gridSize": "medium",
    "widgetIdentifier": "w",
    "bundleIdentifier": "com.apple.weather.widget",
    "containerBundleIdentifier": "com.apple.weather",
    "displayIdentifier": "00000000-0000-0000-0000-00000000000A",
    "iconLists": [],
}


def app(bid: str) -> dict:
    return {"bundleIdentifier": bid, "displayIdentifier": bid, "displayName": bid}


# --------------------------------------------------------------------------- layout


def test_check_rejects_opaque_written_as_app_string(metrics):
    raw = [[app("com.a")], [WIDGET, app("com.b")]]
    lay, _ = layout.from_raw(raw, metrics, DEVICE, "S")
    draft = copy.deepcopy(lay)
    draft["dock"].append("w1")  # the widget as a bare string: dodges the Dock rule
    draft["pages"][0].remove(draft["pages"][0][0])
    res = layout.conservation_check(lay, draft)
    assert not res["ok"]


def test_check_rejects_app_written_as_opaque(metrics):
    raw = [[app("com.a")], [app("com.b")]]
    lay, sidecar = layout.from_raw(raw, metrics, DEVICE, "S")
    draft = copy.deepcopy(lay)
    draft["dock"] = [{"opaque": "com.a", "kind": "widget"}]
    res = layout.conservation_check(lay, draft)
    assert not res["ok"]
    with pytest.raises(IphoneError):
        layout.to_raw(draft, sidecar)


def test_check_rejects_non_string_folder_name(metrics):
    raw = [[], [{"displayName": "F", "listType": "folder", "iconLists": [[app("com.a")]]}]]
    lay, _ = layout.from_raw(raw, metrics, DEVICE, "S")
    draft = copy.deepcopy(lay)
    draft["pages"][0][0]["folder"] = 7
    assert not layout.conservation_check(lay, draft)["ok"]


def test_folder_without_display_name_round_trips(metrics):
    raw = [[], [{"listType": "folder", "iconLists": [[app("com.a")]]}]]
    lay, sidecar = layout.from_raw(raw, metrics, DEVICE, "S")
    assert layout.to_raw(lay, sidecar) == raw


def test_folder_with_malformed_pages_is_kept_opaque(metrics):
    raw = [[], [{"displayName": "F", "listType": "folder", "iconLists": [[app("com.a")], "xy"]}]]
    lay, sidecar = layout.from_raw(raw, metrics, DEVICE, "S")
    assert lay["pages"][0][0]["kind"] == "unknown"
    assert layout.to_raw(lay, sidecar) == raw


# --------------------------------------------------------------------------- store


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    return tmp_path / "home"


def test_invalid_ids_raise_bad_input_with_a_fix(home):
    for udid, sid in [(123, "x"), ("", "x"), ("U1", "../x"), ("U1", "")]:
        with pytest.raises(IphoneError) as e:
            store.snapshot_path(udid, sid)
        assert e.value.code == errors.BAD_INPUT and e.value.fix


def test_damaged_snapshot_is_a_clear_error(home):
    p = store.save_snapshot("U1", "S1", [[]], {"snapshot": "S1"}, {}, {"time": "t"})
    (p / "raw.plist").write_bytes(b"garbage")
    with pytest.raises(IphoneError) as e:
        store.load_snapshot("S1", "U1")
    assert e.value.code == errors.NOT_FOUND and e.value.fix


# --------------------------------------------------------------------------- commands


@pytest.fixture
def fake(fake_phone, tmp_path):
    fake_phone(MAIN)
    return tmp_path


def test_check_with_non_string_udid_in_draft(fake, capsys):
    _, obj = run_cli(capsys, "layout", "read")
    lay = obj["data"]["layout"]
    lay["device"]["udid"] = 123
    p = fake / "d.json"
    p.write_text(json.dumps(lay))
    code, res = run_cli(capsys, "layout", "check", str(p))
    assert code == 0 and res["data"]["ok"]


def test_read_recovers_from_damaged_latest_snapshot(fake, capsys):
    _, first = run_cli(capsys, "layout", "read")
    snap = Path(first["data"]["layout_path"]).parent
    (snap / "sidecar.plist").write_bytes(b"garbage")
    code, second = run_cli(capsys, "layout", "read")
    assert code == 0 and not second["data"]["reused"]
    loaded = store.load_snapshot(second["data"]["snapshot"])
    assert layout.to_raw(loaded["layout"], loaded["sidecar"]) == loaded["raw"]
