"""The device layer: the fake phone's profiles, backup, crash reports, syslog and
files, the shapes the real session returns, the ``Session`` protocol both sessions
follow, and how library errors map to the contract's codes.

Nothing here reaches a real phone: the fake backend is used throughout, and the real
session's helpers are exercised with stand-in AFC objects.
"""

from __future__ import annotations

import asyncio
import errno
import json
import plistlib
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import MAIN, UDID, variant, writes
from iphonectl import device, errors, store
from iphonectl.device import FakeBackend, RealSession
from iphonectl.errors import IphoneError

SECRET = "correct-horse-battery-staple"
ENTRY_KEYS = {"name", "path", "type", "size", "mtime"}


@pytest.fixture
def home(fake_phone):
    return fake_phone(MAIN)


def session(root: Path = MAIN) -> device.FakeSession:
    b = FakeBackend(root)
    return b.connect(b.list_devices()[0])


def state_text(home: Path) -> str:
    p = home / ".fake-device" / UDID / "state.json"
    return p.read_text() if p.is_file() else ""


def wifi_payload(ident: str = "local.iphone-config.wifi.home", password: str = SECRET) -> bytes:
    return plistlib.dumps(
        {
            "PayloadType": "Configuration",
            "PayloadIdentifier": ident,
            "PayloadDisplayName": "Wi-Fi: Home",
            "PayloadOrganization": "iphone-config",
            "PayloadUUID": "00000000-0000-0000-0000-0000000000AA",
            "PayloadVersion": 1,
            "PayloadContent": [
                {
                    "PayloadType": "com.apple.wifi.managed",
                    "PayloadIdentifier": ident + ".wifi",
                    "PayloadDisplayName": "Wi-Fi",
                    "PayloadUUID": "00000000-0000-0000-0000-0000000000AB",
                    "PayloadVersion": 1,
                    "SSID_STR": "Home",
                    "EncryptionType": "WPA2",
                    "Password": password,
                }
            ],
        }
    )


# --------------------------------------------------------------------------- protocol


def _session_methods() -> list[str]:
    """Every public method of the Session protocol (29 today), read from the class."""
    return [n for n, v in device.Session.__dict__.items() if callable(v) and not n.startswith("_")]


def test_the_protocol_lists_every_method():
    names = _session_methods()
    assert len(names) >= 29
    assert {"set_icon_state", "make_backup", "mac_free_bytes", "close"} <= set(names)


@pytest.mark.parametrize("name", _session_methods())
def test_both_sessions_match_the_protocol(name):
    """RealSession and FakeSession define each Session method with the same parameter
    names as the protocol: the only check RealSession gets without a phone."""
    import inspect

    want = list(inspect.signature(getattr(device.Session, name)).parameters)
    for cls in (RealSession, device.FakeSession):
        assert name in cls.__dict__, f"{cls.__name__} does not define {name}"
        got = list(inspect.signature(getattr(cls, name)).parameters)
        assert got == want, f"{cls.__name__}.{name}{got} differs from Session.{name}{want}"


def test_app_list_exposes_file_sharing_and_executable(home):
    apps = session().apps()
    sharing = sorted(k for k, v in apps.items() if v.get("UIFileSharingEnabled"))
    assert sharing == ["com.example.app004", "com.example.app009"]
    assert apps["com.example.app007"]["CFBundleExecutable"] == "App007"
    assert "UIFileSharingEnabled" in device.APP_ATTRIBUTES
    slim = device.slim_app({"CFBundleIdentifier": "x", "UIFileSharingEnabled": True, "Junk": 1})
    assert slim == {"CFBundleIdentifier": "x", "UIFileSharingEnabled": True}


# --------------------------------------------------------------------------- paths


@pytest.mark.parametrize(
    ("given", "want"),
    [
        (None, ""),
        ("", ""),
        ("/", ""),
        ("Exports", "Exports"),
        ("/Exports//Old/", "Exports/Old"),
        ("./Report 2026.pdf", "Report 2026.pdf"),
    ],
)
def test_check_phone_path_normalises(given, want):
    assert device.check_phone_path(given) == want


@pytest.mark.parametrize("bad", ["..", "../escape", "Exports/../../x", "a\0b", 5])
def test_check_phone_path_refuses(bad):
    with pytest.raises(IphoneError) as e:
        device.check_phone_path(bad)
    assert e.value.code == errors.BAD_INPUT


def test_mac_time_to_datetime():
    assert device.mac_time_to_datetime(0) == datetime(2001, 1, 1, tzinfo=UTC)
    assert device.mac_time_to_datetime(86400.0) == datetime(2001, 1, 2, tzinfo=UTC)
    assert device.mac_time_to_datetime(None) is None
    assert device.mac_time_to_datetime(True) is None
    naive = datetime(2026, 1, 1)
    assert device.mac_time_to_datetime(naive) == naive.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- profiles


def test_profiles_shape(home):
    p = session().profiles()
    assert p["Status"] == "Acknowledged"
    ids = p["OrderedIdentifiers"]
    assert ids == ["com.example.guest-wifi", "com.example.corp.policy", "com.example.vpn.trust"]
    assert set(p["ProfileManifest"]) == set(ids) == set(p["ProfileMetadata"])
    meta = p["ProfileMetadata"]
    assert meta["com.example.corp.policy"]["PayloadRemovalDisallowed"] is True
    assert "PayloadRemovalDisallowed" not in meta["com.example.guest-wifi"]
    types = [c["PayloadType"] for c in meta["com.example.vpn.trust"]["PayloadContent"]]
    assert "com.apple.security.root" in types
    for m in meta.values():
        assert {
            "PayloadDisplayName",
            "PayloadOrganization",
            "PayloadUUID",
            "PayloadVersion",
        } <= set(m)


def test_install_profile_keeps_metadata_never_the_password(home):
    s = session()
    s.install_profile(wifi_payload())
    p = session().profiles()  # a new session reads it back
    ident = "local.iphone-config.wifi.home"
    assert ident in p["OrderedIdentifiers"] and ident in p["ProfileManifest"]
    meta = p["ProfileMetadata"][ident]
    assert meta["PayloadDisplayName"] == "Wi-Fi: Home"
    assert meta["PayloadContent"] == [
        {
            "PayloadType": "com.apple.wifi.managed",
            "PayloadDisplayName": "Wi-Fi",
            "PayloadIdentifier": ident + ".wifi",
        }
    ]
    assert writes(home) == [
        {"op": "install_profile", "identifier": ident, "types": ["com.apple.wifi.managed"]}
    ]
    assert s.writes == [("install_profile", ident)]
    on_disk = b"".join(f.read_bytes() for f in home.rglob("*") if f.is_file())
    assert SECRET.encode() not in on_disk
    assert SECRET not in json.dumps(p)


def test_install_profile_refuses_a_non_profile(home):
    for bad in (b"not a plist", plistlib.dumps({"PayloadType": "Other"}), "text"):
        with pytest.raises(IphoneError) as e:
            session().install_profile(bad)
        assert e.value.code == errors.INTERNAL
    assert writes(home) == []


def test_remove_profile(home):
    session().remove_profile("com.example.guest-wifi")
    assert "com.example.guest-wifi" not in session().profiles()["ProfileMetadata"]
    assert writes(home) == [{"op": "remove_profile", "identifier": "com.example.guest-wifi"}]
    assert "com.example.guest-wifi" in json.loads(state_text(home))["profiles_removed"]


def test_remove_installed_profile_then_reinstall(home):
    ident = "local.iphone-config.wifi.home"
    session().install_profile(wifi_payload())
    session().remove_profile(ident)
    assert ident not in session().profiles()["ProfileMetadata"]
    session().install_profile(wifi_payload())
    assert ident in session().profiles()["ProfileMetadata"]


def test_remove_unknown_profile_is_a_logged_no_op(home):
    before = session().profiles()
    session().remove_profile("com.example.nope")
    assert session().profiles() == before
    assert writes(home) == [{"op": "remove_profile", "identifier": "com.example.nope"}]


def test_remove_disallowed_profile_is_refused(home):
    with pytest.raises(IphoneError) as e:
        session().remove_profile("com.example.corp.policy")
    assert e.value.code == errors.PHONE_REFUSED and e.value.fix
    assert "com.example.corp.policy" in session().profiles()["ProfileMetadata"]


def test_profile_writes_honour_markers(home, tmp_path):
    fails = variant(tmp_path, "WRITE_FAILS")
    with pytest.raises(IphoneError) as e:
        session(fails).install_profile(wifi_payload())
    assert e.value.code == errors.CONNECTION_FAILED
    with pytest.raises(IphoneError):
        session(fails).remove_profile("com.example.guest-wifi")
    assert writes(home) == []

    ignored = variant(tmp_path, "WRITE_IGNORED")
    session(ignored).install_profile(wifi_payload())
    session(ignored).remove_profile("com.example.guest-wifi")
    p = session(ignored).profiles()["ProfileMetadata"]
    assert "local.iphone-config.wifi.home" not in p and "com.example.guest-wifi" in p
    assert [w["op"] for w in writes(home)] == ["install_profile", "remove_profile"]


def test_profile_refusal_message_has_only_the_phone_reasons():
    from pymobiledevice3.exceptions import ProfileError

    reply = {
        "Status": "Error",
        "ErrorChain": [
            {"ErrorDomain": "MCInstallationErrorDomain", "LocalizedDescription": "Bad profile."}
        ],
    }
    e = device._map_exception(ProfileError(f"The device rejected the profile request: {reply}"))
    assert e.code == errors.PHONE_REFUSED
    assert e.message == "The phone refused the profile request: Bad profile."


def test_profile_refusal_keeps_a_reason_with_an_apostrophe():
    from pymobiledevice3.exceptions import ProfileError

    reply = {
        "Status": "Error",
        "ErrorChain": [
            {
                "ErrorDomain": "MCProfileErrorDomain",
                "ErrorCode": 1009,
                "LocalizedDescription": "The profile can't be removed because it is locked.",
            },
            {"LocalizedDescription": 'It says "managed" and can\'t change.'},
            {"LocalizedDescription": "The profile can't be removed because it is locked."},
        ],
    }
    e = device._map_exception(ProfileError(f"The device rejected the profile request: {reply}"))
    assert e.code == errors.PHONE_REFUSED
    assert e.message == (
        "The phone refused the profile request: The profile can't be removed because it is "
        'locked.; It says "managed" and can\'t change.'
    )


def test_profile_refusal_never_echoes_the_request():
    from pymobiledevice3.exceptions import ProfileError

    e = device._map_exception(
        ProfileError(f"The device rejected the profile request: {{'Password': '{SECRET}'}}")
    )
    assert e.message == "The phone refused the profile request: no reason given"


# --------------------------------------------------------------------------- Mac errors


@pytest.mark.parametrize(
    "exc, code",
    [
        (OSError(errno.ENOSPC, "No space left on device"), errors.NO_SPACE),
        (OSError(errno.ENOSPC, "No space left on device", "/b/x"), errors.NO_SPACE),
        (OSError(errno.EDQUOT, "Disc quota exceeded", "/b/x"), errors.NO_SPACE),
        (PermissionError(errno.EACCES, "Permission denied", "/b/x"), errors.STORE_UNWRITABLE),
        (PermissionError(errno.EPERM, "Operation not permitted", "/b/x"), errors.STORE_UNWRITABLE),
        (OSError(errno.EROFS, "Read-only file system"), errors.STORE_UNWRITABLE),
        # Not the Mac's disk: still a lost connection.
        (PermissionError(errno.EACCES, "Permission denied"), errors.CONNECTION_FAILED),
        (ConnectionResetError(errno.ECONNRESET, "reset"), errors.CONNECTION_FAILED),
        (BrokenPipeError(errno.EPIPE, "pipe"), errors.CONNECTION_FAILED),
        (TimeoutError(), errors.CONNECTION_FAILED),
        (OSError(errno.EIO, "I/O error"), errors.CONNECTION_FAILED),
    ],
)
def test_mac_file_errors_are_not_reported_as_a_lost_cable(exc, code):
    e = device._map_exception(exc)
    assert e.code == code and e.fix
    if code != errors.CONNECTION_FAILED:
        assert "cable" not in e.message + e.fix
        assert ("/b/x" in e.message) == bool(exc.filename)


def test_real_make_backup_maps_an_unwritable_destination(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    real = RealSession.__new__(RealSession)
    real.ref = device.DeviceRef(UDID, "", "", "", "", ["USB"])
    real._ld = lambda: pytest.fail("must not reach the phone")
    try:
        with pytest.raises(IphoneError) as e:
            real.make_backup(ro / "sub", full=True)
    finally:
        ro.chmod(0o755)
    assert e.value.code == errors.STORE_UNWRITABLE


# --------------------------------------------------------------------------- Mac free space


def test_fake_mac_free_bytes_is_deterministic(home, monkeypatch, tmp_path):
    monkeypatch.delenv(device.FAKE_FREE_ENV, raising=False)
    assert session().mac_free_bytes(tmp_path / "nope" / "deeper") == device.FAKE_FREE_DEFAULT
    monkeypatch.setenv(device.FAKE_FREE_ENV, "40")
    assert session().mac_free_bytes(tmp_path) == 40 * 10**9
    monkeypatch.setenv(device.FAKE_FREE_ENV, "0.5")
    assert session().mac_free_bytes(tmp_path) == 500_000_000


def test_fake_mac_free_bytes_from_the_fixture(home, monkeypatch, tmp_path):
    monkeypatch.delenv(device.FAKE_FREE_ENV, raising=False)
    fx = variant(tmp_path)
    (fx / "mac.plist").write_bytes(plistlib.dumps({"FreeBytes": 12_000_000_000}))
    assert session(fx).mac_free_bytes(tmp_path) == 12_000_000_000
    monkeypatch.setenv(device.FAKE_FREE_ENV, "3")  # the environment wins
    assert session(fx).mac_free_bytes(tmp_path) == 3 * 10**9


@pytest.mark.parametrize("bad", ["lots", "-1", "nan", "inf"])
def test_fake_mac_free_bytes_refuses_a_bad_setting(home, monkeypatch, tmp_path, bad):
    monkeypatch.setenv(device.FAKE_FREE_ENV, bad)
    with pytest.raises(IphoneError) as e:
        session().mac_free_bytes(tmp_path)
    assert e.value.code == errors.BAD_INPUT


def test_real_mac_free_bytes_measures_the_nearest_existing_folder(tmp_path):
    real = RealSession.__new__(RealSession)
    want = shutil.disk_usage(tmp_path).free
    got = real.mac_free_bytes(tmp_path / "not" / "yet" / "made")
    assert abs(got - want) < 10**9
    assert not (tmp_path / "not").exists()


# --------------------------------------------------------------------------- backup


def test_backup_info(home):
    info = session().backup_info()
    assert info["WillEncrypt"] is False and info["CloudBackupEnabled"] is True
    cloud = device.mac_time_to_datetime(info["LastCloudBackupDate"])
    assert cloud == datetime(2026, 11, 30, 2, 15, tzinfo=UTC)
    assert device.mac_time_to_datetime(info["LastiTunesBackupDate"]).year == 2026


def test_make_backup_writes_a_finished_synthetic_backup(home):
    dest = store.backups_dir(UDID)
    seen: list[float] = []
    out = session().make_backup(dest, True, seen.append)
    assert out == dest / UDID
    assert seen == [0.0, 50.0, 100.0]
    status = plistlib.loads((out / "Status.plist").read_bytes())
    assert status["SnapshotState"] == "finished" and status["IsFullBackup"] is True
    info = plistlib.loads((out / "Info.plist").read_bytes())
    assert info["Unique Identifier"] == UDID
    con = sqlite3.connect(out / "Manifest.db")
    try:
        assert con.execute("SELECT count(*) FROM Files").fetchone()[0] == 2
    finally:
        con.close()
    assert (out / "Manifest.plist").is_file()
    assert writes(home) == [{"op": "make_backup", "full": True, "directory": str(dest)}]
    last = device.mac_time_to_datetime(session().backup_info()["LastiTunesBackupDate"])
    assert abs((datetime.now(UTC) - last).total_seconds()) < 60


def test_make_backup_without_progress(home):
    out = session().make_backup(store.backups_dir(UDID), False)
    assert plistlib.loads((out / "Status.plist").read_bytes())["IsFullBackup"] is False


def test_make_backup_markers(home, tmp_path):
    dest = tmp_path / "dest"
    with pytest.raises(IphoneError) as e:
        session(variant(tmp_path, "WRITE_FAILS")).make_backup(dest, True)
    assert e.value.code == errors.CONNECTION_FAILED
    assert not dest.exists()

    nospace = variant(tmp_path, "BACKUP_NO_SPACE")
    with pytest.raises(IphoneError) as e:
        session(nospace).make_backup(dest, True)
    assert e.value.code == errors.NO_SPACE

    ignored = variant(tmp_path, "WRITE_IGNORED")
    seen: list[float] = []
    out = session(ignored).make_backup(dest, True, seen.append)
    assert seen[-1] < 100
    assert plistlib.loads((out / "Status.plist").read_bytes())["SnapshotState"] != "finished"
    assert not (out / "Manifest.db").exists()
    assert "last_backup" not in state_text(home)


# --------------------------------------------------------------------------- crash reports


def test_crash_reports_shape(home):
    rows = session().crash_reports()
    assert rows and all(set(r) == ENTRY_KEYS for r in rows)
    assert [r["path"] for r in rows] == sorted(r["path"] for r in rows)
    paths = {r["path"] for r in rows}
    assert "App007-2026-11-30-101500.ips" in paths
    assert "App007.cpu_resource-2026-11-29-080000.ips" in paths
    assert "Retired/App012-2026-09-01-120000.ips" in paths
    r = next(r for r in rows if r["path"].startswith("Retired/"))
    assert r["name"] == "App012-2026-09-01-120000.ips" and r["type"] == "file"
    assert r["size"] > 0 and isinstance(r["mtime"], float)


def test_crash_reports_headers_on_request(home):
    want = {"App007-2026-11-30-101500.ips", "SomeDaemon-2026-11-26-070000.000.ips", "x"}
    rows = session().crash_reports(want_header=lambda e: e["path"] in want, max_headers=10)
    got = {r["path"]: r for r in rows}
    first = json.loads(got["App007-2026-11-30-101500.ips"]["header"])
    assert first["bug_type"] == "309" and first["name"] == "App007"
    assert json.loads(got["SomeDaemon-2026-11-26-070000.000.ips"]["header"])["bug_type"] == "313"
    # Only the asked-for entries carry a header; nothing else changes shape.
    others = [r for r in rows if r["path"] not in want]
    assert others and all(set(r) == ENTRY_KEYS for r in others)


def test_crash_reports_header_bound_newest_first(home):
    rows = session().crash_reports(want_header=lambda e: True, max_headers=2)
    read = sorted((r for r in rows if "header" in r), key=lambda r: -r["mtime"])
    skipped = [r for r in rows if r.get("header_skipped")]
    assert len(read) == 2 and len(skipped) == len(rows) - 2
    assert max(r["mtime"] for r in skipped) <= min(r["mtime"] for r in read)


@pytest.mark.parametrize(
    ("data", "want"),
    [
        (b'{"bug_type":"309"}\nbody', '{"bug_type":"309"}'),
        (b'{"bug_type":"309"}', '{"bug_type":"309"}'),  # a one-line file
        (b"", ""),
        (b"x" * (device.HEADER_READ_BYTES + 10), None),  # no line end within the bound
        (b"x" * device.HEADER_READ_BYTES, None),
        (b"\xff\xfe\n", "\ufffd\ufffd"),
    ],
)
def test_header_line(data, want):
    assert device.header_line(data) == want


def test_read_crash_report(home):
    s = session()
    data = s.read_crash_report("App007-2026-11-30-101500.ips")
    assert json.loads(data.splitlines()[0])["app_name"] == "App007"
    assert s.read_crash_report("/Retired/App012-2026-09-01-120000.ips")
    with pytest.raises(IphoneError) as e:
        s.read_crash_report("nope.ips")
    assert e.value.code == errors.NOT_FOUND
    with pytest.raises(IphoneError) as e:
        s.read_crash_report("../etc/passwd")
    assert e.value.code == errors.BAD_INPUT


# --------------------------------------------------------------------------- syslog


def _collect(s, seconds=5, stop_after=None):
    got: list[str] = []

    def on_message(m: str) -> bool:
        got.append(m)
        return stop_after is None or len(got) < stop_after

    return got, s.syslog(seconds, on_message)


def test_syslog(home):
    lines, res = _collect(session())
    assert res == {"ended": "time", "messages": 13, "error": None}
    assert len(lines) == 13 and all(isinstance(x, str) and x for x in lines)
    assert any("App007[412]" in x for x in lines)
    short, res = _collect(session(), stop_after=3)
    assert short == lines[:3] and res["ended"] == "stopped" and res["messages"] == 3


def test_syslog_items_are_messages_like_the_relay(home):
    """The relay sends one item per message, newlines inside; so does the fake."""
    lines, _ = _collect(session())
    multi = [x for x in lines if "\n" in x]
    assert len(multi) == 3 and all(x.count("\n") == 3 for x in multi)
    assert multi[1].startswith("Nov 30 ") and "queue_depth" in multi[1]
    assert "\n".join(lines) + "\n" == (MAIN / "syslog.txt").read_text()


def test_syslog_clock_is_the_fixture_clock(home):
    c = session().clock()
    assert set(c) == {"TimeIntervalSince1970", "TimeZoneOffsetFromUTC", "TimeZone"}
    assert c["TimeZoneOffsetFromUTC"] == -18000


def _dropping(tmp_path, n: int) -> device.FakeSession:
    d = variant(tmp_path, device.FAKE_SYSLOG_DROP)
    (d / device.FAKE_SYSLOG_DROP).write_text(str(n))
    return device.FakeSession(session().ref, d)


def test_syslog_drop_after_some_messages_keeps_them(home, tmp_path):
    lines, res = _collect(_dropping(tmp_path, 4))
    assert len(lines) == 4 and res["ended"] == "disconnected" and res["error"]


def test_syslog_drop_before_any_message_is_an_error(home, tmp_path):
    with pytest.raises(IphoneError) as e:
        _collect(_dropping(tmp_path, 0))
    assert e.value.code == errors.CONNECTION_FAILED


class _Relay:
    """Stands in for SyslogService: yields ``items``, then raises ``then`` or waits."""

    def __init__(self, items, then=None):
        self.items, self.then = items, then

    def __call__(self, ld):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def watch(self):
        for it in self.items:
            yield it
        if self.then is not None:
            raise self.then
        await asyncio.sleep(3600)


def _real_with_relay(monkeypatch, relay) -> RealSession:
    import pymobiledevice3.services.syslog as sl

    monkeypatch.setattr(sl, "SyslogService", relay)
    real = RealSession(device.DeviceRef(UDID, "", "", "", "", ["USB"]))
    real._ld = lambda: object()
    return real


def test_real_syslog_streams_until_time(monkeypatch):
    real = _real_with_relay(monkeypatch, _Relay(["a", b"b\xff", "c"]))
    got, res = _collect(real, seconds=0.05)
    assert got == ["a", "b\ufffd", "c"] and res["ended"] == "time"


def test_real_syslog_caller_stops_it(monkeypatch):
    real = _real_with_relay(monkeypatch, _Relay(["a", "b", "c"]))
    got, res = _collect(real, seconds=5, stop_after=2)
    assert got == ["a", "b"] and res == {"ended": "stopped", "messages": 2, "error": None}


def test_real_syslog_disconnect_keeps_what_came(monkeypatch):
    from pymobiledevice3.exceptions import ConnectionTerminatedError

    real = _real_with_relay(monkeypatch, _Relay(["a", "b"], ConnectionTerminatedError()))
    got, res = _collect(real, seconds=5)
    assert got == ["a", "b"] and res["ended"] == "disconnected" and res["error"]


def test_real_syslog_disconnect_before_anything_is_an_error(monkeypatch):
    from pymobiledevice3.exceptions import ConnectionTerminatedError

    real = _real_with_relay(monkeypatch, _Relay([], ConnectionTerminatedError()))
    with pytest.raises(IphoneError) as e:
        _collect(real, seconds=5)
    assert e.value.code == errors.CONNECTION_FAILED


def test_real_clock_reads_only_lockdown_values():
    class Ld:
        async def get_value(self, domain=None, key=None):
            assert domain is None
            if key == "TimeZone":
                raise KeyError(key)  # a key this iOS does not give
            return {"TimeIntervalSince1970": 1.5e9, "TimeZoneOffsetFromUTC": 3600.0}[key]

    real = RealSession(device.DeviceRef(UDID, "", "", "", "", ["USB"]))
    real._ld = lambda: Ld()
    assert real.clock() == {"TimeIntervalSince1970": 1.5e9, "TimeZoneOffsetFromUTC": 3600.0}


@pytest.mark.parametrize("seconds", [0, -1, 5000])
def test_syslog_limits(home, seconds):
    with pytest.raises(IphoneError) as e:
        session().syslog(seconds, lambda m: True)
    assert e.value.code == errors.BAD_INPUT


@pytest.mark.parametrize("max_bytes", [0, -1, 1.5])
def test_syslog_size_limit_checked(max_bytes):
    with pytest.raises(IphoneError) as e:
        device.check_syslog_limits(30, max_bytes)
    assert e.value.code == errors.BAD_INPUT


# --------------------------------------------------------------------------- files


def test_documents_root(home):
    d = session().documents("com.example.app004")
    assert d["path"] == "" and d["type"] == "dir"
    names = [e["name"] for e in d["entries"]]
    assert names == sorted(names)
    assert set(names) == {"Report 2026.pdf", "notes.txt", "Exports", "../escape"}
    for e in d["entries"]:
        assert set(e) == ENTRY_KEYS
    exports = next(e for e in d["entries"] if e["name"] == "Exports")
    assert exports["type"] == "dir" and exports["size"] == 0 and exports["path"] == "Exports"


def test_documents_subfolder_and_file(home):
    s = session()
    sub = s.documents("com.example.app004", "Exports")
    assert {e["path"]: e["type"] for e in sub["entries"]} == {
        "Exports/data.csv": "file",
        "Exports/Old": "dir",
    }
    f = s.documents("com.example.app004", "/Exports/data.csv")
    assert f["type"] == "file" and f["entries"] == [] and f["size"] == len(b"a,b\n1,2\n")
    assert s.read_document("com.example.app004", "Exports/Old/archive.txt") == b"old\n"
    assert s.read_document("com.example.app004", "Report 2026.pdf").startswith(b"%PDF")


def test_documents_refusals(home):
    s = session()
    cases = [
        (lambda: s.documents("com.example.nope"), errors.NOT_FOUND),
        (lambda: s.documents("com.example.app001"), errors.SERVICE_UNAVAILABLE),
        (lambda: s.documents("com.example.app004", "Missing"), errors.NOT_FOUND),
        (lambda: s.documents("com.example.app004", "../escape"), errors.BAD_INPUT),
        (lambda: s.read_document("com.example.app004", "Exports"), errors.BAD_INPUT),
        (lambda: s.read_document("com.example.app004", ""), errors.BAD_INPUT),
        (lambda: s.read_document("com.example.app004", "../escape"), errors.BAD_INPUT),
    ]
    for call, code in cases:
        with pytest.raises(IphoneError) as e:
            call()
        assert e.value.code == code


def test_documents_of_an_app_with_nothing_shared(home):
    d = session().documents("com.example.app009")
    assert d["type"] == "dir" and d["entries"] == []


def test_media(home):
    s = session()
    root = s.media()
    assert {e["name"] for e in root["entries"]} == {"DCIM", "Downloads"}
    photos = s.media("DCIM/100APPLE")
    assert [e["name"] for e in photos["entries"]] == ["IMG_0001.JPG", "IMG_0002.HEIC"]
    assert s.read_media("DCIM/100APPLE/IMG_0001.JPG").startswith(b"\xff\xd8")
    with pytest.raises(IphoneError) as e:
        s.read_media("DCIM")
    assert e.value.code == errors.BAD_INPUT


# --------------------------------------------------------------------------- real shapes


class StandInAfc:
    """Answers stat and listdir like AfcService, from a tree (dict folder, bytes file)."""

    def __init__(self, tree: dict, root: str) -> None:
        self.tree, self.root = tree, root

    def _node(self, full: str):
        rel = full[len(self.root) :].strip("/") if full.startswith(self.root) else None
        node = self.tree
        parts = rel.split("/") if rel else []
        for i, part in enumerate(parts):
            rest = "/".join(parts[i:])
            if part not in node and rest in node:  # a name holding a slash, like ../escape
                return node[rest]
            node = node[part]
        return node

    async def stat(self, full: str) -> dict:
        node = self._node(full)
        when = datetime.fromtimestamp(device.FAKE_MTIME)
        if isinstance(node, dict):
            return {"st_ifmt": "S_IFDIR", "st_size": 64, "st_mtime": when}
        return {"st_ifmt": "S_IFREG", "st_size": len(node), "st_mtime": when}

    async def listdir(self, full: str) -> list[str]:
        return list(self._node(full))


class StandInCrashManager:
    """Stands in for CrashReportsManager: ``flush`` behaves as told, and the AFC side
    walks one folder."""

    def __init__(self, flush) -> None:
        self._flush = flush
        self.flushed = False
        self.afc = self
        tree = {"App007-2026-11-29.ips": b"{}", "Retired": {"old.ips": b"{}"}}
        self._inner = StandInAfc(tree, "/")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def flush(self) -> None:
        await self._flush()
        self.flushed = True

    async def walk(self, top: str):
        yield "/", ["Retired"], ["App007-2026-11-29.ips"]
        yield "/Retired", [], ["old.ips"]

    async def stat(self, full: str) -> dict:
        return await self._inner.stat(full)


async def _flush_ok() -> None:
    return None


async def _flush_fails() -> None:
    from pymobiledevice3.exceptions import ProtocolError

    raise ProtocolError("bad ack")


async def _flush_hangs() -> None:
    await asyncio.sleep(60)


@pytest.mark.parametrize("flush", [_flush_ok, _flush_fails, _flush_hangs])
def test_real_crash_listing_flushes_first_and_never_fails_for_it(monkeypatch, flush):
    from pymobiledevice3.services import crash_reports

    made: list[StandInCrashManager] = []

    def manager(ld):
        made.append(StandInCrashManager(flush))
        return made[-1]

    monkeypatch.setattr(crash_reports, "CrashReportsManager", manager)
    monkeypatch.setattr(device, "CRASH_FLUSH_SECONDS", 0.05)
    real = RealSession.__new__(RealSession)
    real._loop = asyncio.new_event_loop()
    real._ld = lambda: object()
    try:
        got = real.crash_reports()
    finally:
        real._loop.close()
    assert [e["path"] for e in got] == ["App007-2026-11-29.ips", "Retired/old.ips"]
    assert made[0].flushed is (flush is _flush_ok)


class StandInHeaderAfc:
    """The AFC side of a crash report manager for the header read. Records every call;
    a whole-file read fails the test."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.calls: list[tuple] = []
        self.open: dict[int, str] = {}

    async def walk(self, top: str):
        yield "/", [], sorted(self.files)

    async def stat(self, full: str) -> dict:
        name = full.lstrip("/")
        # The file time is the date in its name, so "newest first" is easy to read.
        when = datetime.strptime(name.split("-", 1)[1][:17], "%Y-%m-%d-%H%M%S")
        return {"st_ifmt": "S_IFREG", "st_size": len(self.files[name]), "st_mtime": when}

    async def fopen(self, full: str, mode: str = "r") -> int:
        self.calls.append(("fopen", full, mode))
        h = len(self.open) + 1
        self.open[h] = full
        return h

    async def fread(self, h: int, size: int) -> bytes:
        self.calls.append(("fread", h, size))
        return self.files[self.open[h].lstrip("/")][:size]

    async def fclose(self, h: int) -> None:
        self.calls.append(("fclose", h))
        del self.open[h]

    async def get_file_contents(self, full: str) -> bytes:
        raise AssertionError("the header read must not fetch a whole report")


class StandInHeaderManager:
    def __init__(self, afc: StandInHeaderAfc) -> None:
        self.afc = afc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def flush(self) -> None:
        return None


def _real_listing(monkeypatch, afc, **kw):
    from pymobiledevice3.services import crash_reports

    monkeypatch.setattr(crash_reports, "CrashReportsManager", lambda ld: StandInHeaderManager(afc))
    real = RealSession.__new__(RealSession)
    real._loop = asyncio.new_event_loop()
    real._ld = lambda: object()
    try:
        return real.crash_reports(**kw)
    finally:
        real._loop.close()


def test_real_header_read_is_a_bounded_read_only_partial_read(monkeypatch):
    big = b'{"bug_type":"309","name":"Big"}\n' + b"x" * 5_000_000
    files = {
        "A-2026-11-01-000000.ips": b'{"bug_type":"313"}\n{}',
        "Big-2026-11-02-000000.ips": big,
        "C-2026-11-03-000000.ips": b"not json at all",
        "Old-2026-10-01-000000.ips": b'{"bug_type":"309"}\n',
    }
    afc = StandInHeaderAfc(files)
    got = _real_listing(monkeypatch, afc, want_header=lambda e: True, max_headers=3)
    rows = {e["path"]: e for e in got}
    assert rows["Big-2026-11-02-000000.ips"]["header"] == '{"bug_type":"309","name":"Big"}'
    assert rows["A-2026-11-01-000000.ips"]["header"] == '{"bug_type":"313"}'
    assert rows["C-2026-11-03-000000.ips"]["header"] == "not json at all"
    # The oldest of four is past the bound: no read, marked.
    assert rows["Old-2026-10-01-000000.ips"].get("header_skipped") is True
    assert "header" not in rows["Old-2026-10-01-000000.ips"]
    opens = [c for c in afc.calls if c[0] == "fopen"]
    reads = [c for c in afc.calls if c[0] == "fread"]
    assert len(opens) == 3 and all(c[2] == "r" for c in opens)
    assert all(c[2] <= device.HEADER_READ_BYTES for c in reads)
    assert sum(c[0] == "fclose" for c in afc.calls) == 3 and not afc.open


def test_real_listing_without_want_reads_no_file(monkeypatch):
    afc = StandInHeaderAfc({"A-2026-11-01-000000.ips": b'{"bug_type":"309"}\n'})
    got = _real_listing(monkeypatch, afc)
    assert [e["path"] for e in got] == ["A-2026-11-01-000000.ips"] and afc.calls == []
    assert set(got[0]) == ENTRY_KEYS


def test_real_header_read_survives_a_vanished_report(monkeypatch):
    from pymobiledevice3.exceptions import AfcFileNotFoundError

    class Vanishing(StandInHeaderAfc):
        async def fopen(self, full, mode="r"):
            raise AfcFileNotFoundError("gone", 8, full)

    afc = Vanishing({"A-2026-11-01-000000.ips": b"{}"})
    got = _real_listing(monkeypatch, afc, want_header=lambda e: True, max_headers=5)
    assert got[0]["header"] is None


@pytest.mark.parametrize("rel", ["", "Exports", "Exports/data.csv"])
def test_real_listing_matches_the_fake(home, rel):
    tree = plistlib.loads((MAIN / "documents.plist").read_bytes())["com.example.app004"]
    real = RealSession.__new__(RealSession)
    got = asyncio.run(real._afc_listing(StandInAfc(tree, "/Documents"), "/Documents", rel))
    want = session().documents("com.example.app004", rel)
    assert got == want


def test_real_errors_map_to_contract_codes():
    from pymobiledevice3 import exceptions as x

    cases = [
        (x.AfcFileNotFoundError("gone", 8, "/a"), errors.NOT_FOUND),
        (x.AfcException("not a file", 7, "/a"), errors.BAD_INPUT),
        (x.AfcException("denied", 10, "/a"), errors.SERVICE_UNAVAILABLE),
        (x.AppNotInstalledError("no app"), errors.NOT_FOUND),
        (x.NotEnoughDiskSpaceError("full"), errors.NO_SPACE),
    ]
    for exc, code in cases:
        e = device._map_exception(exc)
        assert e.code == code and e.fix, (exc, e.code)


def _lockdown_error(cls):
    return cls("", "00000000-0000000000000000", "27.2")


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda x: _lockdown_error(x.PasscodeRequiredError), errors.LOCKED),
        (lambda x: x.PasswordRequiredError(), errors.LOCKED),
        (lambda x: _lockdown_error(x.SetProhibitedError), errors.PHONE_REFUSED),
        (lambda x: _lockdown_error(x.GetProhibitedError), errors.PHONE_REFUSED),
        (lambda x: _lockdown_error(x.MCProtectedError), errors.PHONE_REFUSED),
        (lambda x: x.IncorrectModeError(), errors.CONNECTION_FAILED),
        (lambda x: x.ConnectionTerminatedError(), errors.CONNECTION_FAILED),
        (lambda x: x.NotTrustedError(), errors.NOT_TRUSTED),
        (lambda x: _lockdown_error(x.InvalidServiceError), errors.SERVICE_UNAVAILABLE),
        (lambda x: RuntimeError("secret"), errors.INTERNAL),
    ],
)
def test_lockdown_refusals_map_with_a_fix(make, code):
    from pymobiledevice3 import exceptions as x

    e = device._map_exception(make(x))
    assert e.code == code and e.fix.strip()
    if code == errors.PHONE_REFUSED:
        assert "profile or restriction" in e.message
    if code == errors.CONNECTION_FAILED and "mode" in e.message:
        assert "recovery" in e.message


def test_unmapped_errors_show_their_text_unless_secret():
    def raised(text):
        try:
            raise RuntimeError(text)
        except RuntimeError as exc:
            return exc

    shown = device._map_exception(raised("secret"))
    assert shown.code == errors.INTERNAL and shown.fix == errors.BUG_FIX
    assert "RuntimeError" in shown.message and "secret" in shown.message
    assert "test_device.py" in shown.message  # where it was raised
    hidden = device._map_exception(raised("secret"), show_text=False)
    assert hidden.code == errors.INTERNAL and hidden.fix == errors.BUG_FIX
    assert "RuntimeError" in hidden.message and "secret" not in hidden.message


class _StandInSpringBoard:
    """Stands in for SpringBoardServicesService: icons by id, and a close count."""

    made = 0

    def __init__(self, ld, icons):
        type(self).made += 1
        self.icons = icons
        self.closed = 0

    async def get_icon_pngdata(self, bundle_id):
        value = self.icons[bundle_id]
        if isinstance(value, BaseException):
            raise value
        return value

    async def close(self):
        self.closed += 1


def _springboard_session(monkeypatch, icons):
    import pymobiledevice3.services.springboard as springboard

    _StandInSpringBoard.made = 0
    monkeypatch.setattr(
        springboard, "SpringBoardServicesService", lambda ld: _StandInSpringBoard(ld, icons)
    )
    s = RealSession(device.DeviceRef(UDID, "", "", "", "iPhone", ["USB"]))
    s._lockdown = None
    monkeypatch.setattr(s, "_ld", lambda: object())  # never opened
    return s


def test_icon_png_reuses_one_service_and_raises_on_a_lost_connection(monkeypatch):
    from pymobiledevice3 import exceptions as x

    icons = {
        "com.a": b"png",
        "com.none": None,  # the phone has no icon for it
        "com.odd": x.PyMobileDevice3Exception("odd reply"),
        "com.gone": x.ConnectionTerminatedError(),
    }
    s = _springboard_session(monkeypatch, icons)
    try:
        assert s.icon_png("com.a") == b"png"
        assert s.icon_png("com.none") is None
        assert s.icon_png("com.odd") is None  # a refusal for one app is a missing icon
        with pytest.raises(IphoneError) as e:
            s.icon_png("com.gone")
        assert e.value.code == errors.CONNECTION_FAILED
        assert _StandInSpringBoard.made == 1
        sb = s._sb
    finally:
        s.close()
    assert sb.closed == 1 and s._sb is None


def test_install_profile_never_shows_an_unexpected_error_text(monkeypatch):
    # The real session's install path, with a stand-in service: an unmapped library
    # error that quotes the payload must not reach the reply.
    import pymobiledevice3.services.mobile_config as mobile_config

    class Service:
        def __init__(self, ld):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def install_profile(self, payload):
            raise RuntimeError(f"bad payload {payload!r} {SECRET}")

    monkeypatch.setattr(mobile_config, "MobileConfigService", Service)
    s = RealSession(device.DeviceRef(UDID, "", "", "", "iPhone", ["USB"]))
    s._lockdown = object()  # never opened: the stand-in service does not use it
    payload = plistlib.dumps(
        {"PayloadType": "Configuration", "PayloadIdentifier": "com.example.x", "P": SECRET}
    )
    try:
        with pytest.raises(IphoneError) as e:
            s.install_profile(payload)
    finally:
        s._loop.close()
    assert e.value.code == errors.INTERNAL and e.value.fix
    assert SECRET not in e.value.message and "payload" not in e.value.message
