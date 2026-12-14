"""store.py: snapshot save, list, load, latest; paths; the repo guard; atomic,
never-overwriting writes for device data.

The repo-guard tests use a throwaway "repo" under tmp_path (the ``repo`` fixture
monkeypatches ``store.REPO_ROOT``), so nothing is created in the real checkout.
"""

from __future__ import annotations

import errno
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import MAIN, UDID, run_cli
from iphonectl import errors, store
from iphonectl.errors import IphoneError

RAW = [[{"displayIdentifier": "a", "iconModDate": datetime(2026, 1, 1, 1, 1, 1, 500000)}], []]


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    return tmp_path / "home"


def save(sid: str, time: str, raw=RAW):
    return store.save_snapshot(
        "U1", sid, raw, {"snapshot": sid}, {"apps": {}}, {"time": time, "name": "Phone"}
    )


def test_root_from_env(home):
    assert store.root() == home


def test_default_root(monkeypatch):
    monkeypatch.delenv(store.HOME_ENV)
    assert store.root().parts[-3:] == ("Library", "Application Support", "iphone-config")


def test_subdirs_created(home):
    for fn, name in [
        (store.icons_dir, "icons"),
        (store.previews_dir, "previews"),
        (store.snapshots_dir, "snapshots"),
    ]:
        p = fn("U1")
        assert p == home / "U1" / name and p.is_dir()


def test_snapshot_id_format():
    sid = store.new_snapshot_id(RAW, datetime(2026, 12, 6, 13, 4, 1, tzinfo=UTC))
    assert sid == f"20261206T130401Z-{store.raw_hash(RAW)[:8]}"


def test_save_load_roundtrip(home):
    p = save("20260101T000000Z-aaaaaaaa", "2026-01-01T00:00:00+00:00")
    assert {f.name for f in p.iterdir()} == {
        "raw.plist",
        "layout.json",
        "sidecar.plist",
        "meta.json",
    }
    snap = store.load_snapshot("20260101T000000Z-aaaaaaaa")
    assert snap["raw"] == RAW  # microseconds survive the binary plist
    assert snap["udid"] == "U1"
    assert snap["layout"] == {"snapshot": "20260101T000000Z-aaaaaaaa"}
    assert snap["sidecar"] == {"apps": {}}
    assert snap["meta"]["raw_sha256"] == store.raw_hash(RAW)
    assert snap["meta"]["name"] == "Phone"


def test_list_and_latest(home):
    assert store.list_snapshots("U1") == [] and store.latest_snapshot_id("U1") is None
    save("20260102T000000Z-bbbbbbbb", "2026-01-02T00:00:00+00:00")
    save("20260101T000000Z-aaaaaaaa", "2026-01-01T00:00:00+00:00")
    (home / "U1" / "snapshots" / ".junk.tmp").mkdir()
    ids = [m["id"] for m in store.list_snapshots("U1")]
    assert ids == ["20260101T000000Z-aaaaaaaa", "20260102T000000Z-bbbbbbbb"]
    assert store.latest_snapshot_id("U1") == "20260102T000000Z-bbbbbbbb"
    assert store.list_devices() == ["U1"]


def test_missing_snapshot_is_not_found():
    with pytest.raises(IphoneError) as e:
        store.load_snapshot("20990101T000000Z-deadbeef")
    assert e.value.code == errors.NOT_FOUND and e.value.fix


def test_bad_ids_rejected():
    with pytest.raises(IphoneError):
        store.snapshot_path("U1", "../escape")
    with pytest.raises(IphoneError):
        store.device_dir("../x")


def test_device_data_paths(home):
    """Where backups, files and logs go in the store, and the stamp that names them."""
    assert store.backups_dir(UDID) == home / UDID / "backups"
    assert store.backup_progress_file(UDID) == home / UDID / "backups" / "progress.json"
    assert store.files_dir(UDID) == home / UDID / "files"
    assert store.crashes_dir(UDID) == home / UDID / "logs" / "crashes"
    assert store.syslog_dir(UDID) == home / UDID / "logs" / "syslog"
    assert (home / UDID / "logs").is_dir()
    assert store.stamp(datetime(2026, 12, 6, 13, 4, 1, tzinfo=UTC)) == "20261206T130401Z"


# --------------------------------------------------------------------------- repo guard


def refused(fn, *a) -> IphoneError:
    with pytest.raises(IphoneError) as e:
        fn(*a)
    assert e.value.code == errors.BAD_INPUT and e.value.fix
    return e.value


# --------------------------------------------------------------------------- guard_destination


def test_the_real_root_is_this_checkout():
    """Without the monkeypatch: REPO_ROOT is this checkout and the guard is on for it.
    Nothing is created; guard_destination only resolves the path."""
    checkout = Path(__file__).resolve().parents[1]
    assert checkout == store.REPO_ROOT
    assert store.is_this_repo()
    refused(store.guard_destination, checkout / "tests" / "x")
    assert not (checkout / "tests" / "x").exists()


def test_guard_refuses_paths_in_the_repo(repo):
    for p in (repo, repo / "tests" / "x", repo / "skill"):
        refused(store.guard_destination, p)
    assert not (repo / "tests").exists()


def test_guard_allows_private_and_outside(repo, tmp_path):
    assert store.guard_destination(repo / "private" / "pulls") == (repo / "private" / "pulls")
    assert store.guard_destination(tmp_path / "elsewhere") == (tmp_path / "elsewhere").resolve()


def test_guard_resolves_links_and_relative_paths(repo, tmp_path, monkeypatch):
    link = tmp_path / "innocent"
    link.symlink_to(repo)
    refused(store.guard_destination, link / "sub")
    monkeypatch.chdir(repo)
    refused(store.guard_destination, "tests/leak")
    refused(store.guard_destination, "private/../tests")
    assert store.guard_destination("private/x") == (repo / "private" / "x").resolve()


@pytest.mark.parametrize("bad", ["", "   ", "a\0b"])
def test_guard_rejects_empty_and_nul(repo, bad):
    refused(store.guard_destination, bad)


def test_guard_is_off_for_an_installed_copy(repo, tmp_path):
    (repo / ".git").rmdir()  # not a checkout: an installed copy of the skill
    assert store.guard_destination(repo / "x") == (repo / "x").resolve()


@pytest.mark.parametrize("argv", [("layout", "read"), ("layout", "preview")])
def test_a_refused_out_reads_and_saves_nothing(fake_phone, repo, monkeypatch, capsys, argv):
    """`--out` into the repo is refused before the phone is read: no snapshot, no icon
    cache, nothing in the store, so "Nothing was written." holds."""
    from iphonectl import device

    home = fake_phone(MAIN)

    def no_phone(*a, **k):
        raise AssertionError("the phone was read before the --out guard")

    monkeypatch.setattr(device, "open_session", no_phone)
    code, obj = run_cli(capsys, *argv, "--out", repo / "docs" / "zz.out")
    err = obj["error"]
    assert code == 1 and err["code"] == errors.BAD_INPUT and err["fix"]
    assert "Nothing was written" in err["message"]
    assert not (repo / "docs" / "zz.out").exists()
    assert not home.exists() or not any(p.is_file() for p in home.rglob("*"))


# --------------------------------------------------------------------------- store root


def test_store_in_the_repo_refuses_every_device_data_folder(repo, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(repo / "tests" / "tmpstore"))
    for fn in (
        store.backups_dir,
        store.files_dir,
        store.crashes_dir,
        store.syslog_dir,
    ):
        e = refused(fn, UDID)
        assert store.HOME_ENV in e.fix
    assert not (repo / "tests").exists()


def test_store_under_private_is_allowed(repo, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(repo / "private" / "store"))
    assert store.files_dir(UDID).is_dir()


def test_store_through_a_link_into_the_repo_is_refused(repo, tmp_path, monkeypatch):
    link = tmp_path / "home-link"
    link.symlink_to(repo / "tests", target_is_directory=True)
    (repo / "tests").mkdir()
    monkeypatch.setenv(store.HOME_ENV, str(link))
    refused(store.syslog_dir, UDID)


# --------------------------------------------------------------------------- write_new_file


def test_write_new_file_writes_and_leaves_no_temp(tmp_path):
    p = tmp_path / "a.bin"
    store.write_new_file(p, b"data")
    assert p.read_bytes() == b"data"
    assert [x.name for x in tmp_path.iterdir()] == ["a.bin"]


def test_write_new_file_never_overwrites(tmp_path):
    p = tmp_path / "a"
    p.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        store.write_new_file(p, b"theirs")
    assert p.read_bytes() == b"mine"
    assert [x.name for x in tmp_path.iterdir()] == ["a"]


def test_write_new_file_never_follows_a_link(tmp_path):
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a").symlink_to(victim)
    with pytest.raises(FileExistsError):
        store.write_new_file(tmp_path / "d" / "a", b"x")
    assert victim.read_bytes() == b"keep"
    dangling = tmp_path / "d" / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    with pytest.raises(FileExistsError):
        store.write_new_file(dangling, b"x")
    assert not (tmp_path / "nowhere").exists()


def test_write_failure_leaves_nothing(tmp_path, monkeypatch):
    def boom(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.os, "fsync", boom)
    with pytest.raises(OSError):
        store.write_new_file(tmp_path / "a", b"x" * 10)
    assert list(tmp_path.iterdir()) == []


def test_volume_without_hard_links_falls_back(tmp_path, monkeypatch):
    def no_link(*a, **k):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(store.os, "link", no_link)
    store.write_new_file(tmp_path / "a", b"ok")
    assert (tmp_path / "a").read_bytes() == b"ok"
    assert [x.name for x in tmp_path.iterdir()] == ["a"]
    with pytest.raises(FileExistsError):
        store.write_new_file(tmp_path / "a", b"again")
    assert (tmp_path / "a").read_bytes() == b"ok"


def test_fallback_failure_removes_only_its_own_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        store.os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "no"))
    )
    real_fsync = os.fsync
    calls = {"n": 0}

    def second_fails(fd):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(store.os, "fsync", second_fails)
    with pytest.raises(OSError):
        store.write_new_file(tmp_path / "a", b"x")
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------- write_replace


def test_write_replace_replaces_and_leaves_no_temp(tmp_path):
    p = tmp_path / "a.json"
    p.write_bytes(b"old")
    store.write_replace(p, b"new")
    assert p.read_bytes() == b"new"
    assert [x.name for x in tmp_path.iterdir()] == ["a.json"]


def test_write_replace_failure_keeps_the_old_file(tmp_path, monkeypatch):
    p = tmp_path / "a.json"
    p.write_bytes(b"old")

    def boom(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.os, "fsync", boom)
    with pytest.raises(OSError):
        store.write_replace(p, b"new")
    assert p.read_bytes() == b"old"
    assert [x.name for x in tmp_path.iterdir()] == ["a.json"]


# --------------------------------------------------------------------------- --out, drafts, store


def _refused(obj: dict) -> None:
    assert not obj["ok"] and obj["error"]["code"] == errors.BAD_INPUT
    assert "private/" in obj["error"]["fix"]


@pytest.fixture
def phone(fake_phone, repo):
    fake_phone(MAIN)
    return repo


def test_layout_read_out_into_the_repo_is_refused(phone, capsys, monkeypatch):
    repo = phone
    _, obj = run_cli(capsys, "layout", "read", "--out", str(repo / "docs" / "x.json"))
    _refused(obj)
    assert "--out" in obj["error"]["fix"]
    monkeypatch.chdir(repo)
    for rel in ("private/../docs/x.json", "draft.json"):
        _, obj = run_cli(capsys, "layout", "read", "--out", rel)
        _refused(obj)
    assert sorted(p.name for p in repo.iterdir()) == [".git", "docs"]
    assert [p.name for p in (repo / "docs").iterdir()] == ["SPEC.md"]
    _, obj = run_cli(capsys, "layout", "read", "--out", "private/draft.json")
    assert obj["ok"] and Path(obj["data"]["out"]) == (repo / "private" / "draft.json").resolve()
    assert json.loads((repo / "private" / "draft.json").read_text())["snapshot"]


def test_layout_edit_refuses_a_draft_in_the_repo(phone, capsys, tmp_path):
    repo = phone
    _, obj = run_cli(capsys, "layout", "read", "--out", str(tmp_path / "d.json"))
    leak = repo / "docs" / "d.json"
    leak.write_text((tmp_path / "d.json").read_text())
    before = leak.read_text()
    _, obj = run_cli(capsys, "layout", "edit", str(leak), "rename-folder", "folder:5.1", "X")
    _refused(obj)
    assert leak.read_text() == before


def test_preview_out_into_the_repo_is_refused(phone, capsys, tmp_path):
    repo = phone
    run_cli(capsys, "layout", "read")
    _, obj = run_cli(capsys, "layout", "preview", "--out", str(repo / "docs" / "p.html"))
    _refused(obj)
    assert not (repo / "docs" / "p.html").exists()
    _, obj = run_cli(capsys, "layout", "preview", "--out", str(repo / "private" / "p.html"))
    assert obj["ok"] and (repo / "private" / "p.html").is_file()
    _, obj = run_cli(capsys, "layout", "preview")
    path = Path(obj["data"]["path"])
    assert obj["ok"] and path.parent.name == "previews" and path.is_relative_to(tmp_path / "home")


def test_probe_dump_out_is_guarded(phone, capsys, monkeypatch):
    repo = phone
    monkeypatch.chdir(repo)
    _, obj = run_cli(capsys, "probe", "dump", "--out", "private/../tests/fixtures/x")
    _refused(obj)
    _, obj = run_cli(capsys, "probe", "dump", "--out", str(repo / "tests" / "x"))
    _refused(obj)
    assert not (repo / "tests").exists()
    _, obj = run_cli(capsys, "probe", "dump", "--out", "private/dump")
    assert obj["ok"] and (repo / "private" / "dump" / "icon_state.plist").is_file()


def test_store_in_the_repo_refuses_every_store_writer(phone, capsys, monkeypatch):
    repo = phone
    monkeypatch.setenv(store.HOME_ENV, str(repo / "store"))
    for fn in (store.icons_dir, store.previews_dir, store.snapshots_dir):
        refused(fn, UDID)
    refused(store.append_history, UDID, {"op": "x"})
    refused(store.save_snapshot, UDID, "20260101T000000Z-00000000", [], {}, {}, {})
    from iphonectl import actions

    refused(actions.log, UDID, {"op": "x"})
    refused(actions.issue, UDID, "k", "fp")
    _, obj = run_cli(capsys, "layout", "read")
    assert obj["error"]["code"] == errors.BAD_INPUT and store.HOME_ENV in obj["error"]["fix"]
    assert not (repo / "store").exists()
