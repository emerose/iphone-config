"""Core: JSON output contract, device selection, fake backend, no personal data in the repo."""

from __future__ import annotations

import ast
import os
import plistlib
import re
import subprocess
from pathlib import Path

import pytest
from conftest import MAIN, assert_envelope, run_cli, variant
from iphonectl import device, errors
from iphonectl.device import DeviceRef, FakeBackend, select_device, slim_itunes_metadata
from iphonectl.errors import IphoneError

ROOT = Path(__file__).parent.parent


@pytest.fixture
def fake(fake_phone):
    fake_phone(MAIN)
    return MAIN


def ref(udid: str, *conns: str, cls: str = "iPhone") -> DeviceRef:
    return DeviceRef(udid, f"phone-{udid}", "iPhone99,1", "27.2", cls, list(conns))


# ---- device selection


def test_select_single_usb():
    assert select_device([ref("a", "USB", "Network")], None).udid == "a"


def test_select_none():
    with pytest.raises(IphoneError) as e:
        select_device([], None)
    assert e.value.code == errors.NO_DEVICE and e.value.fix


def test_select_wifi_only_is_no_device():
    with pytest.raises(IphoneError) as e:
        select_device([ref("a", "Network")], None)
    assert e.value.code == errors.NO_DEVICE
    assert "Wi-Fi" in e.value.message


def test_select_multiple_requires_udid():
    refs = [ref("a", "USB"), ref("b", "USB")]
    with pytest.raises(IphoneError) as e:
        select_device(refs, None)
    assert e.value.code == errors.MULTIPLE_DEVICES
    assert select_device(refs, "b").udid == "b"


def test_select_unknown_udid():
    with pytest.raises(IphoneError) as e:
        select_device([ref("a", "USB")], "zzz")
    assert e.value.code == errors.DEVICE_NOT_FOUND


def test_non_iphone_refused():
    class B:
        def list_devices(self):
            return [ref("a", "USB", cls="iPad")]

        def connect(self, r, transport="USB"):
            return device.FakeSession(r, MAIN, transport)

    with pytest.raises(IphoneError) as e:
        device.open_session(None, B())
    assert e.value.code == errors.NOT_IPHONE


def test_itunes_metadata_is_slimmed():
    blob = plistlib.dumps({"genre": "Travel", "genreId": 6003, "appleId": "x@y", "purchaseDate": 1})
    assert slim_itunes_metadata(blob) == {"genre": "Travel", "genreId": 6003}
    assert slim_itunes_metadata(b"not a plist") is None
    assert slim_itunes_metadata(None) is None


def test_fake_backend_locked(tmp_path):
    (tmp_path / "devices.plist").write_bytes(plistlib.dumps([ref("a", "USB").to_dict()]))
    (tmp_path / "LOCKED").touch()
    b = FakeBackend(tmp_path)
    with pytest.raises(IphoneError) as e:
        b.connect(b.list_devices()[0])
    assert e.value.code == errors.LOCKED


# ---- CLI contract


def test_doctor_on_fixture(fake, capsys):
    code, obj = run_cli(capsys, "doctor")
    assert code == 0 and obj["ok"] is True
    assert obj["data"]["device"]["device_class"] == "iPhone"
    assert obj["data"]["trusted"] is True


def test_info_on_fixture(fake, capsys):
    code, obj = run_cli(capsys, "info")
    assert code == 0
    d = obj["data"]
    assert d["ios"] and d["product_type"] == "iPhone99,1"
    assert d["storage"]["total_gb"] > 0


def test_bad_args_are_json(capsys):
    code, obj = run_cli(capsys, "no-such-command")
    assert code == 1 and obj["ok"] is False
    assert obj["error"]["code"] == errors.BAD_INPUT


def test_no_device_is_json(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(device.FAKE_ENV, str(tmp_path))  # empty dir: no devices
    code, obj = run_cli(capsys, "info")
    assert code == 1
    assert obj["error"]["code"] == errors.NO_DEVICE
    assert obj["error"]["fix"]


def test_unexpected_exception_is_json(monkeypatch, capsys, fake):
    import iphonectl.info as info

    def boom(args, ctx):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(info, "cmd_info", boom)
    code, obj = run_cli(capsys, "info")
    assert code == 1 and obj["error"]["code"] == errors.INTERNAL
    assert "RuntimeError" in obj["error"]["message"]
    assert "kaboom" not in obj["error"]["message"]


def test_unexpected_exception_never_prints_its_text(monkeypatch, capsys, fake):
    # A UnicodeDecodeError's str() names a byte and its position: for a password
    # that is part of the secret, so the last-resort handler prints only the type.
    import iphonectl.info as info

    def boom(args, ctx):
        b"secret-\xff-pass".decode("utf-8")

    monkeypatch.setattr(info, "cmd_info", boom)
    code, obj = run_cli(capsys, "info")
    msg = obj["error"]["message"]
    assert code == 1 and obj["error"]["code"] == errors.INTERNAL
    assert "UnicodeDecodeError" in msg
    assert "0xff" not in msg and "position" not in msg and "secret" not in msg


def _iphone_error_calls(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "IphoneError":
                yield node


def test_every_raise_site_gives_a_fix():
    """Each IphoneError(...) in the package and tools passes a fix, and none is an empty
    string literal (a fix built at run time is checked by cli.main's fallback)."""
    seen = 0
    for folder in (ROOT / "skill/iphone-config/scripts/iphonectl", ROOT / "tools"):
        for p in folder.rglob("*.py"):
            for call in _iphone_error_calls(p):
                seen += 1
                fix = [k.value for k in call.keywords if k.arg == "fix"] or call.args[2:3]
                where = f"{p.name}:{call.lineno}"
                assert fix, f"{where}: IphoneError without a fix"
                if isinstance(fix[0], ast.Constant):
                    assert str(fix[0].value).strip(), f"{where}: IphoneError with an empty fix"
    assert seen > 100  # the scan sees the real raise sites


def test_an_error_without_a_fix_still_gets_one(monkeypatch, capsys, fake):
    import iphonectl.info as info

    def boom(args, ctx):
        raise IphoneError(errors.BAD_INPUT, "Something.", " ")

    monkeypatch.setattr(info, "cmd_info", boom)
    code, obj = run_cli(capsys, "info")
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert obj["error"]["fix"] == errors.BUG_FIX


def test_ctrl_c_still_prints_one_json_object(monkeypatch, capsys, fake):
    import iphonectl.info as info

    def interrupted(args, ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(info, "cmd_info", interrupted)
    code, obj = run_cli(capsys, "info")
    assert code == 130 and obj["ok"] is False
    assert obj["error"]["code"] == errors.INTERRUPTED and obj["error"]["fix"]


def test_unused_top_below_one_has_a_fix(fake, capsys):
    code, obj = run_cli(capsys, "apps", "unused", "--top", "0")
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert obj["error"]["fix"].strip()


def test_doctor_lists_devices_once(fake, capsys, monkeypatch):
    calls = []
    real = FakeBackend.list_devices

    def counted(self):
        calls.append(1)
        return real(self)

    monkeypatch.setattr(FakeBackend, "list_devices", counted)
    code, obj = run_cli(capsys, "doctor")
    assert code == 0 and len(calls) == 1
    assert obj["data"]["devices_seen"] == 1
    assert obj["data"]["device"]["udid"] == "00000000-0000000000000000"


def test_doctor_warns_on_old_ios_wifi_and_another_library(fake, capsys, monkeypatch, tmp_path):
    """Each doctor warning, on a fixture variant: iOS older than the baseline, a phone also
    seen over Wi-Fi, and a library version other than the pinned one. (The Full Disk
    Access warning is not checked: doctor skips that probe on the fake phone.)"""
    from iphonectl import doctor

    v = variant(tmp_path, base=MAIN)
    devices = plistlib.loads((MAIN / "devices.plist").read_bytes())
    devices[0]["connections"] = ["USB", "Network"]
    devices[0]["ios"] = "17.5"
    (v / "devices.plist").write_bytes(plistlib.dumps(devices))
    values = plistlib.loads((MAIN / "lockdown.plist").read_bytes())
    values["ProductVersion"] = "17.5"
    (v / "lockdown.plist").write_bytes(plistlib.dumps(values))
    monkeypatch.setenv(device.FAKE_ENV, str(v))
    real = doctor.host_info
    monkeypatch.setattr(doctor, "host_info", lambda: {**real(), "pymobiledevice3": "0.0.1"})

    code, obj = run_cli(capsys, "doctor")
    assert code == 0 and obj["ok"], obj
    d = obj["data"]
    assert d["device"]["ios"] == "17.5" and d["device"]["connections"] == ["USB", "Network"]
    w = d["warnings"]
    assert len(w) == 3, w
    assert "0.0.1 differs from the tested" in w[0]
    assert "iOS 17.5 is older than iOS" in w[1]
    assert "also visible over Wi-Fi" in w[2]
    assert d["full_disk_access"] is None


def test_full_disk_access_probe(tmp_path):
    from iphonectl import doctor, usage

    assert doctor._fda_probes() == (usage.BIOME_SYNC_DB, usage.KNOWLEDGE_DB)
    missing, readable, locked = tmp_path / "missing.db", tmp_path / "ok.db", tmp_path / "no.db"
    readable.write_bytes(b"x")
    locked.write_bytes(b"x")
    locked.chmod(0)
    try:
        assert doctor.full_disk_access((missing,)) is None
        assert doctor.full_disk_access((missing, readable)) is True  # Biome missing: Knowledge
        if os.geteuid() != 0:
            assert doctor.full_disk_access((locked, readable)) is False
    finally:
        locked.chmod(0o600)


def test_handler_prints_do_not_corrupt_stdout(monkeypatch, capsys, fake):
    import iphonectl.info as info

    def noisy(args, ctx):
        print("library chatter")
        return {"x": 1}

    monkeypatch.setattr(info, "cmd_info", noisy)
    code, obj = run_cli(capsys, "info")
    assert obj["data"] == {"x": 1}


def test_probe_dump_refuses_repo_paths(fake, capsys):
    code, obj = run_cli(capsys, "probe", "dump", "--out", "tests/fixtures/leak")
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT


def test_probe_dump_replays_as_the_same_phone(fake, capsys, monkeypatch, tmp_path):
    """A dump replayed through IPHONECTL_FAKE_DEVICE gives the same Home Screen and apps."""
    _, before_read = run_cli(capsys, "layout", "read")
    _, before_apps = run_cli(capsys, "apps", "list")
    _, dumped = run_cli(capsys, "probe", "dump", "--out", str(tmp_path / "dump"))
    assert dumped["ok"] and not [f for f in dumped["data"]["files"] if ":" in f]
    monkeypatch.setenv(device.FAKE_ENV, str(tmp_path / "dump"))
    monkeypatch.setenv("IPHONECTL_HOME", str(tmp_path / "home2"))
    _, after_read = run_cli(capsys, "layout", "read")
    _, after_apps = run_cli(capsys, "apps", "list")
    assert after_read["ok"] and after_apps["ok"]
    assert after_read["data"]["summary"] == before_read["data"]["summary"]
    assert after_read["data"]["layout"]["pages"] == before_read["data"]["layout"]["pages"]
    assert after_read["data"]["layout"]["dock"] == before_read["data"]["layout"]["dock"]
    assert after_apps["data"] == before_apps["data"]


def test_committed_fixtures_match_the_generator(tmp_path):
    """tools/make_fixture.py regenerates tests/fixtures byte for byte (no hand edits)."""
    import importlib.util

    gen = ROOT / "tools" / "make_fixture.py"
    spec = importlib.util.spec_from_file_location("make_fixture", gen)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.write(tmp_path / "main")
    for name in ("main", "profiles-unreported", "clock-epoch-only"):
        made, committed = tmp_path / name, ROOT / "tests" / "fixtures" / name
        files = sorted(p.name for p in committed.iterdir())
        assert sorted(p.name for p in made.iterdir()) == files, name
        for f in files:
            assert (made / f).read_bytes() == (committed / f).read_bytes(), f"{name}/{f}"


# ---- one write path


# Each Session write method: the one module allowed to call it. make_backup writes only
# to the Mac but is held to the same rule.
WRITE_CALLERS = {
    "set_icon_state": "write.py",
    "uninstall_app": "cleanup.py",
    "set_device_name": "settings.py",
    "set_international": "settings.py",
    "set_switch": "settings.py",
    "restart": "power.py",
    "install_profile": "profiles.py",
    "remove_profile": "profiles.py",
    "make_backup": "backup.py",
}
# Library calls and services that change the phone or reach its files, profiles, backup
# and logs: only device.py may use them.
LIBRARY_WRITES = [
    "uninstall(",
    "set_value(",
    "DiagnosticsService",
    "InstallationProxyService",
    "MobileConfigService",
    "Mobilebackup2Service",
    "HouseArrestService",
    "AfcService",
    "CrashReportsManager",
    "SyslogService",
]
# Excluded or not-offered operations: never mentioned in package code.
BANNED = [
    "install_from",
    "erase",
    "clear_passcode",
    "supervise",
    "enter_recovery",
    "activat",
    "remove_value(",
    "shutdown()",
    "sleep()",
    # Profiles beyond a user-approved Wi-Fi profile, backup beyond creating one,
    # and anything that deletes or writes files on the phone.
    "install_profile_silent",
    "escalate(",
    "install_managed_profile",
    "install_wifi_profile",
    "install_http_proxy",
    "install_restrictions_profile",
    "set_wallpaper",
    "set_cloud_backup",
    "change_password",
    "unback",
    "rm_single",
    "set_file_contents",
    "clear_restrictions",
]
# Also banned in device.py, the one file that imports the library: backup restore and
# AFC/crash-report pulls (CrashReportsManager.pull can delete what it copies). Reads go
# through get_file_contents.
BANNED_IN_DEVICE = [
    "restore(",
    ".pull(",
    # AFC and CrashReportsManager mutators: delete every report, delete, rename, upload,
    # make folders, link, touch, and every way to write through an open handle.
    ".clear(",
    ".rm(",
    ".rename(",
    ".push(",
    ".makedirs(",
    ".link(",
    "set_file_time",
    "fwrite(",
    "pwrite(",
    "truncate(",
    ".lock(",
]
# ``fopen`` is allowed in device.py only in read mode: a report's header is a bounded
# partial read (``_read_head``), so the listing never fetches a whole report for its
# first line. Every other mode ("r+", "w", "w+", "a", "a+") can create, truncate or
# write a file and stays banned; test_fopen_is_read_only checks each call.
FOPEN_READ_ONLY = re.compile(r'\bafc\.fopen\(\s*[\w."/+ ]+?,\s*"r"\s*\)')
# In device.py, each name bound to a library service, and the only methods called on it.
# A method not listed fails the test, so a new mutator cannot slip in unnoticed.
SERVICE_CALLS = {
    # AfcService, HouseArrest. fopen/fread/fclose: only the read-mode header read.
    "afc": {"walk", "stat", "listdir", "get_file_contents", "fopen", "fread", "fclose"},
    "ha": set(),  # HouseArrestService: only handed on as ``afc``
    "cm": {"flush"},  # CrashReportsManager: flush only asks the phone to file reports
    "mc": {"get_profile_list", "install_profile", "remove_profile"},
    "mb": {"backup"},
    "ip": {"browse", "uninstall"},
    "service": {"watch"},  # SyslogService
}


def test_each_phone_write_has_one_caller():
    """Every Session write method appears only in device.py and its one caller, which
    calls it exactly once; library write calls appear only in device.py; excluded
    operations appear nowhere."""
    pkg = ROOT / "skill/iphone-config/scripts/iphonectl"
    for p in pkg.rglob("*.py"):
        text = p.read_text()
        for method, caller in WRITE_CALLERS.items():
            if p.name not in {"device.py", caller}:
                # Any attribute use, not only a call: catches an alias such as
                # ``w = s.set_icon_state`` as well as ``s.set_icon_state(...)``.
                assert not re.search(rf"\.{method}\b", text), f"{p.name} must not use {method}"
        if p.name != "device.py":
            for call in LIBRARY_WRITES:
                assert call not in text, f"{p.name} makes a library write call {call!r}"
        else:
            for b in BANNED_IN_DEVICE:
                assert b not in text, f"device.py mentions {b!r}; that operation is excluded"
        for b in BANNED:
            assert b not in text, f"{p.name} mentions {b!r}; that operation is excluded"
    for method, caller in WRITE_CALLERS.items():
        text = (pkg / caller).read_text()
        uses = re.findall(rf"\.{method}\b", text)
        assert len(uses) == 1, f"{caller} must use {method} exactly once, whatever the receiver"


def test_fopen_is_read_only():
    """Every fopen in device.py opens read-only ("r"), with the mode written out."""
    text = (ROOT / "skill/iphone-config/scripts/iphonectl/device.py").read_text()
    calls = re.findall(r"fopen\(", text)
    assert calls, "the header read uses fopen; this test should see it"
    assert len(FOPEN_READ_ONLY.findall(text)) == len(calls), "an fopen is not mode 'r'"
    for name in ("RW", "WRONLY", "WR", "APPEND", "RDAPPEND"):
        assert f"AfcFopenMode.{name}" not in text


def test_device_calls_only_allowed_service_methods():
    """Every method called on a library service in device.py is on the allowlist, and
    every service is bound to a name the allowlist knows."""
    import re

    text = (ROOT / "skill/iphone-config/scripts/iphonectl/device.py").read_text()
    seen: set[str] = set()
    for recv, method in re.findall(r"\b(afc|ha|cm|mc|mb|ip|service)\.(\w+)\s*\(", text):
        assert method in SERVICE_CALLS[recv], f"device.py calls {recv}.{method}()"
        seen.add(f"{recv}.{method}")
    # The checks above see real calls (guards against a regex that matches nothing).
    assert {"afc.walk", "afc.get_file_contents", "cm.flush", "mb.backup"} <= seen
    # Services are bound only to the names checked above.
    services = "|".join(
        [
            "AfcService",
            "HouseArrestService",
            "CrashReportsManager",
            "MobileConfigService",
            "Mobilebackup2Service",
            "InstallationProxyService",
            "SyslogService",
        ]
    )
    bound = re.findall(rf"(?:{services})\([^)]*\)\s+as\s+(\w+)", text)
    bound += re.findall(rf"(\w+)\s*=\s*(?:await\s+)?(?:{services})[.(]", text)
    assert {"afc", "ha", "cm", "mc", "mb", "ip", "service"} <= set(bound)
    for name in bound:
        assert name in SERVICE_CALLS, f"device.py binds a service to {name!r}"


# ---- committed fixture


def test_committed_fixture_has_no_obvious_device_identifiers():
    blob = b"".join(p.read_bytes() for p in MAIN.glob("*.plist"))
    for key in (
        b"SerialNumber",
        b"InternationalMobileEquipmentIdentity",
        b"PhoneNumber",
        b"WiFiAddress",
        b"BluetoothAddress",
        b"UniqueChipID",
        b"appleId",
    ):
        assert key not in blob


# ---- no personal device details in the repo (it will be public)

DEV_NOTES = Path(os.environ.get("IPHONECTL_DEV_DEVICES", Path.home() / ".iphone-config-devices.md"))
UDID_RE = re.compile(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}\b|\b[0-9a-f]{40}\b")
FAKE_UDIDS = {"00000000-0000000000000000", "11111111-1111111111111111"}


def _committable_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [ROOT / line for line in out.splitlines() if (ROOT / line).is_file()]


def _dev_secrets() -> set[str]:
    """Device names, models, builds and UDIDs from the developer's private notes.

    The notes hold a markdown table; columns are found by header (Name, Model, Build, UDID).
    """
    if not DEV_NOTES.is_file():
        return set()
    wanted = {"Name", "Model", "Build", "UDID"}
    secrets: set[str] = set()
    cols: list[int] = []
    for line in DEV_NOTES.read_text().splitlines():
        if not line.lstrip().startswith("|"):
            cols = []
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if set("".join(cells)) <= set("-: "):
            continue  # the separator row
        if not cols:
            cols = [i for i, c in enumerate(cells) if c in wanted]
            continue
        for i in cols:
            if i < len(cells) and cells[i] and cells[i] != "?":
                secrets.add(cells[i])
    return secrets


def test_no_real_udids_in_repo():
    for p in _committable_files():
        text = p.read_text(errors="ignore")
        for m in UDID_RE.findall(text):
            assert m in FAKE_UDIDS, f"{p.relative_to(ROOT)} contains a device UDID {m}"


def test_no_dev_device_names_in_repo():
    secrets = _dev_secrets()
    if not secrets:
        pytest.skip(f"no private device notes at {DEV_NOTES}")
    for p in _committable_files():
        text = p.read_text(errors="ignore")
        for s in secrets:
            assert s not in text, f"{p.relative_to(ROOT)} mentions dev device detail {s!r}"


# --- Launcher and the library pin -------------------------------------------------------

LAUNCHER = ROOT / "skill/iphone-config/scripts/iphone"
SCRIPTS = ROOT / "skill/iphone-config/scripts"


def _shim(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _run_launcher(tmp_path: Path, shims: Path, venv: Path) -> tuple[int, dict]:
    # No uv on PATH, so the launcher takes the private-venv path even in this checkout.
    env = {"PATH": f"{shims}:/usr/bin:/bin", "HOME": str(tmp_path), "IPHONECTL_VENV": str(venv)}
    proc = subprocess.run(
        ["/bin/bash", str(LAUNCHER), "doctor"], env=env, capture_output=True, text=True
    )
    return proc.returncode, assert_envelope(proc.returncode, proc.stdout)


def _old_pythons(tmp_path: Path) -> tuple[Path, Path]:
    """Shims for every interpreter name the launcher tries, each acting as Python 3.9."""
    shims, log = tmp_path / "shims", tmp_path / "calls.log"
    shims.mkdir()
    for name in ("python3.13", "python3.12", "python3.11", "python3"):
        _shim(shims / name, f'echo "$0 $*" >>"{log}"\nexit 1')
    return shims, log


def test_launcher_refuses_old_python(tmp_path):
    shims, log = _old_pythons(tmp_path)
    venv = tmp_path / "venv"
    code, obj = _run_launcher(tmp_path, shims, venv)
    assert code == 1 and obj["ok"] is False
    assert obj["error"]["code"] == "LIBRARY_MISSING"
    assert "3.11" in obj["error"]["fix"] and "uv" in obj["error"]["fix"]
    assert "-m venv" not in log.read_text()
    assert not venv.exists()


def test_launcher_rebuilds_venv_without_version_stamp(tmp_path):
    """A venv stamped in the old format (requirements only) is not reused."""
    shims, _ = _old_pythons(tmp_path)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    _shim(venv / "bin/python", 'echo \'{"ok": true, "data": "reused", "error": null}\'')
    reqs = (SCRIPTS / "requirements.txt").read_text()
    (venv / ".requirements").write_text(reqs)
    code, obj = _run_launcher(tmp_path, shims, venv)
    assert obj["error"]["code"] == "LIBRARY_MISSING"
    # With the interpreter line, the same venv is reused without looking for Python.
    (venv / ".requirements").write_text(reqs + "# python 3.12\n")
    code, obj = _run_launcher(tmp_path, shims, venv)
    assert code == 0 and obj["data"] == "reused"


def test_main_module_refuses_old_python(monkeypatch, capsys):
    import runpy
    import sys

    monkeypatch.setattr(sys, "version_info", (3, 9, 6, "final", 0))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPTS / "iphonectl/__main__.py"), run_name="__main__")
    assert exc.value.code == 1
    obj = assert_envelope(exc.value.code, capsys.readouterr().out)
    assert obj["ok"] is False and obj["error"]["code"] == "LIBRARY_MISSING"
    assert "3.9" in obj["error"]["message"] and obj["error"]["fix"]


def test_library_pins_agree():
    import tomllib

    from iphonectl.doctor import PINNED_LIBRARY

    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    pinned = [d.split("==", 1)[1] for d in deps if d.startswith("pymobiledevice3==")]
    assert pinned == [PINNED_LIBRARY], deps
    reqs = (SCRIPTS / "requirements.txt").read_text().splitlines()
    req_pins = [r.split("==", 1)[1].strip() for r in reqs if r.startswith("pymobiledevice3==")]
    assert req_pins == [PINNED_LIBRARY], reqs
