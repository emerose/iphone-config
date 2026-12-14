"""Device settings (name, language, region format, clock, AssistiveTouch) and the battery
on the fake phone."""

from __future__ import annotations

import asyncio
import json
import shlex

import pytest
from conftest import FIXTURES, MAIN, UDID, run_cli, token_for, variant, writes
from iphonectl import actions, device, errors, info

USAGE = FIXTURES / "usage"
APP = "com.example.app142"


@pytest.fixture
def phone(fake_phone):
    """The fake phone with usage data; call it with another fixture to switch."""
    fake_phone(USAGE)
    return fake_phone


def test_settings_read_and_lists(phone, capsys):
    _, obj = run_cli(capsys, "device", "settings")
    d = obj["data"]
    assert d == {
        "name": "Test iPhone",
        "language": "en-US",
        "locale": "en_US",
        "clock": "12",
        "assistive_touch": "off",
        "supported_languages_count": 9,
        "supported_locales_count": 8,
    }
    _, obj = run_cli(capsys, "device", "settings", "--list", "languages")
    d = obj["data"]
    assert "en-GB" in d["supported_languages"] and d["supported_languages_count"] == 9
    assert "supported_locales" not in d
    _, obj = run_cli(capsys, "device", "settings", "--list", "locales")
    d = obj["data"]
    assert "en_GB" in d["supported_locales"] and "supported_languages" not in d


@pytest.mark.parametrize(
    ("cmd", "value", "field", "op"),
    [
        ("rename", "Spare phone", "name", "set_device_name"),
        ("language", "fr", "language", "set_international"),
        ("locale", "fr_FR", "locale", "set_international"),
        ("clock", "24", "clock", "set_switch"),
        ("assistive-touch", "on", "assistive_touch", "set_switch"),
    ],
)
def test_setting_round_trip(phone, capsys, tmp_path, cmd, value, field, op):
    _, prev = run_cli(capsys, "device", cmd, value)
    d = prev["data"]
    assert d["written"] is False and d["to"] == value and writes(tmp_path / "home") == []
    _, obj = run_cli(capsys, "device", cmd, value, "--confirm", d["token"])
    out = obj["data"]
    assert out["written"] and out["verified"] and out["read_back"] == value
    assert [w["op"] for w in writes(tmp_path / "home")] == [op]
    _, now = run_cli(capsys, "device", "settings")
    assert now["data"][field] == value
    # The undo command, run the same way, puts the old value back.
    undo = out["undo"].split(" ", 2)
    old = undo[2].strip("'")
    _, back = run_cli(capsys, "device", cmd, old)
    run_cli(capsys, "device", cmd, old, "--confirm", back["data"]["token"])
    _, now = run_cli(capsys, "device", "settings")
    assert now["data"][field] == old and len(writes(tmp_path / "home")) == 2
    # The first token was used up, even though the phone is back where the user saw it.
    _, again = run_cli(capsys, "device", cmd, value, "--confirm", d["token"])
    assert again["error"]["code"] == errors.CONFIRM_MISMATCH and len(writes(tmp_path / "home")) == 2
    statuses = [r["status"] for r in actions.read_log(UDID)]
    assert statuses == ["writing", "verified", "writing", "verified"]


def test_setting_unchanged_needs_no_write(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "device", "language", "en-US")
    assert (
        obj["data"]["unchanged"] and "token" not in obj["data"] and writes(tmp_path / "home") == []
    )


def test_unsupported_language_and_locale(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "device", "language", "en-XX")
    assert obj["error"]["code"] == errors.UNSUPPORTED_VALUE and "en-GB" in obj["error"]["message"]
    _, obj = run_cli(capsys, "device", "locale", "en-GB")  # a language code, not a locale
    assert obj["error"]["code"] == errors.UNSUPPORTED_VALUE
    assert writes(tmp_path / "home") == []


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "bad\nname", "tab\there"])
def test_bad_names_refused(phone, capsys, tmp_path, name):
    _, obj = run_cli(capsys, "device", "rename", name)
    assert obj["error"]["code"] == errors.BAD_INPUT and writes(tmp_path / "home") == []


def test_rename_quotes_in_next_command(phone, capsys):
    _, obj = run_cli(capsys, "device", "rename", "Sam's phone")
    cmd = obj["data"]["next"].split("`")[1]
    assert shlex.split(cmd)[:3] == ["device", "rename", "Sam's phone"]
    _, obj = run_cli(capsys, "device", "rename", "--", "-Kitchen-")
    cmd = obj["data"]["next"].split("`")[1]
    assert shlex.split(cmd)[-2:] == ["--", "-Kitchen-"]


def test_setting_write_failure(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "rename", "New")
    phone(variant(tmp_path, "WRITE_FAILS", base=USAGE))
    _, obj = run_cli(capsys, "device", "rename", "New", "--confirm", t)
    assert obj["error"]["code"] == errors.WRITE_FAILED
    assert actions.read_log(UDID)[-1]["status"] == "failed"


def test_setting_ignored_reports_differs(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "rename", "New")
    phone(variant(tmp_path, "WRITE_IGNORED", base=USAGE))
    _, obj = run_cli(capsys, "device", "rename", "New", "--confirm", t)
    assert obj["data"]["verified"] is False and obj["data"]["read_back"] == "Test iPhone"


def test_set_international_refuses_other_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("IPHONECTL_HOME", str(tmp_path))
    s = device.open_session(backend=device.FakeBackend(MAIN))
    with pytest.raises(errors.IphoneError) as e:
        s.set_international("TimeZone", "UTC")
    assert e.value.code == errors.INTERNAL and not (tmp_path / ".fake-device").exists()


@pytest.mark.parametrize(
    ("command", "value", "label"),
    [
        ("clock", "24", "time format (12 or 24-hour) setting"),
        ("assistive-touch", "on", "AssistiveTouch setting"),
    ],
)
def test_switch_confirm_says_it_shows_at_once(phone, capsys, command, value, label):
    t = token_for(capsys, "device", command, value)
    _, obj = run_cli(capsys, "device", command, value, "--confirm", t)
    note = obj["data"]["note"]
    assert obj["data"]["verified"] and "straight away" in note and f"new {label} " in note


def test_switch_already_set_needs_no_write(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "device", "assistive-touch", "off")
    assert obj["data"]["unchanged"] and "token" not in obj["data"]
    assert writes(tmp_path / "home") == []


def test_unreadable_switch_is_unreported(monkeypatch):
    """A key the phone lacks, or one a profile hides, reads as None instead of failing
    every settings command."""
    from pymobiledevice3.exceptions import GetProhibitedError, MissingValueError

    class Lockdown:
        async def get_value(self, domain=None, key=None):
            if key == "Uses24HourClock":
                raise MissingValueError("", None, "27.0", "MissingValue")
            raise GetProhibitedError("", None, "27.0", "GetProhibited")

    s = device.RealSession.__new__(device.RealSession)
    monkeypatch.setattr(s, "_ld", lambda: Lockdown(), raising=False)
    monkeypatch.setattr(s, "_run", lambda coro: asyncio.run(coro), raising=False)
    assert s.switches() == {"Uses24HourClock": None, "AssistiveTouch": None}


def test_set_switch_refuses_other_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("IPHONECTL_HOME", str(tmp_path))
    s = device.open_session(backend=device.FakeBackend(MAIN))
    with pytest.raises(errors.IphoneError) as e:
        s.set_switch("VoiceOverTouch", True)
    assert e.value.code == errors.INTERNAL and not (tmp_path / ".fake-device").exists()


@pytest.mark.parametrize(("cmd", "value"), [("clock", "13"), ("assistive-touch", "yes")])
def test_switch_takes_only_its_two_values(phone, capsys, tmp_path, cmd, value):
    _, obj = run_cli(capsys, "device", cmd, value)
    assert obj["error"]["code"] == errors.BAD_INPUT and writes(tmp_path / "home") == []


def test_switch_write_sends_the_lockdown_type(monkeypatch):
    """The real session sends the clock as a bool and AssistiveTouch as 0 or 1, under
    the keys pymobiledevice3 uses."""
    sent = []

    class Lockdown:
        async def set_value(self, value, domain=None, key=None):
            sent.append((value, domain, key))

    s = device.RealSession.__new__(device.RealSession)
    monkeypatch.setattr(s, "_ld", lambda: Lockdown(), raising=False)
    monkeypatch.setattr(s, "_run", lambda coro: asyncio.run(coro), raising=False)
    s.set_switch("Uses24HourClock", True)
    s.set_switch("AssistiveTouch", False)
    assert sent == [
        (True, None, "Uses24HourClock"),
        (0, "com.apple.Accessibility", "AssistiveTouchEnabledByiTunes"),
    ]


@pytest.mark.parametrize(
    ("raw", "want"), [(True, True), (0, False), (1, True), (2, None), ("1", None), (None, None)]
)
def test_switch_values_from_the_phone(raw, want):
    assert device.switch_value(raw) is want


def test_unreported_switch_shows_unknown(phone, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(
        device.FakeSession,
        "switches",
        lambda self: {"Uses24HourClock": None, "AssistiveTouch": None},
    )
    _, obj = run_cli(capsys, "device", "settings")
    assert obj["data"]["clock"] is None and obj["data"]["assistive_touch"] is None
    _, obj = run_cli(capsys, "device", "clock", "24")
    effect = obj["data"]["effect"]
    assert obj["data"]["from"] is None and "did not report" in effect
    assert "changed back" not in effect


def test_battery_reads_ios27_shape(phone, capsys):
    _, obj = run_cli(capsys, "device", "battery")
    d = obj["data"]
    assert d["design_mah"] == 4000 and d["full_charge_mah"] == 3600
    assert d["health_percent_estimate"] == 90 and d["cycle_count"] == 100
    assert d["temperature_c"] == 29.5 and "Settings" in d["note"]


def test_battery_reads_older_flat_shape():
    b = {
        "CurrentCapacity": 50,
        "CycleCount": 3,
        "DesignCapacity": 3000,
        "AppleRawMaxCapacity": 2700,
    }
    out = info.summarize_battery(b)
    assert out["health_percent_estimate"] == 90 and out["cycle_count"] == 3


def test_battery_without_capacities_has_no_estimate():
    out = info.summarize_battery({"CurrentCapacity": 50, "IsCharging": True})
    assert out == {"percent": 50, "charging": True}


def _set_fake_state(tmp_path, **kv):
    p = tmp_path / "home" / ".fake-device" / UDID / "state.json"
    data = json.loads(p.read_text()) if p.is_file() else {}
    data.update(kv)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))


def test_unchanged_confirm_uses_up_the_token(phone, capsys, tmp_path):
    """A confirm that finds the value already set must not leave the token for later."""
    t = token_for(capsys, "device", "rename", "Spare2")
    _set_fake_state(tmp_path, DeviceName="Spare2")
    _, obj = run_cli(capsys, "device", "rename", "Spare2", "--confirm", t)
    assert obj["data"]["unchanged"] is True
    _set_fake_state(tmp_path, DeviceName="Test iPhone")
    _, obj = run_cli(capsys, "device", "rename", "Spare2", "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH and writes(tmp_path / "home") == []


def test_wrong_token_on_refusal_keeps_the_real_one(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "language", "fr")
    _, obj = run_cli(capsys, "device", "language", "xx", "--confirm", "wrong")
    assert obj["error"]["code"] == errors.UNSUPPORTED_VALUE
    code, obj = run_cli(capsys, "device", "language", "fr", "--confirm", t)
    assert code == 0 and obj["data"]["verified"] is True


def test_connection_error_before_check_keeps_the_token(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "device", "rename", "Spare2")

    def down(self):
        raise errors.IphoneError(errors.CONNECTION_FAILED, "gone", "")

    with monkeypatch.context() as m:
        m.setattr(device.FakeSession, "international", down)
        _, obj = run_cli(capsys, "device", "rename", "Spare2", "--confirm", t)
        assert obj["error"]["code"] == errors.CONNECTION_FAILED
    code, obj = run_cli(capsys, "device", "rename", "Spare2", "--confirm", t)
    assert code == 0 and obj["data"]["verified"] is True


SCOTLAND_FLAG = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"


@pytest.mark.parametrize(
    "name",
    ["\U0001f468‍\U0001f469‍\U0001f467 phone", "Café ☕️", SCOTLAND_FLAG],
)
def test_names_with_emoji_sequences_are_fine(phone, capsys, name):
    code, obj = run_cli(capsys, "device", "rename", name)
    assert code == 0 and obj["data"]["token"]


@pytest.mark.parametrize(
    "name",
    [
        "nul\x00name",
        "line sep",
        "private",
        "‏",
        "​⁠",
        "abc‮dcba",
        "Test iPhone​",
        "́",
    ],
)
def test_control_and_separator_names_refused(phone, capsys, tmp_path, name):
    _, obj = run_cli(capsys, "device", "rename", name)
    assert obj["error"]["code"] == errors.BAD_INPUT


def test_dash_name_gives_runnable_next_and_undo(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "device", "rename", "--", "-Kitchen-")
    nxt = obj["data"]["next"]
    cmd = nxt.split("`")[1]
    assert cmd.endswith("-- -Kitchen-")
    code, obj = run_cli(capsys, *cmd.split()[:-1], "-Kitchen-")
    assert code == 0 and obj["data"]["verified"] is True
    undo = obj["data"]["undo"]
    assert undo == "device rename 'Test iPhone'"
    # And back from a dash name: undo puts the value after --.
    t = token_for(capsys, "device", "rename", "Plain")
    _, obj = run_cli(capsys, "device", "rename", "Plain", "--confirm", t)
    assert obj["data"]["undo"] == "device rename -- -Kitchen-"


def test_battery_none_is_service_unavailable_not_internal():
    assert info.summarize_battery(None) == {}


def test_a_lockdown_refusal_of_a_setting_stays_phone_refused(phone, capsys, tmp_path, monkeypatch):
    """SetProhibited on rename means nothing changed: PHONE_REFUSED with the restriction
    fix, not WRITE_FAILED's 'may or may not have changed'."""
    from pymobiledevice3.exceptions import SetProhibitedError

    t = token_for(capsys, "device", "rename", "New")

    def refuse(self, name):
        raise device._map_exception(SetProhibitedError("", None, "27.0", "SetProhibited"))

    monkeypatch.setattr(device.FakeSession, "set_device_name", refuse)
    code, obj = run_cli(capsys, "device", "rename", "New", "--confirm", t)
    assert code == 1 and obj["error"]["code"] == errors.PHONE_REFUSED, obj
    assert "restriction" in obj["error"]["fix"]
    assert "may or may not" not in obj["error"]["message"]
    assert actions.read_log(UDID)[-1]["status"] == "failed"
