"""`device restart` on the fake phone: a fresh one-time token per restart."""

from __future__ import annotations

import time

import pytest
from conftest import FIXTURES, run_cli, token_for, variant, writes
from iphonectl import actions, errors

USAGE = FIXTURES / "usage"
APP = "com.example.app142"


@pytest.fixture
def phone(fake_phone):
    """The fake phone with usage data; call it with another fixture to switch."""
    fake_phone(USAGE)
    return fake_phone


def test_restart_needs_fresh_one_time_token(phone, capsys, tmp_path):
    _, obj = run_cli(capsys, "device", "restart", "--confirm", "abc")
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    t = token_for(capsys, "device", "restart")
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t)
    assert obj["data"]["status"] == "sent" and writes(tmp_path / "home") == [{"op": "restart"}]
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH and len(writes(tmp_path / "home")) == 1


def test_restart_new_preview_replaces_old_token(phone, capsys, tmp_path):
    t1 = token_for(capsys, "device", "restart")
    t2 = token_for(capsys, "device", "restart")
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t1)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t2)
    assert obj["ok"]


def test_restart_token_expires(phone, capsys, tmp_path, monkeypatch):
    t = token_for(capsys, "device", "restart")
    real = time.time
    monkeypatch.setattr(actions.time, "time", lambda: real() + actions.PENDING_TTL_SECONDS + 1)
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t)
    assert obj["error"]["code"] == errors.TOKEN_EXPIRED and writes(tmp_path / "home") == []
    # Expired tokens are used up too.
    monkeypatch.setattr(actions.time, "time", real)
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t)
    assert obj["error"]["code"] == errors.CONFIRM_MISMATCH


def test_restart_failure(phone, capsys, tmp_path):
    t = token_for(capsys, "device", "restart")
    phone(variant(tmp_path, "WRITE_FAILS", base=USAGE))
    _, obj = run_cli(capsys, "device", "restart", "--confirm", t)
    assert obj["error"]["code"] == errors.WRITE_FAILED and "doctor" in obj["error"]["fix"]
