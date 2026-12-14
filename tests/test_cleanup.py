"""App sizes, unused apps and uninstall on the fake phone.

Each write is checked for the same order the Home Screen writes follow: preview with a
token, nothing written without it, one write per confirmed command, a read-back, and a
line in the action log.
"""

from __future__ import annotations

import json
import plistlib
import shlex
import shutil

import pytest
from conftest import FIXTURES, MAIN, UDID, run_cli, token_for, variant, writes
from iphonectl import actions, cleanup, device, errors, usage

USAGE = FIXTURES / "usage"
APP = "com.example.app142"


@pytest.fixture
def phone(fake_phone):
    """The fake phone with usage data; call it with another fixture to switch."""
    fake_phone(USAGE)
    return fake_phone


def test_sizes_cover_user_apps_and_fit_the_disk():
    sizes = plistlib.loads((MAIN / "sizes.plist").read_bytes())
    apps = plistlib.loads((MAIN / "apps.plist").read_bytes())
    user = {k for k, v in apps.items() if v.get("ApplicationType") == "User"}
    assert set(sizes) == user
    disk = plistlib.loads((MAIN / "disk_usage.plist").read_bytes())
    used = disk["TotalDataCapacity"] - disk["TotalDataAvailable"]
    assert sum(s["app"] + s["data"] for s in sizes.values()) < used


def test_apps_list_sizes_sorted_largest_first(phone, capsys):
    code, obj = run_cli(capsys, "apps", "list", "--sizes")
    assert code == 0
    apps_ = obj["data"]["apps"]
    totals = [a["total_mb"] or 0 for a in apps_]
    assert totals == sorted(totals, reverse=True)
    system = [a for a in apps_ if a["type"] == "system"]
    assert system and all(a["app_mb"] is None and a["total_mb"] is None for a in system)
    assert obj["data"]["total_user_mb"] > 0


def test_apps_list_without_sizes_unchanged(phone, capsys):
    _, obj = run_cli(capsys, "apps", "list")
    assert "app_mb" not in obj["data"]["apps"][0] and "total_user_mb" not in obj["data"]


def test_sizes_from_rows_keeps_unknown_as_none():
    rows = [
        {"CFBundleIdentifier": "a", "StaticDiskUsage": 5, "DynamicDiskUsage": 7},
        {"CFBundleIdentifier": "b"},
        {"StaticDiskUsage": 1},
    ]
    assert device.sizes_from_rows(rows) == {
        "a": {"app": 5, "data": 7},
        "b": {"app": None, "data": None},
    }


def test_unused_lists_unlaunched_user_apps_by_size(phone, capsys):
    code, obj = run_cli(capsys, "apps", "unused", "--days", "60", "--top", "500")
    assert code == 0
    d = obj["data"]
    assert d["available"] and d["source"] == "fixture" and d["coverage_days"] == 60
    used = json.loads((USAGE / "usage.json").read_text())["apps"]
    ids = [a["id"] for a in d["candidates"]]
    assert ids and not set(ids) & set(used)
    assert all(a["type"] == "user" and not a["app_clip"] for a in d["candidates"])
    totals = [a["total_mb"] or 0 for a in d["candidates"]]
    assert totals == sorted(totals, reverse=True)
    assert d["count"] == len(ids) == d["shown"]
    assert any("widgets" in w for w in d["warnings"])


def test_unused_warns_when_usage_is_shorter_than_window(phone, capsys):
    _, obj = run_cli(capsys, "apps", "unused", "--days", "365")
    d = obj["data"]
    assert d["coverage_days"] == 120
    assert any("only covers the last 120 days" in w for w in d["warnings"])


def test_unused_top_limits_but_counts_all(phone, capsys):
    _, obj = run_cli(capsys, "apps", "unused", "--top", "3")
    d = obj["data"]
    assert len(d["candidates"]) == 3 == d["shown"] and d["count"] > 3


def test_unused_without_usage_lists_largest(phone, capsys):
    phone(MAIN)
    code, obj = run_cli(capsys, "apps", "unused", "--top", "5")
    d = obj["data"]
    assert code == 0 and d["available"] is False and "simulated phone" in d["reason"]
    assert len(d["largest"]) == 5 and "candidates" not in d


def test_unused_rejects_bad_numbers(phone, capsys):
    assert run_cli(capsys, "apps", "unused", "--days", "0")[1]["error"]["code"] == errors.BAD_INPUT
    assert run_cli(capsys, "apps", "unused", "--top", "0")[1]["error"]["code"] == errors.BAD_INPUT


def test_unknown_coverage_is_flagged():
    inv = [{"id": "x", "name": "X", "type": "user", "hidden": False, "app_clip": False}]
    result = {"available": True, "usage": {}, "warnings": [], "source": "s"}
    rep = cleanup.unused_report(inv, {}, result, 30, 10)
    assert any("does not say how far back" in w for w in rep["warnings"])


def test_fake_phone_never_reads_the_macs_screen_time(monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(MAIN))
    srcs = usage.default_sources()
    assert [s.name for s in srcs] == ["fixture"]


def test_fixture_usage_scales_to_window(monkeypatch):
    src = usage.FixtureUsageSource(USAGE)
    full = src.read(120, None)
    half = usage.FixtureUsageSource(USAGE).read(60, None)
    k = "com.apple.mobilephone"
    assert full[k]["launches"] == 400 and half[k]["launches"] == 200
    r = usage.get_usage(30, None, [usage.FixtureUsageSource(USAGE)])
    assert r["coverage_days"] == 30 and r["oldest_event"]


def test_uninstall_preview_writes_nothing(phone, capsys, tmp_path):
    code, obj = run_cli(capsys, "apps", "uninstall", APP)
    d = obj["data"]
    assert code == 0 and d["written"] is False and d["token"]
    assert d["app"]["id"] == APP and d["app"]["data_mb"] is not None
    assert "cannot be undone" in d["effect"] and d["token"] in d["next"]
    assert writes(tmp_path / "home") == [] and actions.read_log(UDID) == []


def test_uninstall_needs_token(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", "")
    assert obj["error"]["code"] == errors.CONFIRM_REQUIRED
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", "0123456789")
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert writes(tmp_path / "home") == []


def test_uninstall_tokens_for_several_apps_coexist(phone, capsys, tmp_path):
    t1 = token_for(capsys, "apps", "uninstall", APP)
    t2 = token_for(capsys, "apps", "uninstall", "com.example.app141")
    assert run_cli(capsys, "apps", "uninstall", APP, "--confirm", t1)[1]["data"]["verified"]
    _, obj = run_cli(capsys, "apps", "uninstall", "com.example.app141", "--confirm", t2)
    assert obj["data"]["verified"] and len(writes(tmp_path / "home")) == 2


def test_uninstall_refused_if_app_changed(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "apps", "uninstall", APP)
    orig = device.FakeSession.apps

    def updated(self):
        a = orig(self)
        if APP in a:
            a[APP]["CFBundleShortVersionString"] = "2.0"
        return a

    monkeypatch.setattr(device.FakeSession, "apps", updated)
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert "changed" in obj["error"]["message"] and writes(tmp_path / "home") == []


def test_uninstall_token_is_per_app(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    _, obj = run_cli(capsys, "apps", "uninstall", "com.example.app141", "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH and writes(tmp_path / "home") == []


def test_uninstall_confirmed_removes_app_and_icon(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    code, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    d = obj["data"]
    assert code == 0 and d["written"] and d["verified"] is True
    assert writes(tmp_path / "home") == [{"op": "uninstall_app", "id": APP}]
    snap = d["layout_snapshot"]
    assert f"layout restore {snap}" in d["note"]
    # The saved Home Screen still has the icon; the phone no longer does.
    saved = json.loads((tmp_path / "home" / UDID / "snapshots" / snap / "layout.json").read_text())
    assert APP in json.dumps(saved)
    _, now = run_cli(capsys, "layout", "read")
    assert APP not in json.dumps(now["data"]["layout"])
    _, lst = run_cli(capsys, "apps", "list")
    assert APP not in {a["id"] for a in lst["data"]["apps"]}
    log = actions.read_log(UDID)
    assert [r["status"] for r in log] == ["writing", "verified"]
    assert log[0]["layout_snapshot"] == snap and log[0]["op"] == "uninstall"


def test_uninstall_token_cannot_be_reused(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.NOT_FOUND
    assert len(writes(tmp_path / "home")) == 1


def test_uninstall_refuses_system_and_unknown(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "apps", "uninstall", "com.apple.mobilesafari")
    assert obj["error"]["code"] == errors.NOT_REMOVABLE
    _, obj = run_cli(capsys, "apps", "uninstall", "com.apple.HiddenServiceA")
    assert obj["error"]["code"] == errors.NOT_REMOVABLE
    _, obj = run_cli(capsys, "apps", "uninstall", "com.example.nope")
    assert obj["error"]["code"] == errors.NOT_FOUND
    assert writes(tmp_path / "home") == []


def test_uninstall_offloaded_app_says_data_goes(phone, capsys):
    apps_ = plistlib.loads((MAIN / "apps.plist").read_bytes())
    off = sorted(k for k, v in apps_.items() if v.get("IsDemotedApp"))[0]
    _, obj = run_cli(capsys, "apps", "uninstall", off)
    assert obj["data"]["app"]["offloaded"] is True
    assert "data" in obj["data"]["effect"]


def test_uninstall_write_failure_is_not_retried(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    phone(variant(tmp_path, "WRITE_FAILS", base=USAGE))
    code, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert code == 1 and obj["error"]["code"] == errors.WRITE_FAILED
    assert "Do not retry" in obj["error"]["fix"]
    assert [r["status"] for r in actions.read_log(UDID)] == ["writing", "failed"]


def test_uninstall_ignored_reports_differs(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    phone(variant(tmp_path, "WRITE_IGNORED", base=USAGE))
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["data"]["verified"] is False and "Do not retry" in obj["data"]["note"]
    assert actions.read_log(UDID)[-1]["status"] == "differs"


def test_uninstall_unverified_when_read_back_fails(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "apps", "uninstall", APP)
    orig = device.FakeSession.apps
    calls = {"n": 0}

    def flaky(self):
        calls["n"] += 1
        if writes(tmp_path / "home"):
            raise errors.IphoneError(errors.CONNECTION_FAILED, "gone", "")
        return orig(self)

    monkeypatch.setattr(device.FakeSession, "apps", flaky)
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["ok"] and obj["data"]["verified"] is None
    assert "Do not run it again" in obj["data"]["note"]
    assert actions.read_log(UDID)[-1]["status"] == "unverified"


def test_uninstall_from_folder_drops_emptied_folder():
    state = [
        [{"bundleIdentifier": "d"}],
        [
            {"listType": "folder", "displayName": "F", "iconLists": [[{"bundleIdentifier": "x"}]]},
            {
                "listType": "folder",
                "displayName": "G",
                "iconLists": [[{"bundleIdentifier": "x"}], [{"displayIdentifier": "y"}]],
            },
            {"bundleIdentifier": "x"},
            {"iconType": "custom", "bundleIdentifier": "x"},
        ],
    ]
    out = device._without_app(state, "x")
    assert out[0] == [{"bundleIdentifier": "d"}]
    assert out[1] == [
        {"listType": "folder", "displayName": "G", "iconLists": [[{"displayIdentifier": "y"}]]},
        {"iconType": "custom", "bundleIdentifier": "x"},
    ]


def test_uninstall_next_command_splits_back_to_its_words(phone, capsys):
    _, obj = run_cli(capsys, "apps", "uninstall", APP)
    d = obj["data"]
    cmd = d["next"].split("`")[1]
    assert shlex.split(cmd) == ["apps", "uninstall", APP, "--confirm", d["token"]]


def test_usage_fixture_variant_is_synthetic():
    data = json.loads((USAGE / "usage.json").read_text())
    assert (USAGE / "base").read_text().strip() == "../main"
    ids = set(data["apps"])
    assert all(i.startswith(("com.example.", "com.apple.")) for i in ids)
    shutil.disk_usage(USAGE)  # the directory exists and is readable


def test_refused_uninstall_confirm_uses_up_the_token(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "apps", "uninstall", APP)
    orig = device.FakeSession.apps
    gone = {"on": True}

    def maybe_gone(self):
        a = orig(self)
        if gone["on"]:
            a.pop(APP, None)
        return a

    monkeypatch.setattr(device.FakeSession, "apps", maybe_gone)
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.NOT_FOUND
    gone["on"] = False  # "reinstalled"
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH and writes(tmp_path / "home") == []


def test_reinstalled_app_does_not_match_old_token(phone, capsys, tmp_path, monkeypatch):
    orig = device.FakeSession.apps
    path = {"p": "/private/var/containers/Bundle/Application/AAAA/App.app"}

    def with_path(self):
        a = orig(self)
        if APP in a:
            a[APP]["Path"] = path["p"]
        return a

    monkeypatch.setattr(device.FakeSession, "apps", with_path)
    t = token_for(capsys, "apps", "uninstall", APP)
    path["p"] = "/private/var/containers/Bundle/Application/BBBB/App.app"
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH and writes(tmp_path / "home") == []


def test_snapshot_failure_leaves_token_valid(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "apps", "uninstall", APP)
    from iphonectl import layout_cmds

    orig = layout_cmds.snapshot_state

    def broken(*a, **k):
        raise OSError("read-only store")

    with monkeypatch.context() as m:
        m.setattr(layout_cmds, "snapshot_state", broken)
        _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
        assert obj["error"]["code"] == errors.SNAPSHOT_FAILED and writes(tmp_path / "home") == []
    assert layout_cmds.snapshot_state is orig
    code, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert code == 0 and obj["data"]["verified"] is True


def test_phone_error_during_snapshot_keeps_its_code(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "apps", "uninstall", APP)

    def down(self):
        raise errors.IphoneError(errors.SERVICE_UNAVAILABLE, "metrics", "")

    monkeypatch.setattr(device.FakeSession, "icon_metrics", down)
    _, obj = run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    assert obj["error"]["code"] == errors.SERVICE_UNAVAILABLE and writes(tmp_path / "home") == []


def test_latest_snapshot_after_removal_lacks_the_app(phone, capsys, tmp_path):
    t = token_for(capsys, "apps", "uninstall", APP)
    run_cli(capsys, "apps", "uninstall", APP, "--confirm", t)
    _, snaps = run_cli(capsys, "layout", "snapshots")
    latest = snaps["data"]["snapshots"][-1]["id"]
    saved = (tmp_path / "home" / UDID / "snapshots" / latest / "layout.json").read_text()
    assert APP not in saved


def test_app_with_foreground_minutes_is_not_unused():
    inv = [
        {
            "id": "a",
            "name": "A",
            "type": "user",
            "hidden": False,
            "app_clip": False,
            "offloaded": False,
        },
        {
            "id": "b",
            "name": "B",
            "type": "user",
            "hidden": False,
            "app_clip": False,
            "offloaded": False,
        },
    ]
    result = {
        "available": True,
        "source": "x",
        "usage": {"a": {"launches": 0, "minutes": 3.0}},
        "warnings": [],
        "coverage_days": 90,
    }
    r = cleanup.unused_report(inv, {}, result, 90, 10)
    assert [c["id"] for c in r["candidates"]] == ["b"]
