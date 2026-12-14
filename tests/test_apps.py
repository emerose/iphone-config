import argparse
import plistlib
from pathlib import Path

import pytest
from iphonectl import apps

FIXTURE = Path(__file__).parent / "fixtures" / "main"


@pytest.fixture(scope="module")
def fixture_data():
    with open(FIXTURE / "apps.plist", "rb") as f:
        session_apps = plistlib.load(f)
    with open(FIXTURE / "icon_state.plist", "rb") as f:
        icon_state = plistlib.load(f)
    return session_apps, icon_state


class FakeCtx:
    def __init__(self, session_apps, icon_state):
        self._s = type(
            "S", (), {"apps": lambda _s: session_apps, "icon_state": lambda _s: icon_state}
        )()

    def session(self):
        return self._s


SYNTH_APPS = {
    "com.example.b": {
        "ApplicationType": "User",
        "CFBundleDisplayName": "beta",
        "iTunesMetadata": {"genre": "Games"},
    },
    "com.example.a": {
        "ApplicationType": "User",
        "CFBundleDisplayName": "Alpha",
        "IsDemotedApp": True,
    },
    "com.example.f": {"ApplicationType": "User", "CFBundleName": "Foldered"},
    "com.example.clip": {
        "ApplicationType": "User",
        "CFBundleDisplayName": "Clip",
        "IsAppClip": True,
    },
    "com.apple.mobilesafari": {"ApplicationType": "System", "CFBundleDisplayName": "Safari"},
    "com.apple.Svc": {
        "ApplicationType": "System",
        "CFBundleDisplayName": "Svc",
        "SBAppTags": ["hidden"],
    },
    "com.apple.webapp": {"ApplicationType": "System", "CFBundleDisplayName": "Web"},
    "com.apple.Odd": {"ApplicationType": "Internal", "CFBundleDisplayName": "Odd"},
}

SYNTH_STATE = [
    [{"displayIdentifier": "com.apple.mobilesafari", "bundleIdentifier": "com.apple.mobilesafari"}],
    [
        {"displayIdentifier": "com.example.a", "displayName": "Alpha"},
        {
            "displayName": "F",
            "listType": "folder",
            "iconLists": [[{"bundleIdentifier": "com.example.f"}]],
        },
        {
            "iconType": "custom",
            "elementType": "widget",
            "bundleIdentifier": "com.example.b",
            "iconLists": [],
        },
        {
            "displayIdentifier": "clip-uuid",
            "displayName": "Clip",
            "webClipURL": "https://example.com",
        },
    ],
]


def by_id(records):
    return {r["id"]: r for r in records}


def test_synthetic_fields():
    recs = by_id(apps.inventory(SYNTH_APPS, SYNTH_STATE))
    assert recs["com.example.b"] == {
        "id": "com.example.b",
        "name": "beta",
        "type": "user",
        "category": "Games",
        "offloaded": False,
        "app_clip": False,
        "hidden": False,
        "tags": [],
        "on_home_screen": False,  # a widget from the app is not the app
    }
    assert recs["com.example.a"]["offloaded"] and recs["com.example.a"]["on_home_screen"]
    assert recs["com.example.f"]["name"] == "Foldered" and recs["com.example.f"]["on_home_screen"]
    assert recs["com.example.clip"]["app_clip"]
    assert recs["com.apple.mobilesafari"]["type"] == "system"
    assert recs["com.apple.mobilesafari"]["category"] == "Utilities"
    assert recs["com.apple.mobilesafari"]["on_home_screen"]
    assert recs["com.apple.Svc"]["hidden"]
    assert recs["com.apple.Svc"]["tags"] == ["hidden"]
    assert recs["com.apple.webapp"]["hidden"]
    assert recs["com.apple.Odd"]["hidden"] and recs["com.apple.Odd"]["type"] == "system"


def test_sorted_by_name_case_insensitive():
    names = [r["name"] for r in apps.inventory(SYNTH_APPS)]
    assert names == sorted(names, key=str.casefold)
    assert names[:2] == ["Alpha", "beta"]


def test_without_icon_state_on_home_is_null():
    assert all(r["on_home_screen"] is None for r in apps.inventory(SYNTH_APPS))


def test_home_screen_ids_skips_non_apps():
    assert apps.home_screen_ids(SYNTH_STATE) == {
        "com.apple.mobilesafari",
        "com.example.a",
        "com.example.f",
    }


def test_cmd_list_synthetic_default_and_all():
    ctx = FakeCtx(SYNTH_APPS, SYNTH_STATE)
    data = apps.cmd_list(argparse.Namespace(all=False), ctx)
    ids = {a["id"] for a in data["apps"]}
    assert ids == {
        "com.example.a",
        "com.example.b",
        "com.example.f",
        "com.example.clip",
        "com.apple.mobilesafari",
    }
    assert data["count"] == 5
    assert data["counts"] == {"user": 4, "system": 1, "offloaded": 1, "app_library_only": 2}
    full = apps.cmd_list(argparse.Namespace(all=True), ctx)
    assert full["count"] == len(SYNTH_APPS)
    assert full["counts"]["app_library_only"] == 2


def test_fixture_inventory(fixture_data):
    session_apps, icon_state = fixture_data
    recs = apps.inventory(session_apps, icon_state)
    assert len(recs) == len(session_apps)
    visible = [r for r in recs if not r["hidden"]]
    # Every app placed on the Home Screen is a visible app.
    placed = apps.home_screen_ids(icon_state)
    assert placed <= {r["id"] for r in visible}
    assert sum(r["on_home_screen"] for r in recs) == len(placed)
    # Hidden entries are system services only; every user app is visible.
    assert all(r["type"] == "system" for r in recs if r["hidden"])
    assert all(not r["hidden"] for r in recs if r["type"] == "user")
    # Visible Apple apps get a category from the table.
    assert all(r["category"] for r in visible if r["type"] == "system")


def test_fixture_cmd_list(fixture_data):
    data = apps.cmd_list(argparse.Namespace(all=False), FakeCtx(*fixture_data))
    c = data["counts"]
    assert data["count"] == c["user"] + c["system"] == len(data["apps"])
    assert c["user"] == 163
    assert c["system"] == 16
    assert c["offloaded"] == 46
    assert c["app_library_only"] == data["count"] - 165
    full = apps.cmd_list(argparse.Namespace(all=True), FakeCtx(*fixture_data))
    assert full["count"] == 184


def test_cmd_list_reads_icon_state_before_apps():
    # RealSession.apps() opens lockdown inside a coroutine, which fails with
    # "event loop is already running" unless another read connected first.
    calls = []

    class S:
        def icon_state(self):
            calls.append("icon_state")
            return SYNTH_STATE

        def apps(self):
            if "icon_state" not in calls:
                raise RuntimeError("This event loop is already running")
            calls.append("apps")
            return SYNTH_APPS

    ctx = type("C", (), {"session": lambda _c: S()})()
    data = apps.cmd_list(argparse.Namespace(all=False), ctx)
    assert data["count"] == 5
