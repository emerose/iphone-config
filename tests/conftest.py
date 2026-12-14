"""Shared test helpers: the fake phone, the CLI's one-JSON-object contract, the fake
phone's write log, fixture variants and a throwaway repo for the store's repo guard.

Plain helpers (``run_cli``, ``assert_envelope``, ``writes``, ``variant``, ``token_for``)
are imported with ``from conftest import ...``; ``fake_phone`` and ``repo`` are
fixtures. Nothing here reaches a real phone.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from iphonectl import cli, device, store

FIXTURES = Path(__file__).parent / "fixtures"
MAIN = FIXTURES / "main"
UDID = "00000000-0000000000000000"
ENVELOPE_KEYS = {"ok", "data", "error"}


def assert_envelope(code: int, out: str) -> dict:
    """Check one command's stdout against the contract and return the parsed object:
    exactly one JSON line holding ``ok``, ``data`` and ``error`` and nothing else; exit
    status 0 exactly when ``ok``; on an error, a non-empty ``code``, ``message`` and
    ``fix`` the agent can relay."""
    lines = out.splitlines()
    assert len(lines) == 1 and out.endswith("\n"), f"expected exactly one JSON line, got {out!r}"
    obj = json.loads(lines[0])
    assert isinstance(obj, dict) and set(obj) == ENVELOPE_KEYS, obj
    assert isinstance(obj["ok"], bool), obj
    assert (code == 0) == obj["ok"], (code, obj)
    if obj["ok"]:
        assert obj["error"] is None, obj
    else:
        assert obj["data"] is None, obj
        err = obj["error"]
        assert isinstance(err, dict), obj
        for key in ("code", "message", "fix"):
            assert isinstance(err.get(key), str) and err[key].strip(), (key, err)
    return obj


def run_cli(capsys, *argv: str) -> tuple[int, dict]:
    """Run one command through ``cli.main``; returns the exit status and the checked
    JSON object."""
    code = cli.main([str(a) for a in argv])
    return code, assert_envelope(code, capsys.readouterr().out)


def token_for(capsys, *argv: str) -> str:
    """Preview a write (the command without ``--confirm``) and return its token."""
    code, obj = run_cli(capsys, *argv)
    assert code == 0, obj
    assert obj["data"]["written"] is False
    return obj["data"]["token"]


def writes(home: Path, udid: str | None = None) -> list[dict]:
    """The fake phone's write log under ``home``, oldest first: one phone's, or every
    phone's when ``udid`` is None."""
    root = home / ".fake-device"
    logs = [root / udid / "writes.jsonl"] if udid else sorted(root.glob("*/writes.jsonl"))
    return [json.loads(x) for p in logs if p.is_file() for x in p.read_text().splitlines()]


def variant(tmp_path: Path, *markers: str, base: Path = MAIN) -> Path:
    """A fixture directory that reuses ``base`` and adds empty marker files (for
    example ``WRITE_FAILS``). Each call makes a new directory."""
    d = tmp_path / "-".join(("fx", *markers))
    n = 1
    while d.exists():
        n += 1
        d = tmp_path / "-".join(("fx", *markers, str(n)))
    d.mkdir(parents=True)
    (d / "base").write_text(str(base))
    for m in markers:
        (d / m).touch()
    return d


@pytest.fixture
def fake_phone(monkeypatch, tmp_path):
    """Use the fake phone with the store at ``tmp_path/home``.

    Returns ``use(fixture=MAIN) -> home``: call it to pick the fixture, and again to
    switch fixture mid-test (the store stays). The Mac's free space comes from the fake
    session unless a test sets ``IPHONECTL_FAKE_FREE_GB``."""
    home = tmp_path / "home"
    monkeypatch.delenv(device.FAKE_FREE_ENV, raising=False)

    def use(fixture: Path = MAIN) -> Path:
        monkeypatch.setenv(device.FAKE_ENV, str(fixture))
        monkeypatch.setenv(store.HOME_ENV, str(home))
        return home

    return use


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """A throwaway checkout (``.git`` and ``docs/SPEC.md``) standing in for this repo, so
    a guard failure can never leave device data in the real tree."""
    r = tmp_path / "repo"
    (r / ".git").mkdir(parents=True)
    (r / "docs").mkdir()
    (r / "docs" / "SPEC.md").write_text("spec\n")
    monkeypatch.setattr(store, "REPO_ROOT", r)
    return r
