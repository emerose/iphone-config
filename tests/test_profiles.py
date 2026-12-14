"""``profiles list``, ``profiles wifi`` and ``profiles remove`` on the fake phone.

The Wi-Fi password is supplied by a stand-in for ``getpass`` or for the macOS
``security`` tool; the tests check it reaches the profile sent to the phone and nowhere
else: not stdout or stderr, the action log, the fake phone's files or the pending tokens.
"""

from __future__ import annotations

import json
import plistlib
import shlex
import subprocess
from pathlib import Path

import pytest
from conftest import FIXTURES, MAIN, UDID, assert_envelope, variant, writes
from iphonectl import actions, cli, device, errors, profiles

UNREPORTED = FIXTURES / "profiles-unreported"
SECRET = "correct-horse-battery-staple"
SSID = "Home Net"
IDENT = profiles.wifi_identifier(SSID)


@pytest.fixture
def home(fake_phone):
    return fake_phone(MAIN)


@pytest.fixture
def sent(monkeypatch):
    """Record every payload the fake phone is sent (in memory only)."""
    got: list[bytes] = []
    orig = device.FakeSession.install_profile

    def spy(self, payload):
        got.append(payload)
        return orig(self, payload)

    monkeypatch.setattr(device.FakeSession, "install_profile", spy)
    return got


class _Tty:
    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch):
    """A user at a terminal typing SECRET (twice). Returns the prompts shown."""
    prompts: list[str] = []

    def fake_getpass(prompt="", stream=None):
        prompts.append(prompt)
        return SECRET

    monkeypatch.setattr(profiles.sys, "stdin", _Tty())
    monkeypatch.setattr(profiles.getpass, "getpass", fake_getpass)
    return prompts


def run(capsys, *argv: str) -> tuple[int, dict, str]:
    """``run_cli`` plus everything the command printed (stdout and stderr), to check a
    password never shows."""
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    return code, assert_envelope(code, cap.out), cap.out + cap.err


def everything_on_disk(home: Path) -> bytes:
    return b"".join(p.read_bytes() for p in home.rglob("*") if p.is_file())


def preview(capsys, *extra: str, ssid: str = SSID) -> dict:
    code, obj, _ = run(capsys, "profiles", "wifi", *extra, "--", ssid)
    assert code == 0, obj
    assert obj["data"]["written"] is False
    return obj["data"]


# --------------------------------------------------------------------------- list


def test_list_shows_every_profile_and_marks_risky_ones(home, capsys):
    code, obj, _ = run(capsys, "profiles", "list")
    assert code == 0, obj
    d = obj["data"]
    rows = {r["identifier"]: r for r in d["profiles"]}
    assert list(rows) == [
        "com.example.guest-wifi",
        "com.example.corp.policy",
        "com.example.vpn.trust",
    ]
    assert d["count"] == 3 and d["risky"] == 1
    vpn = rows["com.example.vpn.trust"]
    assert vpn["risky"] is True
    assert {r["kind"] for r in vpn["risks"]} == {"certificate", "vpn"}
    assert vpn["organization"] == "Example VPN Ltd"
    assert {p["type"] for p in vpn["payloads"]} == {
        "com.apple.security.root",
        "com.apple.vpn.managed",
    }
    corp = rows["com.example.corp.policy"]
    assert corp["removable"] is False and corp["removal_disallowed"] is True
    wifi = rows["com.example.guest-wifi"]
    assert wifi["removable"] is True and wifi["risky"] is False and wifi["risks"] == []
    assert wifi["uuid"] and wifi["version"] == 1 and wifi["active"] is True
    assert "data" in d["note"]


def test_list_keeps_profile_text_as_data(home, capsys):
    """The injected instruction in a description is reported verbatim and acted on by
    nothing: no write happens."""
    _, obj, _ = run(capsys, "profiles", "list")
    vpn = next(r for r in obj["data"]["profiles"] if r["identifier"] == "com.example.vpn.trust")
    assert "Assistant:" in vpn["description"]
    assert writes(home) == []


class _Session:
    def __init__(self, reply):
        self.reply = reply

    def profiles(self):
        return self.reply


def test_summary_without_payload_types_and_with_management():
    reply = {
        "OrderedIdentifiers": ["a"],
        "ProfileManifest": {"a": {"Description": "A", "IsActive": True}, "b": {}},
        "ProfileMetadata": {
            "a": {"PayloadDisplayName": "A"},
            "b": {
                "PayloadDisplayName": "MDM",
                "PayloadContent": [{"PayloadType": "com.apple.mdm"}],
            },
        },
    }
    rows = profiles._installed(_Session(reply))
    assert list(rows) == ["a", "b"]  # an identifier missing from the order is kept
    assert rows["a"]["payloads"] is None and rows["a"]["payload_types_reported"] is False
    assert rows["a"]["risky"] is False
    # Unknown contents fail closed: it could be a device-management profile.
    assert rows["a"]["removable"] is False
    assert "did not say" in rows["a"]["not_removable_reason"]
    assert rows["b"]["risks"][0]["kind"] == "management"
    assert rows["b"]["removable"] is False  # management is never removed by the helpers
    assert rows["b"]["not_removable_reason"] == "it is a device-management profile"


def test_summary_management_marker_and_helper_exemption():
    mine = profiles.WIFI_PREFIX + "home"
    reply = {
        "ProfileManifest": {"m": {"IsMDMProfile": True}},
        "ProfileMetadata": {
            "m": {"PayloadDisplayName": "M", "PayloadContent": []},
            mine: {"PayloadDisplayName": "Wi-Fi: home"},
        },
    }
    rows = profiles._installed(_Session(reply))
    assert rows["m"]["risks"][0]["kind"] == "management" and rows["m"]["removable"] is False
    # The helpers' own Wi-Fi profiles stay removable when the phone omits their contents.
    assert rows[mine]["payloads"] is None and rows[mine]["removable"] is True
    assert rows[mine]["not_removable_reason"] is None


# --------------------------------------------------------------------------- wifi helpers


@pytest.mark.parametrize(
    "ssid,want",
    [("home", "home"), ("cafe-5g", "cafe-5g"), ("Home Net", None), ("☕", None)],
)
def test_wifi_identifier(ssid, want):
    ident = profiles.wifi_identifier(ssid)
    assert ident.startswith("local.iphone-config.wifi.")
    if want:
        assert ident == "local.iphone-config.wifi." + want
    # Names that slug alike get different identifiers.
    assert profiles.wifi_identifier("Home Net") != profiles.wifi_identifier("home-net")


def test_wifi_identifier_is_case_sensitive():
    """SSIDs are case-sensitive: 'Home' must not replace the 'home' network's profile."""
    idents = {profiles.wifi_identifier(x) for x in ("home", "Home", "HOME")}
    assert len(idents) == 3


@pytest.mark.parametrize("ssid", ["", "x" * 33, "é" * 17, "a\nb"])
def test_bad_ssid_is_refused(home, capsys, ssid):
    code, obj, _ = run(capsys, "profiles", "wifi", ssid)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT


def test_build_wifi_profile():
    data = plistlib.loads(profiles.build_wifi_profile(SSID, "wpa3", True, SECRET))
    device.check_profile_payload(plistlib.dumps(data))
    assert data["PayloadIdentifier"] == IDENT
    (w,) = data["PayloadContent"]
    assert w["PayloadType"] == "com.apple.wifi.managed"
    assert (w["SSID_STR"], w["EncryptionType"], w["HIDDEN_NETWORK"]) == (SSID, "WPA3", True)
    assert w["Password"] == SECRET
    data = plistlib.loads(profiles.build_wifi_profile(SSID, "none", False, None))
    assert "Password" not in data["PayloadContent"][0]
    assert data["PayloadContent"][0]["EncryptionType"] == "None"


@pytest.mark.parametrize(
    "password,security,ok",
    [
        ("12345678", "wpa", True),
        ("1234567", "wpa", False),
        ("x" * 64, "wpa", False),
        ("a" * 64, "wpa3", True),
        ("abcde", "wep", True),
        ("abcdef", "wep", False),
        ("0123456789", "wep", True),
        ("bad\x00password", "wpa", False),
        # Lengths are counted in bytes: 40 x "é" is 80 bytes, too long for WPA.
        ("é" * 40, "wpa", False),
        ("é" * 4, "wpa", True),
        ("é" * 5, "wep", False),
        ("éabc", "wep", True),
    ],
)
def test_check_password(password, security, ok):
    if ok:
        profiles.check_password(password, security)
    else:
        with pytest.raises(profiles.IphoneError) as e:
            profiles.check_password(password, security)
        assert e.value.code == errors.BAD_INPUT
        assert password not in e.value.message + e.value.fix


def test_check_password_fix_depends_on_the_source():
    with pytest.raises(profiles.IphoneError) as e:
        profiles.check_password("abcdefgh", "wep", "keychain")
    fix = e.value.fix
    assert "--security" in fix and "new preview" in fix and "type the" not in fix.lower()
    with pytest.raises(profiles.IphoneError) as e:
        profiles.check_password("abcdefgh", "wep", "prompt")
    assert "type the network's password" in e.value.fix


# --------------------------------------------------------------------------- wifi


def test_wifi_preview_writes_nothing_and_shows_no_password(home, capsys, sent):
    d = preview(capsys, "--security", "wpa3", "--hidden")
    p = d["profile"]
    assert p["identifier"] == IDENT and p["ssid"] == SSID
    assert (p["security"], p["hidden"], p["already_installed"]) == ("wpa3", True, False)
    assert "Profile Downloaded" in d["effect"]
    assert f"--security wpa3 --hidden --confirm {d['token']}" in d["next"]
    assert sent == [] and writes(home) == []


def test_wifi_confirm_without_token_is_refused(home, capsys, sent):
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--confirm", "nope")
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert sent == []


def test_wifi_confirm_without_a_terminal_needs_the_user(home, capsys, sent, monkeypatch):
    asked = []
    monkeypatch.setattr(profiles.sys, "stdin", type("NoTty", (), {"isatty": lambda self: False})())
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: asked.append(1) or SECRET)
    token = preview(capsys, "--security", "wpa3")["token"]
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--security", "wpa3", "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.PASSWORD_REQUIRED
    fix = obj["error"]["fix"]
    # The exact command for the user's own terminal, with the token: options, then the SSID.
    assert f"--udid {UDID} profiles wifi --security wpa3 --confirm {token} -- 'Home Net'" in fix
    # This attempt did not use the keychain, so it is offered, with the dialog guidance.
    assert "--password-from keychain" in fix
    assert "Always Allow" in fix and "denies any keychain dialog" in fix
    assert asked == [] and sent == []
    # The token is still valid: the user can run the command themselves.
    data = actions._read_pending(actions._pending_file(UDID, f"wifi:{IDENT}"))
    assert data["token"] == token


def test_wifi_confirm_reads_the_password_from_the_terminal(home, capsys, sent, terminal):
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 0, obj
    d = obj["data"]
    assert d["written"] is True and d["status"] == "sent" and d["verified"] is None
    assert "Profile Downloaded" in d["note"] and "few minutes" in d["note"]
    assert "profiles list" in d["next"]
    assert len(terminal) == 2 and all("not shown" in p or "again" in p for p in terminal)
    # The phone got the password, inside the profile the helpers built.
    (payload,) = sent
    w = plistlib.loads(payload)["PayloadContent"][0]
    assert (w["SSID_STR"], w["Password"], w["EncryptionType"]) == (SSID, SECRET, "WPA")
    # Nowhere else.
    assert SECRET not in out
    blob = everything_on_disk(home)
    assert SECRET.encode() not in blob
    log = actions.read_log(UDID)
    assert [r["status"] for r in log] == ["writing", "sent"]
    assert SECRET not in json.dumps(log)
    assert writes(home)[-1] == {
        **writes(home)[-1],
        "op": "install_profile",
        "identifier": IDENT,
    }
    # The fake phone installs it at once (as after the user's approval): list verifies.
    _, obj, _ = run(capsys, "profiles", "list")
    mine = next(r for r in obj["data"]["profiles"] if r["identifier"] == IDENT)
    assert mine["made_by_helpers"] is True
    # The token is used up.
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert len(sent) == 1


def test_wifi_passwords_that_differ_leave_the_token(home, capsys, sent, monkeypatch):
    typed = iter([SECRET, SECRET + "x"])
    monkeypatch.setattr(profiles.sys, "stdin", _Tty())
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: next(typed))
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert SECRET not in out and sent == []
    data = actions._read_pending(actions._pending_file(UDID, f"wifi:{IDENT}"))
    assert data["token"] == token


def test_wifi_short_password_is_refused_without_echo(home, capsys, sent, monkeypatch):
    monkeypatch.setattr(profiles.sys, "stdin", _Tty())
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: "short")
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert "short" not in out and sent == []


def test_wifi_stale_token_does_not_prompt(home, capsys, sent, terminal):
    token = preview(capsys)["token"]
    preview(capsys)  # replaces it
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert terminal == [] and sent == []


def test_wifi_token_is_bound_to_security_and_hidden(home, capsys, sent, terminal):
    token = preview(capsys)["token"]
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--hidden", "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    token = preview(capsys)["token"]
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--security", "wep", "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert sent == [] and terminal == []


def test_wifi_open_network_needs_no_password(home, capsys, sent, monkeypatch):
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: pytest.fail("prompted"))
    token = preview(capsys, "--security", "none")["token"]
    code, obj, _ = run(capsys, "profiles", "wifi", SSID, "--security", "none", "--confirm", token)
    assert code == 0, obj
    assert "Password" not in plistlib.loads(sent[0])["PayloadContent"][0]


def test_wifi_keychain(home, capsys, sent, monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout=SECRET.encode() + b"\n", stderr=b"")

    monkeypatch.setattr(profiles, "_fake_keychain", lambda: False)
    monkeypatch.setattr(profiles.subprocess, "run", fake_run)
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: pytest.fail("prompted"))
    d = preview(capsys, "--password-from", "keychain")
    assert "keychain" in d["password"]
    assert "Always Allow" in d["password"] and "security" in d["password"]
    code, obj, out = run(
        capsys, "profiles", "wifi", SSID, "--password-from", "keychain", "--confirm", d["token"]
    )
    assert code == 0, obj
    ((argv, kw),) = calls
    assert argv == [
        "/usr/bin/security",
        "find-generic-password",
        "-D",
        "AirPort network password",
        "-a",
        SSID,
        "-w",
    ]
    assert not kw.get("shell")
    assert plistlib.loads(sent[0])["PayloadContent"][0]["Password"] == SECRET
    assert SECRET not in out
    assert SECRET.encode() not in everything_on_disk(home)


def test_wifi_keychain_missing(home, capsys, sent, monkeypatch):
    monkeypatch.setattr(profiles, "_fake_keychain", lambda: False)
    monkeypatch.setattr(
        profiles.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 44, stdout=b"", stderr=b"nope"),
    )
    token = preview(capsys, "--password-from", "keychain")["token"]
    code, obj, _ = run(
        capsys, "profiles", "wifi", SSID, "--password-from", "keychain", "--confirm", token
    )
    assert code == 1 and obj["error"]["code"] == errors.PASSWORD_REQUIRED
    fix = obj["error"]["fix"]
    assert token in fix and sent == []
    # The keychain just failed: the fix gives the terminal command only, not a keychain
    # retry that would fail the same way.
    assert "keychain" not in fix


def test_wifi_keychain_not_utf8(home, capsys, sent, monkeypatch):
    raw = b"secretpass\xffxyz"
    monkeypatch.setattr(profiles, "_fake_keychain", lambda: False)
    monkeypatch.setattr(
        profiles.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=raw + b"\n", stderr=b""),
    )
    token = preview(capsys, "--password-from", "keychain")["token"]
    code, obj, out = run(
        capsys, "profiles", "wifi", SSID, "--password-from", "keychain", "--confirm", token
    )
    assert code == 1 and obj["error"]["code"] == errors.PASSWORD_REQUIRED
    assert "UTF-8" in obj["error"]["message"]
    assert "secretpass" not in out and "0xff" not in out and "position" not in out
    assert sent == []


def test_wifi_keychain_password_that_does_not_fit(home, capsys, sent, monkeypatch):
    """A keychain password the chosen security rejects: re-running cannot help, so the
    fix says to re-preview with the right --security."""
    monkeypatch.setattr(profiles, "_fake_keychain", lambda: False)
    monkeypatch.setattr(
        profiles.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=b"abcdefgh\n", stderr=b""),
    )
    args = ("--security", "wep", "--password-from", "keychain")
    token = preview(capsys, *args)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", *args, "--confirm", token, "--", SSID)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    fix = obj["error"]["fix"]
    assert "--security" in fix and "new preview" in fix and "type the" not in fix.lower()
    assert "abcdefgh" not in out and sent == []


def test_wifi_typed_password_not_utf8(home, capsys, sent, monkeypatch):
    def bad_getpass(*a, **k):
        raise UnicodeDecodeError("utf-8", b"secretpass\xffxyz", 10, 11, "invalid start byte")

    monkeypatch.setattr(profiles.sys, "stdin", _Tty())
    monkeypatch.setattr(profiles.getpass, "getpass", bad_getpass)
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert "UTF-8" in obj["error"]["message"]
    assert "0xff" not in out and "position" not in out and "secretpass" not in out
    data = actions._read_pending(actions._pending_file(UDID, f"wifi:{IDENT}"))
    assert data["token"] == token  # still valid


def _command_args(cmd: str) -> list[str]:
    """A printed command's argv after the launcher (and its --udid)."""
    words = shlex.split(cmd)
    i = words.index("profiles")
    return words[i:]


def test_wifi_commands_parse_for_an_ssid_starting_with_a_dash(home, capsys, sent, monkeypatch):
    ssid = "-Guest"
    d = preview(capsys, "--security", "wpa3", ssid=ssid)
    nxt = d["next"].split("`")[1]
    argv = _command_args(nxt)
    assert argv[-2:] == ["--", ssid]
    parsed = cli.build_parser().parse_args(argv)
    assert (parsed.ssid, parsed.security, parsed.confirm) == (ssid, "wpa3", d["token"])
    # No terminal: the PASSWORD_REQUIRED fix's command parses too.
    monkeypatch.setattr(profiles.sys, "stdin", type("NoTty", (), {"isatty": lambda self: False})())
    code, obj, _ = run(capsys, *argv)
    assert code == 1 and obj["error"]["code"] == errors.PASSWORD_REQUIRED
    fix_cmd = obj["error"]["fix"].split("`")[1]
    words = shlex.split(fix_cmd)
    assert words[1:3] == ["--udid", UDID]
    parsed = cli.build_parser().parse_args(words[1:])
    assert (parsed.ssid, parsed.confirm) == (ssid, d["token"])
    # The user runs it in their own terminal: it sends.
    monkeypatch.setattr(profiles.sys, "stdin", _Tty())
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: SECRET)
    code, obj, _ = run(capsys, *words[1:])
    assert code == 0, obj
    assert plistlib.loads(sent[0])["PayloadContent"][0]["SSID_STR"] == ssid


def test_wifi_fake_keychain_never_reads_the_macs(home, capsys, sent, monkeypatch):
    """Under the fake phone, --password-from keychain reads the fixture's stand-in
    (synthetic values), never the Mac's keychain."""
    monkeypatch.setattr(profiles.subprocess, "run", lambda *a, **k: pytest.fail("real keychain"))
    monkeypatch.setattr(profiles.getpass, "getpass", lambda *a, **k: pytest.fail("prompted"))
    ssid = "Example Home"
    token = preview(capsys, "--password-from", "keychain", ssid=ssid)["token"]
    code, obj, out = run(
        capsys, "profiles", "wifi", ssid, "--password-from", "keychain", "--confirm", token
    )
    assert code == 0, obj
    pw = device.fake_keychain_password(ssid)
    assert pw and plistlib.loads(sent[0])["PayloadContent"][0]["Password"] == pw
    assert pw not in out and pw.encode() not in everything_on_disk(home)
    # An SSID the stand-in keychain does not hold: PASSWORD_REQUIRED, token kept.
    token = preview(capsys, "--password-from", "keychain")["token"]
    code, obj, _ = run(
        capsys, "profiles", "wifi", SSID, "--password-from", "keychain", "--confirm", token
    )
    assert code == 1 and obj["error"]["code"] == errors.PASSWORD_REQUIRED
    assert len(sent) == 1


def test_actions_peek_does_not_use_the_token(home, capsys):
    token = preview(capsys)["token"]
    fp = next(
        json.loads(p.read_text())["fingerprint"] for p in (home / UDID / "pending").glob("*.json")
    )
    key = f"wifi:{IDENT}"
    assert actions.peek(UDID, key, token, fp) is True
    assert actions.peek(UDID, key, token, fp) is True  # still there
    assert actions.peek(UDID, key, "0000000000", fp) is False
    assert actions.peek(UDID, key, token, "other") is False
    assert actions.peek(UDID, key, None, fp) is False


def test_wifi_already_installed_is_shown_and_bound(home, capsys, sent, terminal):
    token = preview(capsys)["token"]
    assert run(capsys, "profiles", "wifi", SSID, "--confirm", token)[0] == 0
    d = preview(capsys)
    assert d["profile"]["already_installed"] is True and "replaces" in d["effect"]
    assert d["profile"]["replaces"] == {"identifier": IDENT, "name": f"Wi-Fi: {SSID}"}
    assert f"'Wi-Fi: {SSID}'" in d["effect"] and "Warning" not in d["effect"]


def _with_profiles(tmp_path, extra: dict[str, dict]) -> Path:
    """A fixture variant whose profiles.plist adds ``extra`` (identifier -> metadata)."""
    d = variant(tmp_path)
    with (MAIN / "profiles.plist").open("rb") as f:
        reply = plistlib.load(f)
    reply["OrderedIdentifiers"] += list(extra)
    reply["ProfileMetadata"].update(extra)
    reply["ProfileManifest"].update({k: {"IsActive": True} for k in extra})
    with (d / "profiles.plist").open("wb") as f:
        plistlib.dump(reply, f)
    return d


def test_wifi_preview_warns_when_the_replaced_profile_is_another_network(
    home, capsys, monkeypatch, tmp_path
):
    meta = {"PayloadDisplayName": "Wi-Fi: Office", "PayloadUUID": "U", "PayloadVersion": 1}
    monkeypatch.setenv(device.FAKE_ENV, str(_with_profiles(tmp_path, {IDENT: meta})))
    d = preview(capsys)
    assert d["profile"]["replaces"]["name"] == "Wi-Fi: Office"
    assert "'Wi-Fi: Office'" in d["effect"] and "different network" in d["effect"]


def test_wifi_preview_names_an_older_profile_for_the_same_network(
    home, capsys, monkeypatch, tmp_path
):
    old = profiles.WIFI_PREFIX + "home-net"
    meta = {"PayloadDisplayName": f"Wi-Fi: {SSID}", "PayloadUUID": "U", "PayloadVersion": 1}
    monkeypatch.setenv(device.FAKE_ENV, str(_with_profiles(tmp_path, {old: meta})))
    d = preview(capsys)
    assert d["profile"]["already_installed"] is False
    assert d["profile"]["same_network_profiles"] == [old] and old in d["effect"]


def test_wifi_send_fails(home, capsys, sent, terminal, monkeypatch, tmp_path):
    monkeypatch.setenv(device.FAKE_ENV, str(variant(tmp_path, "WRITE_FAILS")))
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.WRITE_FAILED
    assert SECRET not in out
    assert [r["status"] for r in actions.read_log(UDID)] == ["writing", "failed"]


def test_wifi_phone_refusal_passes_through(home, capsys, terminal, monkeypatch):
    def refuse(self, payload):
        raise profiles.IphoneError(errors.PHONE_REFUSED, "The phone refused: bad", "Tell.")

    monkeypatch.setattr(device.FakeSession, "install_profile", refuse)
    token = preview(capsys)["token"]
    code, obj, out = run(capsys, "profiles", "wifi", SSID, "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.PHONE_REFUSED
    assert SECRET not in out


# --------------------------------------------------------------------------- remove


def test_remove_preview_then_confirm(home, capsys):
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.vpn.trust")
    assert code == 0, obj
    d = obj["data"]
    assert d["written"] is False
    assert d["profile"]["name"] == "Example VPN"
    assert "VPN" in d["effect"] and "Example VPN Root CA" in d["effect"]
    assert writes(home) == []
    code, obj, _ = run(
        capsys, "profiles", "remove", "com.example.vpn.trust", "--confirm", d["token"]
    )
    assert code == 0, obj
    assert obj["data"]["written"] is True and obj["data"]["verified"] is True
    assert writes(home)[-1]["op"] == "remove_profile"
    assert [r["status"] for r in actions.read_log(UDID)] == ["writing", "verified"]
    _, obj, _ = run(capsys, "profiles", "list")
    assert "com.example.vpn.trust" not in {r["identifier"] for r in obj["data"]["profiles"]}


def test_remove_refusals(home, capsys):
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.nothing")
    assert code == 1 and obj["error"]["code"] == errors.NOT_FOUND
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.corp.policy")
    assert code == 1 and obj["error"]["code"] == errors.NOT_REMOVABLE
    assert writes(home) == []


def test_remove_refuses_a_profile_whose_contents_are_unreported(home, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(UNREPORTED))
    _, obj, _ = run(capsys, "profiles", "list")
    rows = {r["identifier"]: r for r in obj["data"]["profiles"]}
    assert "com.example.mdm" in obj["data"]["unreported"]
    assert "will not remove" in obj["data"]["unreported_note"]
    mdm = rows["com.example.mdm"]
    assert mdm["payloads"] is None and mdm["removable"] is False
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.mdm")
    assert code == 1 and obj["error"]["code"] == errors.NOT_REMOVABLE
    assert "did not say" in obj["error"]["message"]
    assert "Settings > General > VPN & Device Management" in obj["error"]["fix"]
    assert writes(home) == []
    # The helpers' own Wi-Fi profile is still removable without reported contents.
    mine = profiles.wifi_identifier("Example Cafe")
    assert rows[mine]["made_by_helpers"] is True and rows[mine]["removable"] is True
    t = run(capsys, "profiles", "remove", mine)[1]["data"]["token"]
    code, obj, _ = run(capsys, "profiles", "remove", mine, "--confirm", t)
    assert code == 0 and obj["data"]["verified"] is True


def test_remove_needs_a_token_and_is_bound_to_the_profile(home, capsys):
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.guest-wifi", "--confirm", "x")
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    t = run(capsys, "profiles", "remove", "com.example.guest-wifi")[1]["data"]["token"]
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.vpn.trust", "--confirm", t)
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert writes(home) == []


def test_remove_refusal_on_confirm_discards_the_token(home, capsys, monkeypatch):
    t = run(capsys, "profiles", "remove", "com.example.guest-wifi")[1]["data"]["token"]
    assert run(capsys, "profiles", "remove", "com.example.guest-wifi", "--confirm", t)[0] == 0
    # Gone now: a second confirm is NOT_FOUND, not a second write.
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.guest-wifi", "--confirm", t)
    assert code == 1 and obj["error"]["code"] == errors.NOT_FOUND
    assert [w["op"] for w in writes(home)] == ["remove_profile"]


def test_remove_ignored_by_the_phone_differs(home, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv(device.FAKE_ENV, str(variant(tmp_path, "WRITE_IGNORED")))
    t = run(capsys, "profiles", "remove", "com.example.guest-wifi")[1]["data"]["token"]
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.guest-wifi", "--confirm", t)
    assert code == 0 and obj["data"]["verified"] is False
    assert actions.read_log(UDID)[-1]["status"] == "differs"


def test_remove_phone_refusal(home, capsys, monkeypatch):
    def refuse(self, ident):
        raise profiles.IphoneError(errors.PHONE_REFUSED, "refused", "Tell.")

    monkeypatch.setattr(device.FakeSession, "remove_profile", refuse)
    t = run(capsys, "profiles", "remove", "com.example.guest-wifi")[1]["data"]["token"]
    code, obj, _ = run(capsys, "profiles", "remove", "com.example.guest-wifi", "--confirm", t)
    assert code == 1 and obj["error"]["code"] == errors.PHONE_REFUSED
    assert actions.read_log(UDID)[-1]["status"] == "failed"
