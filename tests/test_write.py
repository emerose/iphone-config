"""write.py: validate, apply and restore against the fake phone.

The fake phone persists writes under IPHONECTL_HOME, so a later command reads back what
an earlier one wrote. Fixture markers simulate a failed write (WRITE_FAILS) and iOS
reflowing icons after a write (REFLOW).
"""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest
from conftest import FIXTURES, MAIN, UDID, run_cli, variant
from iphonectl import confirm, device, errors, layout, store, write

OTHER = "11111111-1111111111111111"


@pytest.fixture
def env(fake_phone, tmp_path, monkeypatch):
    fake_phone(MAIN)
    monkeypatch.setenv(write.SETTLE_ENV, "0")
    return tmp_path


def read_draft(capsys, tmp_path, name="draft.json", *extra):
    path = tmp_path / name
    code, out = run_cli(capsys, *extra, "layout", "read", "--out", str(path))
    assert code == 0, out
    return path, json.loads(path.read_text())


def save(path: Path, draft: dict) -> None:
    path.write_text(json.dumps(draft, indent=1))


def move_first_app_to_front(draft: dict) -> str:
    """Move the first bare app on page 2 to the front of the last page, which has room.
    Returns its id."""
    app = next(x for x in draft["pages"][1] if isinstance(x, str))
    draft["pages"][1].remove(app)
    draft["pages"][-1].insert(0, app)
    return app


def fake_state_file(udid: str = UDID) -> Path:
    return store.root() / ".fake-device" / udid / "icon_state.plist"


def writes_log(udid: str = UDID) -> Path:
    return store.root() / ".fake-device" / udid / "writes.jsonl"


def phone_state(capsys) -> list:
    session = device.open_session()
    return session.icon_state()


# ---- guards in device.py


@pytest.mark.parametrize("bad", [None, [], [[]], [[], []], [[1]], "x", [["a"]], [{"a": 1}]])
def test_check_writable_state_refuses_empty_or_malformed(bad):
    with pytest.raises(errors.IphoneError):
        device.check_writable_state(bad)


def test_raw_items_ignores_folders_but_not_items():
    a = {"displayIdentifier": "a"}
    b = {"displayIdentifier": "b"}
    folder = {"listType": "folder", "displayName": "F", "iconLists": [[b]]}
    assert write.raw_items([[a], [folder]]) == write.raw_items([[b, a]])
    assert write.raw_items([[a]]) != write.raw_items([[a, a]])


# ---- validate


def test_validate_ok_and_stale(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(capsys, "layout", "validate", str(path))
    assert code == 0 and out["data"]["ok"] and not out["data"]["stale"]

    # The phone changes and is read again: the draft is now stale.
    state = phone_state(capsys)
    state[1].reverse()
    fake_state_file().parent.mkdir(parents=True, exist_ok=True)
    fake_state_file().write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))
    run_cli(capsys, "layout", "read")
    code, out = run_cli(capsys, "layout", "validate", str(path))
    assert code == 0 and not out["data"]["ok"] and out["data"]["stale"]


# ---- apply refusals: nothing written


def test_apply_needs_a_confirm_token(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(capsys, "layout", "apply", str(path))
    assert code == 1 and out["error"]["code"] == errors.CONFIRM_REQUIRED
    assert not writes_log().exists()


def test_apply_rejects_a_token_for_another_version_of_the_draft(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    token = confirm.apply_token(draft)
    draft["pages"][0].reverse()  # edited after review
    save(path, draft)
    code, out = run_cli(capsys, "layout", "apply", str(path), "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.CONFIRM_MISMATCH
    assert not writes_log().exists()


def test_apply_rejects_an_invalid_draft(env, capsys):
    path, draft = read_draft(capsys, env)
    dropped = next(x for x in draft["pages"][1] if isinstance(x, str))
    draft["pages"][1].remove(dropped)
    save(path, draft)
    token = confirm.apply_token(draft)
    code, out = run_cli(capsys, "layout", "apply", str(path), "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.INVALID_DRAFT
    assert dropped in out["error"]["message"]
    assert not writes_log().exists()


def test_apply_rejects_a_stale_draft(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    state = phone_state(capsys)
    state[2].reverse()
    fake_state_file().parent.mkdir(parents=True, exist_ok=True)
    fake_state_file().write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))
    run_cli(capsys, "layout", "read")  # a newer snapshot exists
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.STALE_DRAFT


def test_apply_rejects_when_the_phone_changed_without_a_new_read(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    state = phone_state(capsys)
    state[2].reverse()
    fake_state_file().parent.mkdir(parents=True, exist_ok=True)
    fake_state_file().write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.PHONE_CHANGED
    assert not writes_log().exists()


def test_apply_rejects_another_phone(env, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(FIXTURES / "two-phones"))
    path, draft = read_draft(capsys, env, "draft.json", "--udid", UDID)
    move_first_app_to_front(draft)
    save(path, draft)
    token = confirm.apply_token(draft)
    code, out = run_cli(capsys, "--udid", OTHER, "layout", "apply", str(path), "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.WRONG_DEVICE
    assert not writes_log(OTHER).exists() and not writes_log(UDID).exists()


def test_apply_aborts_if_the_snapshot_cannot_be_saved(env, capsys, monkeypatch):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(write.layout_cmds, "snapshot_state", broken)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.SNAPSHOT_FAILED
    assert not writes_log().exists()


# ---- apply: the write


def test_apply_writes_reads_back_and_records(env, capsys):
    path, draft = read_draft(capsys, env)
    before_id = draft["snapshot"]
    app = move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0, out
    d = out["data"]
    assert d["written"] and d["verified"] and d["differences"] == []
    assert d["before_snapshot"] == before_id and d["after_snapshot"] != before_id
    assert d["undo"] == f"layout restore {before_id}"
    assert len(writes_log().read_text().splitlines()) == 1

    code, out = run_cli(capsys, "layout", "read")
    assert out["data"]["snapshot"] == d["after_snapshot"] and out["data"]["reused"]
    assert out["data"]["layout"]["pages"][-1][0] == app

    hist = store.read_history(UDID)
    assert [h["status"] for h in hist] == ["writing", "verified"]
    code, out = run_cli(capsys, "layout", "snapshots")
    assert out["data"]["history"][-1]["after"] == d["after_snapshot"]


def test_apply_accepts_abbreviated_opaque_items_and_moves_a_widget(env, capsys):
    path, draft = read_draft(capsys, env)
    page2 = draft["pages"][1]
    widget = next(x for x in page2 if isinstance(x, dict) and x.get("kind") == "widget")
    page2.remove(widget)
    page2.append({"opaque": widget["opaque"]})
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0 and out["data"]["verified"], out


def test_apply_of_an_unchanged_draft_writes_nothing(env, capsys):
    path, draft = read_draft(capsys, env)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0 and out["data"]["written"] is False
    assert "hidden_pages" not in out["data"]  # nothing was written
    assert not writes_log().exists()


def test_a_failed_write_is_reported_and_not_retried(env, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(variant(env, "WRITE_FAILS")))
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.WRITE_FAILED
    assert "Do not retry" in out["error"]["fix"] and "layout restore" in out["error"]["fix"]
    assert [h["status"] for h in store.read_history(UDID)] == ["writing", "failed"]
    assert not fake_state_file().exists()  # the simulated phone kept its state


def test_reflow_after_write_is_reported_not_fixed(env, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(variant(env, "REFLOW")))
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0
    d = out["data"]
    assert d["written"] and not d["verified"] and d["differences"] and d["note"]
    assert store.read_history(UDID)[-1]["status"] == "differs"


def test_an_ignored_write_is_reported_as_differing(env, capsys, monkeypatch):
    # WRITE_IGNORED: the phone takes the write but keeps its layout.
    monkeypatch.setenv(device.FAKE_ENV, str(variant(env, "WRITE_IGNORED")))
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0, out
    d = out["data"]
    assert d["written"] and not d["verified"] and d["differences"]
    assert store.read_history(UDID)[-1]["status"] == "differs"
    assert not fake_state_file().exists()  # nothing changed on the simulated phone
    assert json.loads(writes_log().read_text())["op"] == "set_icon_state"


# ---- restore


def test_restore_shows_changes_then_writes_with_the_token(env, capsys):
    path, draft = read_draft(capsys, env)
    original = phone_state(capsys)
    move_first_app_to_front(draft)
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    before_id = out["data"]["before_snapshot"]

    code, out = run_cli(capsys, "layout", "restore", before_id)
    assert code == 0 and out["data"]["written"] is False and out["data"]["token"]
    assert out["data"]["diff"]["moves"] or out["data"]["diff"]["reordered"]
    assert len(writes_log().read_text().splitlines()) == 1  # only the apply
    token = out["data"]["token"]

    code, out = run_cli(capsys, "layout", "restore", before_id, "--confirm", token)
    assert code == 0 and out["data"]["written"] and out["data"]["verified"], out
    assert phone_state(capsys) == original
    assert [h["op"] for h in store.read_history(UDID)] == ["apply"] * 2 + ["restore"] * 2


def test_every_home_screen_write_says_hidden_pages_show_again(env, capsys):
    """Icon state cannot mark hidden pages, and a write shows them again (seen on the
    spare), so the apply result, the restore preview and the restore result say so."""
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    token = confirm.apply_token(draft)
    code, out = run_cli(capsys, "layout", "apply", str(path), "--confirm", token)
    assert code == 0 and out["data"]["hidden_pages"] == layout.HIDDEN_PAGES_NOTE
    before_id = out["data"]["before_snapshot"]

    code, out = run_cli(capsys, "layout", "restore", before_id)
    assert code == 0 and out["data"]["hidden_pages"] == layout.HIDDEN_PAGES_NOTE
    code, out = run_cli(capsys, "layout", "restore", before_id, "--confirm", out["data"]["token"])
    assert code == 0 and out["data"]["hidden_pages"] == layout.HIDDEN_PAGES_NOTE


def test_restore_token_expires_when_the_phone_changes(env, capsys):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    run_cli(capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft))
    before_id = draft["snapshot"]
    code, out = run_cli(capsys, "layout", "restore", before_id)
    token = out["data"]["token"]
    state = phone_state(capsys)
    state[2].reverse()
    fake_state_file().write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))
    code, out = run_cli(capsys, "layout", "restore", before_id, "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.CONFIRM_MISMATCH


def test_restore_of_the_current_state_does_nothing(env, capsys):
    _, draft = read_draft(capsys, env)
    code, out = run_cli(capsys, "layout", "restore", draft["snapshot"])
    assert code == 0 and out["data"]["unchanged"] and out["data"]["written"] is False
    assert "hidden_pages" not in out["data"]  # nothing will be written


def test_restore_on_another_phone_is_refused(env, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(FIXTURES / "two-phones"))
    _, draft = read_draft(capsys, env, "d.json", "--udid", UDID)
    code, out = run_cli(capsys, "--udid", OTHER, "layout", "restore", draft["snapshot"])
    assert code == 1 and out["error"]["code"] in (errors.WRONG_DEVICE, errors.NOT_FOUND)


# ---- review findings


def test_restore_refuses_a_damaged_snapshot(env, capsys, tmp_path):
    path, draft = read_draft(capsys, tmp_path)
    sid = draft["snapshot"]
    move_first_app_to_front(draft)
    save(path, draft)
    _, d = run_cli(capsys, "layout", "diff", str(path))
    assert run_cli(capsys, "layout", "apply", str(path), "--confirm", d["data"]["token"])[0] == 0
    snapdir = store.snapshot_path(UDID, sid)
    raw = plistlib.loads((snapdir / "raw.plist").read_bytes())
    (snapdir / "raw.plist").write_bytes(store.dump_plist([raw[0]]))  # only the Dock left
    code, out = run_cli(capsys, "layout", "restore", sid)
    assert code != 0 and out["error"]["code"] == errors.NOT_FOUND
    assert "damaged" in out["error"]["message"]
    assert len(writes_log().read_text().splitlines()) == 1


def test_restore_preview_comes_from_the_raw_state(env, capsys, tmp_path):
    path, draft = read_draft(capsys, tmp_path)
    sid = draft["snapshot"]
    app = move_first_app_to_front(draft)
    save(path, draft)
    _, d = run_cli(capsys, "layout", "diff", str(path))
    run_cli(capsys, "layout", "apply", str(path), "--confirm", d["data"]["token"])
    # A tampered layout.json must not change what the restore preview shows.
    (store.snapshot_path(UDID, sid) / "layout.json").write_text('{"dock": [], "pages": []}')
    _, out = run_cli(capsys, "layout", "restore", sid)
    moves = out["data"]["diff"]["moves"]
    assert [m["id"] for m in moves] == [app] and not out["data"]["diff"]["dropped"]


def test_readback_failure_after_write_reports_written(env, capsys, tmp_path, monkeypatch):
    path, draft = read_draft(capsys, tmp_path)
    move_first_app_to_front(draft)
    save(path, draft)
    _, d = run_cli(capsys, "layout", "diff", str(path))
    orig_set, orig_read = device.FakeSession.set_icon_state, device.FakeSession.icon_state
    sent = {"done": False}

    def set_(self, state):
        orig_set(self, state)
        sent["done"] = True

    def read(self):
        if sent["done"]:
            raise errors.IphoneError(errors.CONNECTION_FAILED, "Lost the connection", "Retry.")
        return orig_read(self)

    monkeypatch.setattr(device.FakeSession, "set_icon_state", set_)
    monkeypatch.setattr(device.FakeSession, "icon_state", read)
    code, out = run_cli(capsys, "layout", "apply", str(path), "--confirm", d["data"]["token"])
    assert code == 0, out
    data = out["data"]
    assert data["written"] is True and data["verified"] is None
    assert data["undo"].startswith("layout restore ") and "Do not apply again" in data["note"]
    assert data["hidden_pages"] == layout.HIDDEN_PAGES_NOTE
    assert store.read_history(UDID)[-1]["status"] == "unverified"


def test_sized_unknown_items_and_unknown_widget_sizes_are_checked():
    from iphonectl import layout

    metrics = plistlib.loads((MAIN / "metrics.plist").read_bytes())
    big = {"iconType": "custom", "gridSize": "large", "elementType": "other", "x": 1}
    odd = {"iconType": "custom", "elementType": "widget", "gridSize": "huge", "y": 2}
    raw = [[{"bundleIdentifier": "a.dock"}], [big, odd, {"bundleIdentifier": "a.one"}]]
    lay, _ = layout.from_raw(raw, metrics, {"udid": UDID}, "s")
    u, w = lay["pages"][0][0], lay["pages"][0][1]
    assert u["kind"] == "unknown" and u["size"] == "4x4" and w["size"] == "unknown"
    in_folder = json.loads(json.dumps(lay))
    in_folder["pages"][0] = [{"folder": "F", "pages": [[u, "a.one"]]}, w]
    res = layout.conservation_check(lay, in_folder)
    assert not res["ok"]
    assert any("cannot go in a folder" in v for v in res["violations"])
    assert any("size iphonectl does not know" in v for v in res["violations"])


def test_widgets_are_matched_across_snapshots_by_raw_content():
    """Opaque ids are numbered per snapshot: after A, B -> B, A the ids swap. Diffing the
    two snapshots must name the one widget that moved, as the same widget."""
    from iphonectl import diff, layout

    metrics = plistlib.loads((MAIN / "metrics.plist").read_bytes())

    def widget(name):
        return {
            "iconType": "custom",
            "elementType": "widget",
            "gridSize": "small",
            "bundleIdentifier": f"w.{name}",
            "containerBundleIdentifier": name,
        }

    apps = [{"bundleIdentifier": f"a.{i}", "displayName": f"A{i}"} for i in range(3)]
    before_raw = [[apps[0]], [widget("Alpha"), widget("Beta"), apps[1], apps[2]]]
    after_raw = [[apps[0]], [widget("Beta"), widget("Alpha"), apps[1], apps[2]]]
    before, bside = layout.from_raw(before_raw, metrics, {"udid": UDID}, "b")
    after, aside = layout.from_raw(after_raw, metrics, {"udid": UDID}, "a")
    aligned = diff.align_opaque_ids(bside, after, aside)
    assert aligned["pages"][0][0]["opaque"] == before["pages"][0][1]["opaque"]
    lines = diff.diff_layouts(before, aligned)["lines"]
    assert len(lines) == 1 and lines[0].count("widget") == 1, lines


def test_restore_lines_word_widgets_apart_from_apps():
    d = {
        "lines": ['Move to page 1: "A" (from page 2).'],
        "dropped": [
            {"type": "app", "label": "Access"},
            {"type": "widget", "label": "Weather"},
            {"type": "widget", "label": "Clock"},
        ],
        "added": [{"type": "widget", "label": "Clock"}],
    }
    lines, warning = write.restore_lines(d)
    assert lines[0].startswith("Move to page 1")
    assert any('goes back to its saved version: widget "Clock"' in t for t in lines)
    assert any('App Library): "Access"' in t for t in lines)
    assert any('with its settings: widget "Weather"' in t for t in lines)
    assert not any("App Library" in t and "Weather" in t for t in lines)
    assert "removes them and their settings" in warning and "App Library" in warning


def test_finish_never_raises_after_the_write(env, monkeypatch):
    s = device.open_session()

    def boom(*a, **k):
        raise TypeError("unexpected")

    monkeypatch.setattr(write, "_verify", boom)
    out = write._finish(s, "apply", [[{"bundleIdentifier": "a"}]], "BEFORE", {})
    assert out["written"] is True and out["verified"] is None
    assert out["undo"] == "layout restore BEFORE" and "TypeError" in out["note"]
    assert store.read_history(UDID)[-1]["status"] == "unverified"


def test_scalar_items_in_raw_state_do_not_crash_the_read():
    from iphonectl import layout

    metrics = plistlib.loads((MAIN / "metrics.plist").read_bytes())
    lay, _ = layout.from_raw([[{"bundleIdentifier": "a"}], [7, "x"]], metrics, {"udid": UDID}, "s")
    assert [i["kind"] for i in lay["pages"][0]] == ["unknown", "unknown"]


def test_history_entries_name_their_phone_and_sort_by_time(env, capsys, tmp_path):
    store.append_history(OTHER, {"time": "2026-01-02T00:00:00+00:00", "op": "apply"})
    store.append_history(UDID, {"time": "2026-01-01T00:00:00+00:00", "op": "apply"})
    _, out = run_cli(capsys, "layout", "snapshots")
    hist = out["data"]["history"]
    assert [h["udid"] for h in hist] == [UDID, OTHER]


def test_missing_fake_dir_is_an_error_not_no_device(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    monkeypatch.setenv(device.FAKE_ENV, str(tmp_path / "nope"))
    code, out = run_cli(capsys, "doctor")
    assert out["ok"] is False and out["error"]["code"] == errors.BAD_INPUT


# ---- restore wording and one-time tokens


def _set_phone(state: list) -> None:
    fake_state_file().parent.mkdir(parents=True, exist_ok=True)
    fake_state_file().write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))


def test_restore_of_a_resized_widget_says_it_goes_back(env, capsys):
    """A widget resized since the snapshot is the same widget: the preview says it goes
    back to its saved version, with no data-loss warning. An app taken off the Home Screen
    since the snapshot comes back."""
    _, draft = read_draft(capsys, env)
    sid = draft["snapshot"]
    original = phone_state(capsys)
    state = phone_state(capsys)
    widget = next(x for x in state[2] if isinstance(x, dict) and x.get("containerBundleIdentifier"))
    assert widget["gridSize"] == "small"
    widget["gridSize"] = "medium"
    gone = next(x for x in state[2] if isinstance(x, dict) and "gridSize" not in x)
    state[2].remove(gone)
    _set_phone(state)

    code, out = run_cli(capsys, "layout", "restore", sid)
    assert code == 0, out
    data = out["data"]
    assert "warning" not in data, data.get("warning")
    lines = data["diff"]["lines"]
    assert any("goes back to its saved version: widget" in t for t in lines), lines
    assert any(t.startswith("Back onto the Home Screen, if still installed") for t in lines)
    assert not any(t.startswith("Not in the") for t in lines), lines

    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", data["token"])
    assert code == 0 and out["data"]["verified"], out
    assert phone_state(capsys) == original


def test_restore_token_cannot_be_replayed(env, capsys):
    """A restore token is used up by its confirm. After an undo brings the phone back to
    the state the user saw, the old token is refused and nothing is written."""
    path, draft = read_draft(capsys, env)
    sid = draft["snapshot"]
    move_first_app_to_front(draft)
    save(path, draft)
    run_cli(capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft))
    _, out = run_cli(capsys, "layout", "restore", sid)
    token, applied_id = out["data"]["token"], out["data"]["current_snapshot"]
    assert out["data"]["expires"]
    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", token)
    assert code == 0 and out["data"]["written"], out

    # Undo the restore: the phone is back in the state the old token was issued for.
    _, out = run_cli(capsys, "layout", "restore", applied_id)
    code, out = run_cli(capsys, "layout", "restore", applied_id, "--confirm", out["data"]["token"])
    assert code == 0 and out["data"]["verified"], out
    writes = len(writes_log().read_text().splitlines())

    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.CONFIRM_MISMATCH, out
    assert out["error"]["fix"]
    assert len(writes_log().read_text().splitlines()) == writes


def test_a_restore_that_cannot_snapshot_keeps_its_token(env, capsys, monkeypatch):
    """The before-snapshot is taken before the token is used up, so a read or store
    failure there (nothing written) leaves the user's yes valid for a second try."""
    path, draft = read_draft(capsys, env)
    sid = draft["snapshot"]
    move_first_app_to_front(draft)
    save(path, draft)
    run_cli(capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft))
    _, out = run_cli(capsys, "layout", "restore", sid)
    token = out["data"]["token"]
    writes = len(writes_log().read_text().splitlines())

    real = device.FakeSession.icon_metrics

    def glitch(self):
        raise errors.IphoneError(errors.CONNECTION_FAILED, "Cable glitch.", "Replug it.")

    monkeypatch.setattr(device.FakeSession, "icon_metrics", glitch)
    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", token)
    assert code == 1 and out["error"]["code"] == errors.SNAPSHOT_FAILED, out
    assert len(writes_log().read_text().splitlines()) == writes

    monkeypatch.setattr(device.FakeSession, "icon_metrics", real)
    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", token)
    assert code == 0 and out["data"]["written"] and out["data"]["verified"], out


def test_restore_token_expires_after_its_ttl(env, capsys, monkeypatch):
    from iphonectl import actions

    path, draft = read_draft(capsys, env)
    sid = draft["snapshot"]
    move_first_app_to_front(draft)
    save(path, draft)
    run_cli(capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft))
    monkeypatch.setattr(actions, "PENDING_TTL_SECONDS", -1)
    _, out = run_cli(capsys, "layout", "restore", sid)
    code, out = run_cli(capsys, "layout", "restore", sid, "--confirm", out["data"]["token"])
    assert code == 1 and out["error"]["code"] == errors.TOKEN_EXPIRED, out
    assert len(writes_log().read_text().splitlines()) == 1  # only the apply


# ---- wording after a write, and the item guard


def _change_after_the_write(monkeypatch, change) -> None:
    """Make the fake phone's read-back differ from what was written: ``change`` edits
    the state on every read once a write has landed (the fake state file exists)."""
    real = device.FakeSession.icon_state

    def patched(self):
        state = real(self)
        if fake_state_file().exists():
            change(state)
        return state

    monkeypatch.setattr(device.FakeSession, "icon_state", patched)


def _drop_app_001(state: list) -> None:
    state[0].pop(2)  # App 001, in the Dock


def _add_an_app(state: list) -> None:
    extra = {"displayIdentifier": "com.example.extra", "displayName": "Extra"}
    if extra not in state[-1]:
        state[-1].append(extra)


def _touch_an_item(state: list) -> None:
    state[0][0] = {**state[0][0], "iconModDate": state[0][0]["iconModDate"].replace(year=2027)}


@pytest.mark.parametrize(
    ("change", "want"),
    [
        (_drop_app_001, 'Missing after the write: "App 001" (was at Dock).'),
        (_add_an_app, "iOS added "),
        (_touch_an_item, "The phone's state differs from what was written in item details."),
    ],
)
def test_differences_after_a_write_say_what_ios_did(env, capsys, monkeypatch, change, want):
    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    _change_after_the_write(monkeypatch, change)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0, out
    d = out["data"]
    assert d["written"] and d["verified"] is False and d["note"]
    assert any(t.startswith(want) for t in d["differences"]), d["differences"]
    assert not any(t.startswith("Not in the") for t in d["differences"])
    assert store.read_history(UDID)[-1]["status"] == "differs"
    assert len(writes_log().read_text().splitlines()) == 1  # reported, not retried


def test_apply_refuses_a_built_state_that_loses_an_item(env, capsys, monkeypatch):
    """The belt-and-braces check: if building the raw state ever dropped an item, apply
    stops with INTERNAL before any write."""
    from iphonectl import layout

    path, draft = read_draft(capsys, env)
    move_first_app_to_front(draft)
    save(path, draft)
    real = layout.to_raw

    def lossy(d, sidecar):
        raw = real(d, sidecar)
        raw[0].pop()
        return raw

    monkeypatch.setattr(layout, "to_raw", lossy)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.INTERNAL, out
    assert "Nothing was written" in out["error"]["fix"]
    assert not writes_log().exists()
    assert store.read_history(UDID) == []


def test_restore_preview_words_added_and_removed_items(env, capsys):
    """After the snapshot, a widget left the Home Screen and an app was added: the
    restore preview says the widget comes back as saved and the app leaves the Home
    Screen (still installed), with a warning to relay before the user confirms."""
    _, draft = read_draft(capsys, env)
    sid = draft["snapshot"]
    state = phone_state(capsys)
    widget = state[2].pop(0)  # the weather widget
    assert widget.get("elementType") == "widget"
    state[-1].append({"displayIdentifier": "com.example.extra", "displayName": "Extra"})
    _set_phone(state)

    code, out = run_cli(capsys, "layout", "restore", sid)
    assert code == 0, out
    data = out["data"]
    lines = data["diff"]["lines"]
    assert any(
        t.startswith("Back onto the Home Screen as saved in the snapshot: widget") for t in lines
    ), lines
    assert any(t.startswith("Leaves the Home Screen (stays installed") for t in lines), lines
    assert "1 app(s) on the phone now are not in the snapshot" in data["warning"]
    assert "Tell the user before they confirm" in data["warning"]
    assert not writes_log().exists()


def test_layout_edit_warns_when_the_draft_is_stale(env, capsys):
    """`layout edit` still edits a draft whose snapshot is no longer the latest, and
    warns that apply will refuse it."""
    path, draft = read_draft(capsys, env)
    state = phone_state(capsys)
    state[1].reverse()
    _set_phone(state)
    _, newer = run_cli(capsys, "layout", "read")
    latest = newer["data"]["snapshot"]
    assert latest != draft["snapshot"]
    app = next(x for x in draft["pages"][1] if isinstance(x, str))
    code, out = run_cli(
        capsys, "layout", "edit", str(path), "move", app, f"page:{len(draft['pages'])}"
    )
    assert code == 0, out
    (w,) = out["data"]["warnings"]
    assert draft["snapshot"] in w and latest in w and "Apply will refuse it" in w


# ---- sending apps to the App Library


def first_bare_app(draft: dict) -> tuple[list, str]:
    page = next(p for p in draft["pages"] if any(isinstance(x, str) for x in p))
    return page, next(x for x in page if isinstance(x, str))


def test_apply_sends_an_app_to_the_app_library(env, capsys):
    path, draft = read_draft(capsys, env)
    page, app = first_bare_app(draft)
    page.remove(app)
    draft[layout.LIBRARY_KEY] = [app]
    save(path, draft)
    code, out = run_cli(capsys, "layout", "diff", str(path))
    assert code == 0 and out["data"]["check"]["ok"], out
    d = out["data"]["diff"]
    assert [r["id"] for r in d["to_app_library"]] == [app] and d["dropped"] == []
    assert any(x.startswith("Send to the App Library") for x in d["lines"])
    assert "app_library_warning" in out["data"]  # the fixture's pages have free cells
    assert any("Remove from Home Screen" in x for x in d["manual_steps"])
    code, out = run_cli(capsys, "layout", "apply", str(path), "--confirm", out["data"]["token"])
    assert code == 0, out
    res = out["data"]
    assert res["verified"] and res["app_library"] == {"sent": 1, "put_back": []}
    assert app not in write._app_ids(phone_state(capsys))
    assert store.read_history(UDID)[-1]["app_library"] == 1
    assert store.read_history(UDID)[-1]["put_back"] == 0
    # The restore brings it back.
    code, out = run_cli(capsys, "layout", "restore", res["before_snapshot"])
    code, out = run_cli(
        capsys, "layout", "restore", res["before_snapshot"], "--confirm", out["data"]["token"]
    )
    assert code == 0 and out["data"]["verified"], out
    assert app in write._app_ids(phone_state(capsys))


def test_an_app_ios_puts_back_is_reported(env, capsys, monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(variant(env, "WRITE_IGNORED")))
    path, draft = read_draft(capsys, env)
    page, app = first_bare_app(draft)
    page.remove(app)
    draft[layout.LIBRARY_KEY] = [app]
    save(path, draft)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 0, out
    res = out["data"]
    assert not res["verified"] and res["app_library"]["put_back"] == [app]
    assert any("back on the Home Screen" in x for x in res["differences"])
    assert res["note"].startswith("iOS put 1 of the 1 app(s)") and "reflowed" not in res["note"]
    assert store.read_history(UDID)[-1]["put_back"] == 1


def test_apply_refuses_to_send_a_placed_app_or_a_widget(env, capsys):
    path, draft = read_draft(capsys, env)
    _, app = first_bare_app(draft)
    widget = next(
        x["opaque"] for p in draft["pages"] for x in p if isinstance(x, dict) and "opaque" in x
    )
    for listed in ([app], [widget]):
        draft[layout.LIBRARY_KEY] = listed
        save(path, draft)
        code, out = run_cli(
            capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
        )
        assert code == 1 and out["error"]["code"] == errors.INVALID_DRAFT, out
    assert not writes_log().exists()


@pytest.mark.parametrize("drop", ["unlisted app", "one copy of a listed app"])
def test_apply_guard_refuses_a_state_that_drops_more_than_the_listed_apps(
    env, capsys, monkeypatch, drop
):
    """The last check before set_icon_state: with app_library set, the state written
    must be the phone's items less exactly the listed apps."""
    path, draft = read_draft(capsys, env)
    page, app = first_bare_app(draft)
    page.remove(app)
    draft[layout.LIBRARY_KEY] = [app]
    save(path, draft)
    real = layout.to_raw
    other = next(x for p in draft["pages"] for x in p if isinstance(x, str))

    def to_raw(lay, side):
        raw = real(lay, side)
        if drop == "unlisted app":
            target = other
        else:  # put the listed app back in once: the guard must see it as extra
            raw[-1].append(side["apps"][app][0])
            return raw
        for pg in raw:
            for i, it in enumerate(pg):
                if isinstance(it, dict) and it.get("bundleIdentifier") == target:
                    del pg[i]
                    return raw
        raise AssertionError("app not found")

    monkeypatch.setattr(layout, "to_raw", to_raw)
    code, out = run_cli(
        capsys, "layout", "apply", str(path), "--confirm", confirm.apply_token(draft)
    )
    assert code == 1 and out["error"]["code"] == errors.INTERNAL, out
    assert not writes_log().exists()
