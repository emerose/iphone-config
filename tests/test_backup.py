"""``backup``: info, create (preview, token, one backup, check), status.

Everything runs against the fake phone; the Mac's free space comes from the fake session
(500 GB unless IPHONECTL_FAKE_FREE_GB says otherwise), so the tests do not depend on the
disk they run on.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import plistlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import FIXTURES, MAIN, UDID, run_cli, token_for, variant, writes
from iphonectl import actions, backup, cli, device, errors, store
from iphonectl.errors import IphoneError

GB = 10**9


@pytest.fixture
def phone(fake_phone):
    """The fake phone (main); call it with another fixture to switch."""
    fake_phone(MAIN)
    return fake_phone


def backup_dir(tmp_path) -> Path:
    return tmp_path / "home" / UDID / "backups" / UDID


def progress(tmp_path) -> dict:
    return json.loads((tmp_path / "home" / UDID / "backups" / "progress.json").read_text())


def backup_log(tmp_path) -> list[dict]:
    return [r for r in actions.read_log(UDID) if r.get("op") == "backup"]


# --------------------------------------------------------------------------- info


def test_info_reports_domain_values_and_dates(phone, capsys):
    code, obj = run_cli(capsys, "backup", "info")
    assert code == 0, obj
    d = obj["data"]
    assert d["encrypted"] is False
    assert d["icloud_backup"] is True
    assert d["last_icloud_backup"] == "2026-11-30T02:15:00+00:00"
    assert d["last_computer_backup"].startswith("2026-06-01")
    assert d["stored"] == []
    assert any("Keychain" in x for x in d["left_out"])
    assert "Restore is not offered" in d["note"]


def test_info_creates_nothing_in_the_store(phone, capsys, tmp_path):
    run_cli(capsys, "backup", "info")
    assert not (tmp_path / "home" / UDID / "backups").exists()


def test_mac_time_decoding():
    assert backup._iso(device.mac_time_to_datetime(0)) == "2001-01-01T00:00:00+00:00"
    assert device.mac_time_to_datetime("yesterday") is None


# --------------------------------------------------------------------------- preview


def test_preview_writes_nothing_and_gives_a_token(phone, capsys, tmp_path):
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 0, obj
    d = obj["data"]
    assert d["written"] is False
    assert d["token"]
    assert d["destination"] == str(backup_dir(tmp_path))
    assert d["estimate_gb"] == 60.0
    assert d["mac_free_gb"] == 500.0
    assert d["full"] is False
    assert any("Keychain" in x for x in d["left_out"])
    assert "background" in d["next"] and "backup status" in d["next"]
    assert writes(tmp_path / "home") == []
    assert not backup_dir(tmp_path).exists()
    assert backup_log(tmp_path) == []


def test_preview_destination_is_never_finders_folder(phone, capsys, tmp_path):
    finder = backup.finder_backup_root()
    assert "MobileSync" in str(finder)
    code, obj = run_cli(capsys, "backup", "create")
    assert "MobileSync" not in obj["data"]["destination"]


def test_store_inside_finders_folder_is_refused(phone, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "finder_backup_root", lambda: tmp_path / "home")
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert writes(tmp_path / "home") == []


def test_preview_refuses_when_the_mac_is_short_of_space(phone, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv(device.FAKE_FREE_ENV, "10")
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 1
    assert obj["error"]["code"] == errors.NO_SPACE
    assert "60.0 GB" in obj["error"]["message"]
    assert writes(tmp_path / "home") == []


# --------------------------------------------------------------------------- confirm


def test_confirm_runs_one_backup_and_verifies(phone, capsys, tmp_path):
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 0, obj
    d = obj["data"]
    assert d["written"] is True and d["verified"] is True
    assert d["path"] == str(backup_dir(tmp_path))
    assert (backup_dir(tmp_path) / "Manifest.db").is_file()
    w = writes(tmp_path / "home")
    assert [x["op"] for x in w] == ["make_backup"]
    assert w[0]["full"] is False
    assert w[0]["directory"] == str(tmp_path / "home" / UDID / "backups")
    assert [r["status"] for r in backup_log(tmp_path)] == ["writing", "verified"]
    p = progress(tmp_path)
    assert p["state"] == "finished" and p["percent"] == 100.0 and p["verified"] is True


def test_token_is_one_time(phone, capsys, tmp_path):
    token = token_for(capsys, "backup", "create")
    assert run_cli(capsys, "backup", "create", "--confirm", token)[0] == 0
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert len(writes(tmp_path / "home")) == 1


def test_wrong_token_writes_nothing(phone, capsys, tmp_path):
    token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", "deadbeef00")
    assert code == 1 and obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert writes(tmp_path / "home") == []


def test_full_flag_is_bound_to_the_token(phone, capsys, tmp_path):
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--full", "--confirm", token)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    assert writes(tmp_path / "home") == []
    token = token_for(capsys, "backup", "create", "--full")
    code, obj = run_cli(capsys, "backup", "create", "--full", "--confirm", token)
    assert code == 0, obj
    assert writes(tmp_path / "home")[0]["full"] is True


def test_confirm_rechecks_space(phone, capsys, tmp_path, monkeypatch):
    token = token_for(capsys, "backup", "create")
    monkeypatch.setenv(device.FAKE_FREE_ENV, "1")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.NO_SPACE
    assert writes(tmp_path / "home") == []
    assert backup_log(tmp_path) == []


def test_progress_is_written_while_the_backup_runs(phone, capsys, tmp_path, monkeypatch):
    seen = []
    original = device.FakeSession.make_backup

    def spying(self, directory, full, progress=None):
        def spy(pct):
            progress(pct)
            seen.append(json.loads(store.backup_progress_file(UDID).read_text()))

        return original(self, directory, full, spy)

    monkeypatch.setattr(device.FakeSession, "make_backup", spying)
    token = token_for(capsys, "backup", "create")
    assert run_cli(capsys, "backup", "create", "--confirm", token)[0] == 0
    assert [s["percent"] for s in seen] == [0.0, 50.0, 100.0]
    assert all(s["state"] == "running" for s in seen)


def test_unfinished_backup_is_not_verified(phone, capsys, tmp_path):
    phone(variant(tmp_path, "WRITE_IGNORED"))
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 0, obj
    assert obj["data"]["verified"] is False
    assert "Do not retry" in obj["data"]["note"]
    assert [r["status"] for r in backup_log(tmp_path)] == ["writing", "failed"]
    assert progress(tmp_path)["state"] == "incomplete"
    code, obj = run_cli(capsys, "backup", "status")
    assert obj["data"]["state"] == "incomplete"


def test_failed_backup_is_reported_not_retried(phone, capsys, tmp_path):
    phone(variant(tmp_path, "WRITE_FAILS"))
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 1
    assert obj["error"]["code"] == errors.WRITE_FAILED
    assert "Do not retry" in obj["error"]["fix"]
    log = backup_log(tmp_path)
    assert [r["status"] for r in log] == ["writing", "failed"]
    assert log[-1]["error"] == errors.CONNECTION_FAILED
    assert progress(tmp_path)["state"] == "failed"


def test_an_unexpected_backup_error_is_internal_and_logged(phone, capsys, tmp_path, monkeypatch):
    """An error that is not an IphoneError (a bug, or the library failing oddly) still
    leaves a `failed` log row and a failed progress file, then reaches the user as
    INTERNAL with a fix."""

    def boom(self, directory, full, progress=None):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(device.FakeSession, "make_backup", boom)
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 1 and obj["error"]["code"] == errors.INTERNAL, obj
    assert obj["error"]["fix"].strip()
    log = backup_log(tmp_path)
    assert [r["status"] for r in log] == ["writing", "failed"]
    assert log[-1]["error"] == errors.INTERNAL
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0 and obj["data"]["state"] == "failed", obj
    assert obj["data"]["error"] == errors.INTERNAL


def test_a_ctrl_c_during_the_backup_is_interrupted_everywhere(phone, capsys, tmp_path, monkeypatch):
    """Ctrl-C is INTERRUPTED in the result, the action log and `backup status` alike,
    never INTERNAL (which would mean a bug)."""

    def stop(self, directory, full, progress=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(device.FakeSession, "make_backup", stop)
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 130 and obj["error"]["code"] == errors.INTERRUPTED, obj
    log = backup_log(tmp_path)
    assert [r["status"] for r in log] == ["writing", "failed"]
    assert log[-1]["error"] == errors.INTERRUPTED
    code, obj = run_cli(capsys, "backup", "status")
    assert obj["data"]["state"] == "failed" and obj["data"]["error"] == errors.INTERRUPTED


def test_mac_filling_up_during_the_backup(phone, capsys, tmp_path):
    phone(variant(tmp_path, "BACKUP_NO_SPACE"))
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.NO_SPACE
    assert [r["status"] for r in backup_log(tmp_path)] == ["writing", "failed"]


def test_second_backup_refused_while_one_runs(phone, capsys, tmp_path):
    dest = tmp_path / "home" / UDID / "backups"
    dest.mkdir(parents=True)
    with open(dest / backup.LOCK_NAME, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        code, obj = run_cli(capsys, "backup", "create")
        assert obj["error"]["code"] == errors.BAD_INPUT
        assert "already running" in obj["error"]["message"]
    token = token_for(capsys, "backup", "create")
    with open(dest / backup.LOCK_NAME, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
        assert obj["error"]["code"] == errors.BAD_INPUT
    assert writes(tmp_path / "home") == []


# --------------------------------------------------------------------------- status


def test_status_without_a_backup(phone, capsys):
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0 and obj["data"]["state"] == "none"


def _fake_progress(tmp_path, **data) -> Path:
    dest = tmp_path / "home" / UDID / "backups"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "progress.json").write_text(json.dumps({"state": "running", "percent": 42.0, **data}))
    return dest


def test_status_running_while_the_lock_is_held(phone, capsys, tmp_path):
    dest = _fake_progress(tmp_path)
    with open(dest / backup.LOCK_NAME, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        code, obj = run_cli(capsys, "backup", "status")
    assert obj["data"]["state"] == "running"
    assert obj["data"]["percent"] == 42.0


def test_status_interrupted_when_nothing_holds_the_lock(phone, capsys, tmp_path):
    _fake_progress(tmp_path)
    code, obj = run_cli(capsys, "backup", "status")
    assert obj["data"]["state"] == "interrupted"
    assert "new preview" in obj["data"]["note"]


def test_status_does_not_need_the_phone(phone, capsys, tmp_path, monkeypatch):
    _fake_progress(tmp_path)

    def no_phone(*a, **k):
        raise AssertionError("status opened the phone")

    monkeypatch.setattr(cli.Context, "session", no_phone)
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0 and obj["data"]["udid"] == UDID


def test_info_lists_a_stored_backup(phone, capsys, tmp_path):
    token = token_for(capsys, "backup", "create")
    run_cli(capsys, "backup", "create", "--confirm", token)
    code, obj = run_cli(capsys, "backup", "info")
    stored = obj["data"]["stored"]
    assert len(stored) == 1 and stored[0]["complete"] is True
    assert obj["data"]["last_computer_backup"] > "2026-06-02"
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["data"]["incremental_from"] is not None


# --------------------------------------------------------------------------- pieces


def _complete_folder(d: Path, date: datetime | None = None) -> Path:
    """A synthetic backup folder that passes every file check."""
    d.mkdir(parents=True, exist_ok=True)
    when = (date or datetime.now(UTC)).replace(tzinfo=None)
    (d / "Info.plist").write_bytes(plistlib.dumps({"Unique Identifier": UDID}))
    (d / "Status.plist").write_bytes(
        plistlib.dumps({"SnapshotState": "finished", "Date": when, "IsFullBackup": False})
    )
    (d / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False, "Version": "10.0"}))
    (d / "Manifest.db").write_bytes(b"SQLite format 3\0")
    return d


def test_check_backup_needs_status_and_manifest(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    assert backup.check_backup(d)["complete"] is False
    (d / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
    assert backup.check_backup(d)["complete"] is False
    (d / "Manifest.db").write_bytes(b"")
    assert backup.check_backup(d)["complete"] is False
    (d / "Manifest.db").write_bytes(b"SQLite format 3\0")
    assert backup.check_backup(d)["complete"] is False  # no Info.plist, no Manifest.plist
    _complete_folder(d)
    r = backup.check_backup(d)
    assert r["complete"] is True and r["state"] == "complete"
    (d / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "uploading"}))
    assert backup.check_backup(d)["complete"] is False


@pytest.mark.parametrize("missing", ["Info.plist", "Manifest.plist"])
def test_check_backup_needs_info_and_manifest_plist(tmp_path, missing):
    d = _complete_folder(tmp_path / "b")
    (d / missing).unlink()
    assert backup.check_backup(d)["complete"] is False


@pytest.mark.parametrize("content", [b"", b"not a plist", plistlib.dumps({})])
def test_check_backup_needs_a_real_manifest_plist(tmp_path, content):
    d = _complete_folder(tmp_path / "b")
    (d / "Manifest.plist").write_bytes(content)
    r = backup.check_backup(d)
    assert r["complete"] is False and r["state"] == "incomplete"


def _library_pre_transfer_writes(d: Path) -> None:
    """What pymobiledevice3's ``backup(full=True)`` writes before any data moves: a
    finished Status.plist dated now and an empty Manifest.plist (Manifest.db is left)."""
    now = datetime.now(UTC).replace(tzinfo=None)
    (d / "Status.plist").write_bytes(
        plistlib.dumps({"BackupState": "new", "Date": now, "SnapshotState": "finished"})
    )
    (d / "Manifest.plist").unlink(missing_ok=True)
    (d / "Manifest.plist").write_bytes(b"")


def test_interrupted_full_backup_over_an_earlier_one_is_not_complete(tmp_path):
    d = _complete_folder(tmp_path / "b", datetime(2026, 1, 1, tzinfo=UTC))
    assert backup.check_backup(d)["complete"] is True
    _library_pre_transfer_writes(d)
    assert backup.check_backup(d)["complete"] is False


def test_marker_makes_a_folder_incomplete(tmp_path):
    d = _complete_folder(tmp_path / "b")
    (d / backup.INCOMPLETE_MARKER).write_text("{}")
    r = backup.check_backup(d)
    assert r["complete"] is False and r["state"] == "incomplete"
    assert "did not finish" in r["note"]


def test_progress_writer(tmp_path):
    p = tmp_path / "progress.json"
    prog = backup.Progress(p, {"state": "running"})
    prog(12.34)
    assert json.loads(p.read_text())["percent"] == 12.3
    prog(250)
    assert json.loads(p.read_text())["percent"] == 100.0


@pytest.mark.parametrize("words", [["backup", "restore"], ["backup", "extract"]])
def test_restore_and_extract_are_not_commands(phone, capsys, words):
    code, obj = run_cli(capsys, *words)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT


# --------------------------------------------------------------------------- completeness


def _good_backup(capsys, *flags: str) -> None:
    token = token_for(capsys, "backup", "create", *flags)
    code, obj = run_cli(capsys, "backup", "create", *flags, "--confirm", token)
    assert code == 0 and obj["data"]["verified"] is True, obj


def _stored(capsys) -> list[dict]:
    code, obj = run_cli(capsys, "backup", "info")
    assert code == 0, obj
    return obj["data"]["stored"]


def test_verified_backup_leaves_no_marker(phone, capsys, tmp_path):
    _good_backup(capsys)
    assert not (backup_dir(tmp_path) / backup.INCOMPLETE_MARKER).exists()
    [b] = _stored(capsys)
    assert b["complete"] is True and b["state"] == "complete"


def test_failed_second_backup_makes_the_folder_incomplete(phone, capsys, tmp_path):
    _good_backup(capsys)
    phone(variant(tmp_path, "WRITE_FAILS"))
    token = token_for(capsys, "backup", "create")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.WRITE_FAILED
    assert "earlier backup" in obj["error"]["message"]
    assert (backup_dir(tmp_path) / backup.INCOMPLETE_MARKER).is_file()
    [b] = _stored(capsys)
    assert b["complete"] is False and b["state"] == "incomplete"
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["data"]["incremental_from"] is None


def test_failed_full_backup_after_library_pre_writes_is_incomplete(
    phone, capsys, tmp_path, monkeypatch
):
    _good_backup(capsys)

    def dies(self, directory, full, progress=None):
        _library_pre_transfer_writes(Path(directory) / UDID)
        raise IphoneError(errors.CONNECTION_FAILED, "Lost the connection (test).", "x")

    monkeypatch.setattr(device.FakeSession, "make_backup", dies)
    token = token_for(capsys, "backup", "create", "--full")
    code, obj = run_cli(capsys, "backup", "create", "--full", "--confirm", token)
    assert obj["error"]["code"] == errors.WRITE_FAILED
    [b] = _stored(capsys)
    assert b["complete"] is False


def test_unfinished_backup_keeps_its_marker(phone, capsys, tmp_path):
    phone(variant(tmp_path, "WRITE_IGNORED"))
    token = token_for(capsys, "backup", "create")
    run_cli(capsys, "backup", "create", "--confirm", token)
    assert (backup_dir(tmp_path) / backup.INCOMPLETE_MARKER).is_file()
    [b] = _stored(capsys)
    assert b["complete"] is False


def test_killed_backup_is_incomplete(phone, capsys, tmp_path):
    """A process killed part way leaves the marker and a 'running' progress file."""
    _good_backup(capsys)
    (backup_dir(tmp_path) / backup.INCOMPLETE_MARKER).write_text("{}")
    _fake_progress(tmp_path, destination=str(backup_dir(tmp_path)))
    [b] = _stored(capsys)
    assert b["complete"] is False and b["state"] == "incomplete"
    assert run_cli(capsys, "backup", "status")[1]["data"]["state"] == "interrupted"


@pytest.mark.parametrize("state", ["failed", "incomplete", "running"])
def test_progress_file_overrules_the_folder(phone, capsys, tmp_path, state):
    _good_backup(capsys)
    p = progress(tmp_path)
    p.update(state=state, verified=False)
    (tmp_path / "home" / UDID / "backups" / "progress.json").write_text(json.dumps(p))
    [b] = _stored(capsys)
    assert b["complete"] is False and b["state"] == "incomplete"
    assert "did not finish" in b["note"]


def test_progress_for_another_folder_is_ignored(phone, capsys, tmp_path):
    _good_backup(capsys)
    _fake_progress(tmp_path, state="failed", destination="/elsewhere")
    [b] = _stored(capsys)
    assert b["complete"] is True


def test_running_backup_is_not_listed_as_complete(phone, capsys, tmp_path):
    _good_backup(capsys)
    dest = _fake_progress(tmp_path, destination=str(backup_dir(tmp_path)))
    with open(dest / backup.LOCK_NAME, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        [b] = _stored(capsys)
    assert b["complete"] is False and b["state"] == "running"


def test_status_plist_older_than_the_last_run_is_incomplete(phone, capsys, tmp_path):
    _good_backup(capsys)
    p = progress(tmp_path)
    p["started"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
    (tmp_path / "home" / UDID / "backups" / "progress.json").write_text(json.dumps(p))
    [b] = _stored(capsys)
    assert b["complete"] is False and "older" in b["note"]


def test_preview_warns_the_folder_is_updated_in_place(phone, capsys):
    code, obj = run_cli(capsys, "backup", "create")
    assert "in place" in obj["data"]["effect"]


def test_marker_that_cannot_be_written_stops_before_the_backup(phone, capsys, tmp_path):
    token = token_for(capsys, "backup", "create")
    backup_dir(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    backup_dir(tmp_path).write_text("not a folder")
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.STORE_UNWRITABLE
    assert "Nothing was backed up" in obj["error"]["message"] and obj["error"]["fix"]
    assert writes(tmp_path / "home") == []


# --------------------------------------------------------------------------- Mac errors


@pytest.mark.parametrize(
    ("err", "code"),
    [(errno.ENOSPC, errors.NO_SPACE), (errno.EACCES, errors.STORE_UNWRITABLE)],
)
def test_mac_write_errors_reach_the_user(phone, capsys, tmp_path, monkeypatch, err, code):
    def fails(self, directory, full, progress=None):
        raise device._map_exception(OSError(err, os.strerror(err), str(directory / "f")))

    monkeypatch.setattr(device.FakeSession, "make_backup", fails)
    token = token_for(capsys, "backup", "create")
    c, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == code
    assert "Do not retry" in obj["error"]["fix"]
    assert "cable" not in obj["error"]["fix"]
    assert progress(tmp_path)["state"] == "failed"
    assert progress(tmp_path)["error"] == code


# --------------------------------------------------------------------------- free space


def test_free_space_comes_from_the_fake_phone(phone, capsys, monkeypatch):
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["data"]["mac_free_gb"] == device.FAKE_FREE_DEFAULT / GB
    monkeypatch.setenv(device.FAKE_FREE_ENV, "40")
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["error"]["code"] == errors.NO_SPACE
    assert "40.0 GB" in obj["error"]["message"]


def test_free_space_from_the_fixture(phone, capsys, tmp_path):
    fx = variant(tmp_path)
    (fx / "mac.plist").write_bytes(plistlib.dumps({"FreeBytes": 70 * GB}))
    phone(fx)
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 0 and obj["data"]["mac_free_gb"] == 70.0


def test_free_space_never_uses_the_host_disk(phone, capsys, monkeypatch):
    import shutil

    def boom(*a, **k):
        raise AssertionError("host disk_usage used")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 0, obj


# --------------------------------------------------------------------------- repo guard


def test_store_in_the_repo_is_refused(phone, capsys, monkeypatch, repo):
    monkeypatch.setenv("IPHONECTL_HOME", str(repo / "tests" / "store"))
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["error"]["code"] == errors.BAD_INPUT
    assert "IPHONECTL_HOME" in obj["error"]["fix"]
    assert not (repo / "tests" / "store" / UDID / "backups").exists()


def test_store_under_private_is_allowed(phone, capsys, monkeypatch, repo):
    monkeypatch.setenv("IPHONECTL_HOME", str(repo / "private" / "store"))
    code, obj = run_cli(capsys, "backup", "create")
    assert code == 0, obj


def test_backups_folder_linked_into_the_repo_is_refused(phone, capsys, tmp_path, repo):
    (repo / "leak").mkdir()
    dev = tmp_path / "home" / UDID
    dev.mkdir(parents=True)
    (dev / "backups").symlink_to(repo / "leak")
    code, obj = run_cli(capsys, "backup", "create")
    assert obj["error"]["code"] == errors.BAD_INPUT
    assert list((repo / "leak").iterdir()) == []


# --------------------------------------------------------------------------- status, no phone


def _no_session(monkeypatch) -> None:
    def no_phone(*a, **k):
        raise AssertionError("status opened the phone")

    monkeypatch.setattr(cli.Context, "session", no_phone)


@pytest.mark.parametrize("fixture", ["locked", "two-phones"])
def test_status_with_an_empty_store_never_opens_the_phone(phone, capsys, monkeypatch, fixture):
    phone(FIXTURES / fixture)
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0, obj
    assert obj["data"]["state"] == "none"
    _no_session(monkeypatch)
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0 and obj["data"]["state"] == "none"


def test_status_with_udid_reads_only_that_phone(phone, capsys, tmp_path, monkeypatch):
    _no_session(monkeypatch)
    _fake_progress(tmp_path)
    code, obj = run_cli(capsys, "--udid", "11111111-1111111111111111", "backup", "status")
    assert code == 0 and obj["data"]["state"] == "none"
    code, obj = run_cli(capsys, "--udid", UDID, "backup", "status")
    assert obj["data"]["udid"] == UDID and obj["data"]["state"] == "interrupted"


def test_status_with_several_phones_lists_each(phone, capsys, tmp_path, monkeypatch):
    phone(FIXTURES / "two-phones")
    _no_session(monkeypatch)
    _fake_progress(tmp_path)
    other = tmp_path / "home" / "11111111-1111111111111111" / "backups"
    other.mkdir(parents=True)
    (other / "progress.json").write_text(json.dumps({"state": "finished", "verified": True}))
    code, obj = run_cli(capsys, "backup", "status")
    assert code == 0, obj
    d = obj["data"]
    assert d["state"] == "several"
    assert {p["udid"] for p in d["phones"]} == {UDID, "11111111-1111111111111111"}
    assert "--udid" in d["note"]


def test_phone_locking_during_the_backup_is_locked_not_internal(phone, capsys, tmp_path):
    phone(variant(tmp_path, "BACKUP_LOCKED"))
    token = token_for(capsys, "backup", "create", "--full")
    code, obj = run_cli(capsys, "backup", "create", "--full", "--confirm", token)
    assert obj["error"]["code"] == errors.LOCKED
    assert "unlocked" in obj["error"]["fix"] and "new preview" in obj["error"]["fix"]
    assert "report" not in obj["error"]["message"].lower()
    log = backup_log(tmp_path)
    assert [r["status"] for r in log] == ["writing", "failed"] and log[-1]["error"] == "LOCKED"
    assert progress(tmp_path)["state"] == "failed"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (
            "The device reported an error: {'ErrorCode': 208, 'ErrorDescription': "
            "'Device locked (MBErrorDomain/208)', 'MessageName': 'Response'}.\nPlease report it",
            errors.LOCKED,
        ),
        (
            "The device reported an error: {'ErrorCode': 999, 'ErrorDescription': "
            "'Something else (MBErrorDomain/999)'}",
            errors.PHONE_REFUSED,
        ),
    ],
)
def test_backup_device_errors_are_mapped(text, code):
    from pymobiledevice3.exceptions import PyMobileDevice3Exception

    e = device._map_exception(PyMobileDevice3Exception(text))
    assert e.code == code and e.fix
    assert "Please report" not in e.message


def test_backup_refusal_with_an_apostrophe_keeps_its_description():
    # repr() quotes a string holding an apostrophe with double quotes.
    reply = {"ErrorCode": 105, "ErrorDescription": "Can't back up now (MBErrorDomain/105)"}
    e = device._backup_device_error(Exception(f"The device reported an error: {reply!r}"))
    assert e.code == errors.PHONE_REFUSED and e.fix
    assert e.message == (
        "The phone stopped the backup: Can't back up now (MBErrorDomain/105) (code 105)."
    )


def test_other_library_errors_are_not_backup_errors():
    assert device._backup_device_error(Exception("plain failure")) is None


def test_a_log_failure_after_the_backup_keeps_the_result(phone, capsys, tmp_path, monkeypatch):
    token = token_for(capsys, "backup", "create")
    real = actions.log

    def log(udid, entry):
        if entry.get("status") != "writing":
            raise OSError(28, "No space left on device")
        real(udid, entry)

    monkeypatch.setattr(actions, "log", log)
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert code == 0, obj
    d = obj["data"]
    assert d["verified"] is True and "device history" in d["log_error"]
    assert progress(tmp_path)["state"] == "finished"


def test_a_log_failure_keeps_the_backup_stop_error(phone, capsys, tmp_path, monkeypatch):
    phone(variant(tmp_path, "BACKUP_NO_SPACE"))
    token = token_for(capsys, "backup", "create")
    real = actions.log

    def log(udid, entry):
        if entry.get("status") == "failed":
            raise OSError(28, "No space left on device")
        real(udid, entry)

    monkeypatch.setattr(actions, "log", log)
    code, obj = run_cli(capsys, "backup", "create", "--confirm", token)
    assert obj["error"]["code"] == errors.NO_SPACE
    assert "The backup stopped" in obj["error"]["message"] and obj["error"]["fix"]
    assert progress(tmp_path)["state"] == "failed"
