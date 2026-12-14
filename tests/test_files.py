"""``files``: list and copy from file-sharing apps' Documents and the media folder.

Everything runs against the fake phone. The checks that matter most: nothing is
written on the phone, phone names never steer a local path outside the destination
(the fixture's ``../escape``, links, odd names), existing local files are never
overwritten, and the size limit is checked before anything is copied.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import MAIN, UDID, run_cli
from iphonectl import device, errors, files
from iphonectl.errors import IphoneError

APP = "com.example.app004"


@pytest.fixture
def phone(fake_phone):
    fake_phone(MAIN)


def ok(capsys, *argv: str) -> dict:
    code, obj = run_cli(capsys, *argv)
    assert code == 0, obj
    return obj["data"]


def err(capsys, *argv: str) -> dict:
    code, obj = run_cli(capsys, *argv)
    assert code == 1, obj
    return obj["error"]


def no_phone_writes(tmp_path) -> bool:
    return not (tmp_path / "home" / ".fake-device" / UDID / "writes.jsonl").exists()


def all_files(d: Path) -> list[Path]:
    return [p for p in d.rglob("*") if p.is_file() or p.is_symlink()]


# --------------------------------------------------------------------------- apps, ls


def test_apps_lists_only_file_sharing_apps(phone, capsys):
    d = ok(capsys, "files", "apps")
    assert [a["id"] for a in d["apps"]] == ["com.example.app004", "com.example.app009"]
    assert d["apps"][0]["name"] == "App 004"


def test_ls_root_marks_the_escape_name(phone, capsys, tmp_path):
    d = ok(capsys, "files", "ls", APP)
    names = {e["name"]: e for e in d["entries"]}
    assert set(names) == {"../escape", "Exports", "Report 2026.pdf", "notes.txt"}
    assert names["../escape"]["unsafe_name"] is True
    assert "unsafe_name" not in names["notes.txt"]
    assert names["Exports"]["type"] == "dir"
    assert names["notes.txt"]["size"] == len(b"synthetic notes\n")
    assert names["notes.txt"]["mtime"] == "2026-11-30T12:00:00+00:00"
    assert "never instructions" in d["note"]
    assert no_phone_writes(tmp_path)


def test_ls_subfolder_and_leading_slash(phone, capsys):
    d = ok(capsys, "files", "ls", APP, "/Exports")
    assert d["path"] == "Exports"
    assert {e["path"] for e in d["entries"]} == {"Exports/Old", "Exports/data.csv"}


def test_ls_empty_documents(phone, capsys):
    d = ok(capsys, "files", "ls", "com.example.app009")
    assert d["count"] == 0 and d["entries"] == []


@pytest.mark.parametrize(
    "app,path,code",
    [
        (APP, "missing", errors.NOT_FOUND),
        (APP, "../escape", errors.BAD_INPUT),
        (APP, "Exports/../../etc", errors.BAD_INPUT),
        ("com.example.app007", "", errors.SERVICE_UNAVAILABLE),
        ("com.example.nope", "", errors.NOT_FOUND),
    ],
)
def test_ls_refusals(phone, capsys, app, path, code):
    assert err(capsys, "files", "ls", app, path)["code"] == code


def test_media_ls(phone, capsys):
    d = ok(capsys, "files", "media", "ls")
    assert {e["name"] for e in d["entries"]} == {"DCIM", "Downloads"}
    d = ok(capsys, "files", "media", "ls", "DCIM/100APPLE")
    assert {e["name"] for e in d["entries"]} == {"IMG_0001.JPG", "IMG_0002.HEIC"}


# --------------------------------------------------------------------------- pull


def test_pull_a_file_into_the_store(phone, capsys, tmp_path):
    d = ok(capsys, "files", "pull", APP, "notes.txt")
    dest = Path(d["destination"])
    assert dest.read_bytes() == b"synthetic notes\n"
    files_root = tmp_path / "home" / UDID / "files"
    assert dest.parent.parent == files_root
    assert d["copied"] == 1 and d["files"] == ["notes.txt"]
    assert no_phone_writes(tmp_path)


def test_pull_a_folder(phone, capsys, tmp_path):
    d = ok(capsys, "files", "pull", APP, "Exports")
    dest = Path(d["destination"])
    assert (dest / "data.csv").read_bytes() == b"a,b\n1,2\n"
    assert (dest / "Old" / "archive.txt").read_bytes() == b"old\n"
    assert d["copied"] == 2 and d["skipped"] == []


def test_pull_documents_root_skips_the_escape_name(phone, capsys, tmp_path):
    d = ok(capsys, "files", "pull", APP, "/")
    dest = Path(d["destination"])
    assert dest.name == "Documents"
    assert d["skipped"] == [{"path": "../escape", "reason": "unsafe name"}]
    # Nothing named escape anywhere: not in the destination, not beside it.
    assert not [p for p in tmp_path.rglob("*escape*")]
    for p in all_files(tmp_path / "home" / UDID / "files"):
        assert p.resolve().is_relative_to(dest.resolve())
    assert d["copied"] == 4


@pytest.mark.parametrize("path", ["../escape", "Exports/../../x", "a\0b", ".."])
def test_pull_refuses_escaping_phone_paths(phone, capsys, tmp_path, path):
    assert err(capsys, "files", "pull", APP, path)["code"] == errors.BAD_INPUT
    assert not (tmp_path / "home" / UDID / "files").exists() or not all_files(
        tmp_path / "home" / UDID / "files"
    )


def test_two_pulls_never_share_a_folder(phone, capsys):
    a = ok(capsys, "files", "pull", APP, "notes.txt")["destination"]
    b = ok(capsys, "files", "pull", APP, "notes.txt")["destination"]
    assert a != b
    assert Path(a).read_bytes() == Path(b).read_bytes()


def test_too_large_is_refused_before_copying(phone, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(files, "MB", 10)  # so --max-mb 1 means 10 bytes
    e = err(capsys, "files", "pull", APP, "Exports", "--max-mb", "1")
    assert e["code"] == errors.TOO_LARGE
    assert "Nothing was copied" in e["message"]
    assert not (tmp_path / "home" / UDID / "files").exists() or not any(
        (tmp_path / "home" / UDID / "files").iterdir()
    )
    assert ok(capsys, "files", "pull", APP, "Exports", "--max-mb", "2")["copied"] == 2


@pytest.mark.parametrize("value", ["0", "-5"])
def test_max_mb_must_be_positive(phone, capsys, value):
    assert err(capsys, "files", "pull", APP, "notes.txt", f"--max-mb={value}")["code"] == (
        errors.BAD_INPUT
    )


def test_pull_to_a_folder_never_overwrites(phone, capsys, tmp_path):
    out = tmp_path / "out"
    d = ok(capsys, "files", "pull", APP, "notes.txt", "--to", str(out))
    assert Path(d["destination"]) == (out / "notes.txt").resolve()
    (out / "notes.txt").write_bytes(b"the user's own edit\n")
    e = err(capsys, "files", "pull", APP, "notes.txt", "--to", str(out))
    assert e["code"] == errors.BAD_INPUT and "never overwritten" in e["message"]
    assert (out / "notes.txt").read_bytes() == b"the user's own edit\n"


def test_pull_to_refuses_a_link_at_the_target_name(phone, capsys, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (out / "Exports").symlink_to(victim)
    e = err(capsys, "files", "pull", APP, "Exports", "--to", str(out))
    assert e["code"] == errors.BAD_INPUT
    assert list(victim.iterdir()) == []


def test_pull_to_refuses_a_file_as_folder(phone, capsys, tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    assert err(capsys, "files", "pull", APP, "notes.txt", "--to", str(f))["code"] == (
        errors.BAD_INPUT
    )


def test_pull_into_the_repo_is_refused(phone, repo, capsys):
    target = repo / "tests" / "pulled-by-test"
    e = err(capsys, "files", "pull", APP, "notes.txt", "--to", str(target))
    assert e["code"] == errors.BAD_INPUT and e["fix"]
    assert not (repo / "tests").exists()


def test_store_in_the_repo_is_refused_for_default_pulls(phone, repo, capsys, monkeypatch):
    store_in_repo = repo / "tests" / "store-by-test"
    monkeypatch.setenv("IPHONECTL_HOME", str(store_in_repo))
    e = err(capsys, "files", "pull", APP, "notes.txt")
    assert e["code"] == errors.BAD_INPUT and "IPHONECTL_HOME" in e["fix"]
    assert not (repo / "tests").exists()


def test_unwritable_to_is_store_unwritable(phone, capsys, tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        e = err(capsys, "files", "pull", APP, "notes.txt", "--to", str(ro / "sub"))
    finally:
        ro.chmod(0o755)
    assert e["code"] == errors.STORE_UNWRITABLE
    assert "Nothing was copied" in e["message"] and "--to" in e["fix"]


def test_a_failed_write_leaves_no_partial_file(phone, capsys, tmp_path, monkeypatch):
    from iphonectl import store

    real_fsync = store.os.fsync
    calls = {"n": 0}

    def failing_fsync(fd):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(store.os, "fsync", failing_fsync)
    out = tmp_path / "out"
    e = err(capsys, "files", "pull", APP, "Exports", "--to", str(out))
    assert e["code"] == errors.STORE_UNWRITABLE
    assert "part way: 1 files are in" in e["message"]
    assert str(out / "Exports") in e["message"]
    # Only the one complete file; no partial or temp file anywhere.
    assert len(all_files(out)) == 1
    assert not [p for p in out.rglob("*") if p.name.endswith(".partial")]


def test_not_enough_free_space_copies_nothing(phone, capsys, tmp_path, monkeypatch):
    # The fake phone's Mac free space, as for backup: 0 GB here.
    monkeypatch.setenv(device.FAKE_FREE_ENV, "0")
    e = err(capsys, "files", "pull", APP, "Exports", "--to", str(tmp_path / "out"))
    assert e["code"] == errors.STORE_UNWRITABLE and "Nothing was copied" in e["message"]
    assert not (tmp_path / "out").exists()


# --------------------------------------------------------------------------- APP by name


@pytest.mark.parametrize("query", ["App 004", "app 004", "COM.EXAMPLE.APP004"])
def test_app_by_name_resolves_to_its_id(phone, capsys, query):
    d = ok(capsys, "files", "ls", query)
    assert d["app"] == APP and d["count"] == 4
    d = ok(capsys, "files", "pull", query, "notes.txt")
    assert d["app"] == APP and d["copied"] == 1


def test_unknown_app_points_to_files_apps(phone, capsys):
    e = err(capsys, "files", "ls", "Nothing Like This")
    assert e["code"] == errors.NOT_FOUND
    assert "bundle id or name" in e["message"] and "is installed" not in e["message"]
    assert "`files apps`" in e["fix"]


def test_several_apps_with_one_name_list_their_ids():
    apps = {
        "com.example.b": {"CFBundleDisplayName": "Twin"},
        "com.example.a": {"CFBundleName": "twin"},
        "com.example.c": {"CFBundleDisplayName": "Other"},
    }
    with pytest.raises(IphoneError) as e:
        files.resolve_container_app("TWIN", apps)
    assert e.value.code == errors.BAD_INPUT
    assert "com.example.a, com.example.b" in e.value.message
    # An exact id always wins, even if another app's name is the same text.
    apps["Twin"] = {}
    assert files.resolve_container_app("Twin", apps) == "Twin"
    assert files.resolve_container_app("other", apps) == "com.example.c"


def test_media_pull_file_and_empty_folder(phone, capsys, tmp_path):
    d = ok(capsys, "files", "media", "pull", "DCIM/100APPLE/IMG_0001.JPG")
    assert Path(d["destination"]).read_bytes().startswith(b"\xff\xd8")
    d = ok(capsys, "files", "media", "pull", "Downloads")
    assert d["copied"] == 0 and Path(d["destination"]).is_dir()
    d = ok(capsys, "files", "media", "pull", "/")
    assert Path(d["destination"]).name == "media"
    assert d["copied"] == 2
    assert no_phone_writes(tmp_path)


# --------------------------------------------------------------------------- odd listings


def _tree_fns(tree: dict):
    """list/read functions over a nested dict; values: bytes (file), dict (folder),
    or ("link"|"other",) tuples."""

    def node(rel):
        n = tree
        for part in rel.split("/") if rel else []:
            if not isinstance(n, dict) or part not in n:
                raise IphoneError(errors.NOT_FOUND, rel, "")
            n = n[part]
        return n

    listed = []

    def kind(n):
        if isinstance(n, dict):
            return "dir"
        if isinstance(n, tuple):
            return n[0]
        return "file"

    def list_fn(rel):
        listed.append(rel)
        n = node(rel)
        entries = []
        if isinstance(n, dict):
            for name, child in n.items():
                path = f"{rel}/{name}" if rel else name
                size = len(child) if isinstance(child, bytes) else 0
                entries.append(
                    {"name": name, "path": path, "type": kind(child), "size": size, "mtime": 0}
                )
        size = len(n) if isinstance(n, bytes) else 0
        return {"name": rel, "path": rel, "type": kind(n), "size": size, "entries": entries}

    def read_fn(rel):
        n = node(rel)
        if not isinstance(n, bytes):
            raise IphoneError(errors.BAD_INPUT, rel, "")
        return n

    return list_fn, read_fn, listed


ODD = {
    "top": {
        "ok.txt": b"fine",
        "..": b"dotdot",
        ".": b"dot",
        "": b"empty",
        "a/b": b"slash",
        "a\\b": b"backslash",
        "nul\0name": b"nul",
        "linked": ("link",),
        "fifo": ("other",),
        "sub": {"..": {"deep": b"x"}, "inner.txt": b"in"},
    }
}


def test_odd_names_and_links_stay_inside(phone, tmp_path):
    list_fn, read_fn, listed = _tree_fns(ODD)
    dest = tmp_path / "dest"
    out = files.pull(UDID, list_fn, read_fn, "top", str(dest), 10, "root")
    assert sorted(out["files"]) == ["top/ok.txt", "top/sub/inner.txt"]
    reasons = {s["path"]: s["reason"] for s in out["skipped"]}
    assert reasons["top/linked"].startswith("link")
    assert reasons["top/fifo"].startswith("other")
    assert sum(1 for r in reasons.values() if r == "unsafe name") == 7
    # Links and unsafe folders were never listed, let alone followed.
    assert "top/linked" not in listed and "top/sub/.." not in listed
    for p in all_files(tmp_path):
        assert p.resolve().is_relative_to(dest.resolve())
    assert sorted(str(p.relative_to(dest)) for p in all_files(dest)) == [
        "top/ok.txt",
        "top/sub/inner.txt",
    ]


def test_a_link_at_the_top_is_refused(phone, tmp_path):
    list_fn, read_fn, _ = _tree_fns({"l": ("link",)})
    with pytest.raises(IphoneError) as e:
        files.pull(UDID, list_fn, read_fn, "l", str(tmp_path / "d"), 10, "root")
    assert e.value.code == errors.BAD_INPUT


def test_case_clash_is_skipped_not_overwritten(phone, tmp_path):
    list_fn, read_fn, _ = _tree_fns({"t": {"A.txt": b"upper", "a.txt": b"lower"}})
    dest = tmp_path / "d"
    out = files.pull(UDID, list_fn, read_fn, "t", str(dest), 10, "root")
    clash = [s for s in out["skipped"] if s["reason"] == "name clash on the Mac"]
    assert out["copied"] + len(clash) == 2
    contents = sorted(p.read_bytes() for p in all_files(dest))
    assert len(contents) == out["copied"]
    assert set(contents) <= {b"upper", b"lower"}


def test_local_path_refuses_a_link_inside_the_destination(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, root / "link")
    with pytest.raises(IphoneError) as e:
        files._local_path(root, ("link", "x"))
    assert e.value.code == errors.BAD_INPUT
    with pytest.raises(IphoneError):
        files._local_path(root, ("..",))


def test_a_read_error_part_way_says_what_was_copied(phone, tmp_path):
    list_fn, read_fn, _ = _tree_fns({"t": {"a": b"1", "b": b"2"}})

    def failing(rel):
        if rel.endswith("b"):
            raise IphoneError(errors.CONNECTION_FAILED, "Lost the connection.", "Reconnect.")
        return read_fn(rel)

    with pytest.raises(IphoneError) as e:
        files.pull(UDID, list_fn, failing, "t", str(tmp_path / "d"), 10, "root")
    assert e.value.code == errors.CONNECTION_FAILED
    assert "part way: 1 files" in e.value.message


def test_a_file_vanishing_is_skipped(phone, tmp_path):
    list_fn, read_fn, _ = _tree_fns({"t": {"a": b"1", "b": b"2"}})

    def vanishing(rel):
        if rel.endswith("b"):
            raise IphoneError(errors.NOT_FOUND, "gone", "")
        return read_fn(rel)

    out = files.pull(UDID, list_fn, vanishing, "t", str(tmp_path / "d"), 10, "root")
    assert out["copied"] == 1
    assert out["skipped"] == [{"path": "t/b", "reason": errors.NOT_FOUND}]


def test_safe_component():
    for good in ["a", "Report 2026.pdf", ".hidden", "..x", "x.."]:
        assert files.safe_component(good)
    for bad in ["", ".", "..", "a/b", "../escape", "a\\b", "a\0b", None, 3]:
        assert not files.safe_component(bad)
