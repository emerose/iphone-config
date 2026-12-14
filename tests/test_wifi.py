"""Reaching the phone over Wi-Fi: only with --udid and --allow-wifi, USB preferred, the
link always named, the phone's identity checked, and writes on the usual confirm path.

Fixtures are temporary variants of the synthetic main phone with a devices.plist that
lists it on Wi-Fi only (blank name and model, as the real listing gives)."""

from __future__ import annotations

import argparse
import ast
import asyncio
import plistlib
from pathlib import Path

import pytest
from conftest import MAIN, run_cli, token_for, writes
from iphonectl import cli, device, errors, profiles, store
from iphonectl.device import DeviceRef, select_device
from iphonectl.errors import IphoneError

UDID = "00000000-0000000000000000"  # main's phone
OTHER = "11111111-1111111111111111"  # the second synthetic phone
PKG = Path(device.__file__).parent


def fixture(tmp_path: Path, *rows: tuple[str, list[str]], lockdown=None, markers=()) -> Path:
    """A variant of main whose device listing is ``rows`` of (udid, connections). A row
    off USB has a blank name, model and class. ``lockdown``: keys to override."""
    d = tmp_path / f"fx{len(list(tmp_path.glob('fx*')))}"
    d.mkdir()
    (d / "base").write_text(str(MAIN))
    listing = []
    for udid, conns in rows:
        usb = "USB" in conns
        listing.append(
            {
                "udid": udid,
                "name": "Test iPhone" if usb else "",
                "product_type": "iPhone99,1" if usb else "",
                "ios": "27.0" if usb else "",
                "device_class": "iPhone" if usb else "",
                "connections": conns,
            }
        )
    (d / "devices.plist").write_bytes(plistlib.dumps(listing))
    if lockdown:
        values = plistlib.loads((MAIN / "lockdown.plist").read_bytes())
        values.update(lockdown)
        (d / "lockdown.plist").write_bytes(plistlib.dumps(values))
    for m in markers:
        (d / m).touch()
    return d


def wifi(*argv: str) -> list[str]:
    return ["--udid", UDID, "--allow-wifi", *argv]


def ref(udid: str, *conns: str) -> DeviceRef:
    return DeviceRef(udid, "", "", "", "", list(conns))


# ---- selection


def test_wifi_only_without_the_flag_is_no_device_listing_udids():
    for udid in (None, "a"):
        with pytest.raises(IphoneError) as e:
            select_device([ref("a", "Network"), ref("b", "Network")], udid)
        assert e.value.code == errors.NO_DEVICE
        assert "a" in e.value.message and "--allow-wifi" in e.value.fix
        assert "asks" in e.value.fix


def test_the_flag_picks_only_the_named_phone():
    refs = [ref("a", "Network"), ref("b", "USB")]
    assert select_device(refs, "a", allow_wifi=True).udid == "a"
    # Without a UDID the flag picks nothing: the USB phone, or no phone at all.
    assert select_device(refs, None, allow_wifi=True).udid == "b"
    with pytest.raises(IphoneError) as e:
        select_device([ref("a", "Network")], None, allow_wifi=True)
    assert e.value.code == errors.NO_DEVICE
    with pytest.raises(IphoneError) as e:
        select_device(refs, "zz", allow_wifi=True)
    assert e.value.code == errors.DEVICE_NOT_FOUND
    assert "--udid --allow-wifi" in e.value.fix  # keep both flags, never drop them


def test_allow_wifi_needs_udid(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    code, out = run_cli(capsys, "--allow-wifi", "doctor")
    assert code == 1 and out["error"]["code"] == errors.BAD_INPUT
    assert "--udid" in out["error"]["message"]


def test_doctor_over_wifi_names_the_phone_and_the_link(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    code, out = run_cli(capsys, *wifi("doctor"))
    assert code == 0, out
    dev = out["data"]["device"]
    assert dev["transport"] == "Network" and dev["name"] == "Test iPhone"
    assert any("Connected over Wi-Fi" in w for w in out["data"]["warnings"])


def test_usb_is_used_when_the_phone_is_on_both(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["USB", "Network"])))
    code, out = run_cli(capsys, *wifi("doctor"))
    assert code == 0 and out["data"]["device"]["transport"] == "USB"
    assert any("on the cable" in w for w in out["data"]["warnings"])
    code, out = run_cli(capsys, "doctor")
    assert any("also visible over Wi-Fi" in w for w in out["data"]["warnings"])


def test_other_wifi_phones_are_listed_never_chosen(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["USB"]), (OTHER, ["Network"])))
    code, out = run_cli(capsys, "doctor")
    assert code == 0 and out["data"]["device"]["udid"] == UDID
    assert out["data"]["wifi_only_udids"] == [OTHER]
    assert any("1 other phone" in w for w in out["data"]["warnings"])
    code, out = run_cli(capsys, "--udid", OTHER, "doctor")
    assert code == 1 and out["error"]["code"] == errors.NO_DEVICE
    # Worded for the named phone: another phone is on the cable.
    assert out["error"]["message"] == f"{OTHER} is visible over Wi-Fi only."


def test_an_ipad_on_wifi_is_refused(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["Network"]), lockdown={"DeviceClass": "iPad"}))
    code, out = run_cli(capsys, *wifi("info"))
    assert code == 1 and out["error"]["code"] == errors.NOT_IPHONE


def test_a_different_phone_answering_is_wrong_device(fake_phone, tmp_path, capsys):
    home = fake_phone(fixture(tmp_path, (UDID, ["Network"]), lockdown={"UniqueDeviceID": OTHER}))
    code, out = run_cli(capsys, *wifi("device", "clock", "24"))
    assert code == 1 and out["error"]["code"] == errors.WRONG_DEVICE
    assert writes(home) == []


def test_the_fake_phone_never_switches_link():
    backend = device.FakeBackend(MAIN)
    with pytest.raises(IphoneError) as e:
        backend.connect(ref(UDID, "USB"), "Network")
    assert e.value.code == errors.NO_DEVICE and "Wi-Fi" in e.value.message


# ---- the real session names its link


def test_every_create_using_usbmux_call_names_its_link():
    """With connection_type None, usbmux falls back to Wi-Fi on its own."""
    calls = 0
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == (
                "create_using_usbmux"
            ):
                calls += 1
                kw = {k.arg: k.value for k in node.keywords}
                assert "connection_type" in kw, f"{path.name}:{node.lineno}"
                value = kw["connection_type"]
                assert not (isinstance(value, ast.Constant) and value.value is None)
    assert calls >= 2


@pytest.mark.parametrize("transport", ["USB", "Network"])
def test_real_session_asks_for_its_link(monkeypatch, transport):
    from pymobiledevice3 import lockdown

    seen = {}

    async def fake_create(**kw):
        seen.update(kw)
        return object()

    monkeypatch.setattr(lockdown, "create_using_usbmux", fake_create)
    s = device.RealSession(ref(UDID, transport), transport)
    s._ld()
    assert seen["connection_type"] == transport and seen["serial"] == UDID


def test_a_silent_phone_on_wifi_times_out(monkeypatch):
    from pymobiledevice3 import lockdown

    async def never(**kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(lockdown, "create_using_usbmux", never)
    monkeypatch.setattr(device, "WIFI_CONNECT_TIMEOUT", 0.05)
    s = device.RealSession(ref(UDID, "Network"), "Network")
    with pytest.raises(IphoneError) as e:
        s._ld()
    assert e.value.code == errors.CONNECTION_FAILED and "Wi-Fi" in e.value.message


def test_errors_are_worded_for_the_link():
    from pymobiledevice3 import exceptions as x

    usb = device._map_exception(x.DeviceNotFoundError(UDID))
    assert usb.message == "No iPhone is connected over USB."
    net = device._map_exception(x.DeviceNotFoundError(UDID), transport="Network")
    assert net.code == errors.NO_DEVICE and "Wi-Fi" in net.message
    drop = device._map_exception(x.ConnectionTerminatedError(), transport="Network")
    assert drop.code == errors.CONNECTION_FAILED and "read the phone back" in drop.fix
    usb_drop = device._map_exception(x.ConnectionTerminatedError())
    assert usb_drop.fix == "Check the cable, unlock the phone, and try again."
    stale = device._map_exception(x.BadDevError("rejected"), transport="Network")
    assert stale.code == errors.NO_DEVICE and "Wi-Fi" in stale.message
    trust = device._map_exception(x.NotTrustedError(), transport="Network")
    assert trust.fix.startswith("Trust can only be set up over the cable")


def test_allow_wifi_is_not_taken_for_a_secret():
    assert not cli._may_hold_secret(["--udid", UDID, "--allow-wifi", "info"])
    assert cli._may_hold_secret(["profiles", "wifi", "--", "Home"])


# ---- writes over Wi-Fi


def test_a_layout_write_over_wifi_uses_the_confirm_path(fake_phone, tmp_path, capsys):
    home = fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    path = tmp_path / "draft.json"
    code, out = run_cli(capsys, *wifi("layout", "read", "--out", str(path)))
    assert code == 0, out
    import json

    draft = json.loads(path.read_text())
    app = next(x for x in draft["pages"][1] if isinstance(x, str))
    draft["pages"][1].remove(app)
    draft["pages"][-1].insert(0, app)
    path.write_text(json.dumps(draft))
    code, out = run_cli(capsys, *wifi("layout", "diff", str(path)))
    token = out["data"]["token"]
    code, out = run_cli(capsys, *wifi("layout", "apply", str(path), "--confirm", token))
    assert code == 0 and out["data"]["verified"], out
    assert [w["transport"] for w in writes(home)] == ["Network"]
    assert {h["transport"] for h in store.read_history(UDID)} == {"Network"}


def test_a_link_drop_mid_write_is_write_failed_and_not_retried(fake_phone, tmp_path, capsys):
    home = fake_phone(fixture(tmp_path, (UDID, ["Network"]), markers=["LINK_DROPS"]))
    token = token_for(capsys, *wifi("device", "clock", "24"))
    code, out = run_cli(capsys, *wifi("device", "clock", "24", "--confirm", token))
    assert code == 1 and out["error"]["code"] == errors.WRITE_FAILED
    assert "may or may not" in out["error"]["message"]
    assert len(writes(home)) == 1  # the write landed once; nothing was resent
    # Running the confirm again writes nothing: the change did land, so the phone
    # already reads 24.
    code, out = run_cli(capsys, *wifi("device", "clock", "24", "--confirm", token))
    assert code == 0 and out["data"]["unchanged"] and len(writes(home)) == 1


def test_a_preview_on_one_link_confirms_on_the_other(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["USB", "Network"])))
    token = token_for(capsys, "device", "clock", "24")
    fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    code, out = run_cli(capsys, *wifi("device", "clock", "24", "--confirm", token))
    assert code == 0 and out["data"]["verified"], out
    token = token_for(capsys, *wifi("device", "clock", "12"))
    fake_phone(fixture(tmp_path, (UDID, ["USB"])))
    code, out = run_cli(capsys, "device", "clock", "12", "--confirm", token)
    assert code == 0 and out["data"]["verified"], out


def test_backups_need_the_cable(fake_phone, tmp_path, capsys):
    home = fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    code, out = run_cli(capsys, *wifi("backup", "create"))
    assert code == 1 and out["error"]["code"] == errors.USB_REQUIRED
    assert writes(home) == []
    code, out = run_cli(capsys, *wifi("backup", "info"))
    assert code == 0, out


def test_restart_over_wifi_says_how_to_reconnect(fake_phone, tmp_path, capsys):
    fake_phone(fixture(tmp_path, (UDID, ["Network"])))
    token = token_for(capsys, *wifi("device", "restart"))
    code, out = run_cli(capsys, *wifi("device", "restart", "--confirm", token))
    assert code == 0 and "--allow-wifi" in out["data"]["note"]


def test_the_users_wifi_profile_command_keeps_the_flag():
    args = argparse.Namespace(ssid="Home", security="wpa", hidden=False, allow_wifi=True)
    assert "--udid X --allow-wifi profiles wifi" in profiles.wifi_command("X", args, "t")
    args.allow_wifi = False
    assert "--allow-wifi" not in profiles.wifi_command("X", args, "t")
