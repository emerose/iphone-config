"""The action log, `device history` and the confirm tokens every write command shares:
kept per phone and target, used once, and the logging around the write.
"""

from __future__ import annotations

import json
import time

import pytest
from conftest import FIXTURES, UDID, run_cli, token_for, variant, writes
from iphonectl import actions, device, errors

USAGE = FIXTURES / "usage"
APP = "com.example.app142"


@pytest.fixture
def phone(fake_phone):
    """The fake phone with usage data; call it with another fixture to switch."""
    fake_phone(USAGE)
    return fake_phone


def test_tokens_are_kept_per_phone_and_target(phone, capsys, tmp_path):
    token_for(capsys, "device", "restart")
    token_for(capsys, "apps", "uninstall", APP)
    token_for(capsys, "apps", "uninstall", "com.example.app141")
    pending = list((tmp_path / "home" / UDID / "pending").glob("*.json"))
    assert len(pending) == 3
    # A token stored for another phone is not accepted here.
    t = json.loads(pending[0].read_text())["token"]
    other = actions._pending_file("11111111-1111111111111111", "restart")
    assert other != actions._pending_file(UDID, "restart") and t


def test_history_is_separate_from_layout_history(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "rename", "X")
    run_cli(capsys, "device", "rename", "X", "--confirm", t)
    _, h = run_cli(capsys, "device", "history")
    assert [(r["op"], r["status"]) for r in h["data"]["actions"]] == [
        ("rename", "writing"),
        ("rename", "verified"),
    ]
    _, snaps = run_cli(capsys, "layout", "snapshots")
    assert snaps["data"]["history"] == []


def test_history_merges_phones_by_time(phone, capsys, tmp_path, monkeypatch):
    actions.log("b-phone", {"op": "rename", "status": "verified"})
    time.sleep(0.001)
    actions.log(UDID, {"op": "restart", "status": "sent"})
    _, h = run_cli(capsys, "device", "history")
    assert [r["udid"] for r in h["data"]["actions"]] == ["b-phone", UDID]


def test_two_phones_need_udid_for_writes(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(device.FAKE_ENV, str(FIXTURES / "two-phones"))
    monkeypatch.setenv("IPHONECTL_HOME", str(tmp_path / "home"))
    for argv in (("apps", "uninstall", APP), ("device", "rename", "X"), ("device", "restart")):
        _, obj = run_cli(capsys, *argv)
        assert obj["error"]["code"] == errors.MULTIPLE_DEVICES


def test_locked_phone_blocks_writes(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(device.FAKE_ENV, str(FIXTURES / "locked"))
    monkeypatch.setenv("IPHONECTL_HOME", str(tmp_path / "home"))
    _, obj = run_cli(capsys, "device", "restart")
    assert obj["error"]["code"] == errors.LOCKED


def test_concurrent_confirms_pass_only_once(phone, tmp_path):
    import multiprocessing as mp

    tok, _ = actions.issue(UDID, "restart", "restart")
    ctx = mp.get_context("fork")
    barrier = ctx.Barrier(4)
    q = ctx.Queue()

    def worker():
        barrier.wait()
        try:
            actions.consume(UDID, "restart", tok, "restart", "device restart")
            q.put("ok")
        except errors.IphoneError as e:
            q.put(e.code)

    procs = [ctx.Process(target=worker) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(10)
    results = sorted(q.get(timeout=5) for _ in procs)
    assert results.count("ok") == 1, results


def test_unwritable_store_is_a_clear_error_not_internal(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "rename", "Okay")
    lock = tmp_path / "home" / UDID / "pending" / ".lock"
    lock.chmod(0o444)
    try:
        # A refusal still shows as the refusal, not as a store error.
        _, obj = run_cli(capsys, "device", "rename", "bad\x07name", "--confirm", t)
        assert obj["error"]["code"] == errors.BAD_INPUT
        _, obj = run_cli(capsys, "device", "restart")
        assert obj["error"]["code"] == errors.STORE_UNWRITABLE
        assert "Nothing was changed" in obj["error"]["fix"]
    finally:
        lock.chmod(0o644)
    assert writes(tmp_path / "home") == []


def _log_fails_on(monkeypatch, *statuses: str) -> list[str]:
    """Make actions.log raise OSError for entries with these statuses; returns the
    statuses that were logged."""
    real = actions.log
    seen: list[str] = []

    def log(udid, entry):
        if entry.get("status") in statuses:
            raise OSError(28, "No space left on device")
        seen.append(entry.get("status"))
        real(udid, entry)

    monkeypatch.setattr(actions, "log", log)
    return seen


@pytest.mark.parametrize(
    "argv",
    [
        ("device", "rename", "New name"),
        ("apps", "uninstall", APP),
        ("device", "restart"),
    ],
)
def test_a_log_failure_after_the_write_is_not_an_error(phone, capsys, tmp_path, monkeypatch, argv):
    t = token_for(capsys, *argv)
    _log_fails_on(monkeypatch, "verified", "sent", "differs", "unverified")
    code, obj = run_cli(capsys, *argv, "--confirm", t)
    assert code == 0 and obj["ok"] is True, obj
    d = obj["data"]
    assert d["written"] is True
    assert "device history" in d["log_error"] and "do not retry" in d["log_error"]
    assert len(writes(tmp_path / "home")) == 1


def test_a_store_that_cannot_log_writing_blocks_the_write(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "device", "rename", "New name")
    _log_fails_on(monkeypatch, "writing")
    code, obj = run_cli(capsys, "device", "rename", "New name", "--confirm", t)
    assert code == 1 and writes(tmp_path / "home") == []
    err = obj["error"]
    assert err["code"] == errors.STORE_UNWRITABLE, err
    assert "preview again" in err["fix"] and "Nothing was changed" in err["message"]


def test_a_log_failure_does_not_hide_the_write_error(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "device", "rename", "New")
    phone(variant(tmp_path, "WRITE_FAILS", base=USAGE))
    seen = _log_fails_on(monkeypatch, "failed")
    _, obj = run_cli(capsys, "device", "rename", "New", "--confirm", t)
    assert obj["error"]["code"] == errors.WRITE_FAILED
    assert seen == ["writing"]
