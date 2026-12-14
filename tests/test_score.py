"""score.py: cost model, before/after comparison, and the `layout score` command."""

from __future__ import annotations

import json

import pytest
from conftest import MAIN, run_cli
from iphonectl import device, usage
from iphonectl.score import app_costs, compare, cost
from test_usage import make_db


@pytest.fixture(autouse=True)
def _real_usage_sources(monkeypatch):
    """These tests point the Screen Time readers at test databases; under the fake phone
    the default would be the fixture's usage.json only."""
    monkeypatch.setattr(
        usage, "default_sources", lambda: [usage.BiomeSource(), usage.KnowledgeCSource()]
    )


SNAP = "20261206T130401Z-deadbeef"
UDID = "00000000-0000000000000000"


def layout(dock, pages, snapshot=SNAP):
    return {
        "version": 1,
        "snapshot": snapshot,
        "device": {
            "udid": UDID,
            "name": "Test iPhone",
            "ios": "27.2.1",
            "grid": {
                "cols": 4,
                "rows": 6,
                "dock": 4,
                "folder_cols": 3,
                "folder_rows": 3,
                "max_pages": 15,
            },
        },
        "dock": dock,
        "pages": pages,
    }


CURRENT = layout(
    ["com.example.phone"],
    [
        ["com.example.maps", {"opaque": "w1", "kind": "widget", "label": "Weather", "size": "2x2"}],
        [
            "com.example.notes",
            {"folder": "Work", "pages": [["com.example.slack"], ["com.example.mail"]]},
        ],
        [{"opaque": "c1", "kind": "webclip", "label": "Clip"}],
    ],
)


def test_app_costs():
    assert app_costs(CURRENT) == {
        "com.example.phone": 0,
        "com.example.maps": 0,
        "com.example.notes": 1,
        "com.example.slack": 2,  # page 2 (+1) in a folder (+1)
        "com.example.mail": 3,  # and on the folder's second page (+1)
    }


def test_duplicate_keeps_lowest_cost():
    lay = layout(["a"], [[], ["a"]])
    assert app_costs(lay) == {"a": 0}


def test_cost_totals_and_breakdown():
    u = {
        "com.example.mail": {"launches": 10, "minutes": 5.0},
        "com.example.notes": {"launches": 4, "minutes": 1.0},
        "com.example.phone": {"launches": 7, "minutes": 1.0},
        "com.example.elsewhere": {"launches": 3, "minutes": 1.0},
    }
    c = cost(CURRENT, u)
    assert c["total"] == 10 * 3 + 4 * 1
    assert [r["id"] for r in c["top"]] == ["com.example.mail", "com.example.notes"]
    assert c["launches_scored"] == 21
    assert c["launches_off_home_screen"] == 3


def test_compare_ranks_changes():
    u = {
        "com.example.mail": {"launches": 10, "minutes": 0},
        "com.example.notes": {"launches": 4, "minutes": 0},
    }
    after = layout(
        ["com.example.phone", "com.example.mail"],
        [
            ["com.example.maps"],
            ["com.example.notes", {"folder": "Work", "pages": [["com.example.slack"]]}],
        ],
    )
    ch = compare(CURRENT, after, u)
    assert ch == [
        {"id": "com.example.mail", "launches": 10, "before_cost": 3, "after_cost": 0, "delta": -30}
    ]


# ---- command


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    snap = home / UDID / "snapshots" / SNAP
    snap.mkdir(parents=True)
    (snap / "layout.json").write_text(json.dumps(CURRENT))
    (snap / "meta.json").write_text(json.dumps({"id": SNAP, "udid": UDID}))
    monkeypatch.setenv("IPHONECTL_HOME", str(home))
    monkeypatch.setenv(device.FAKE_ENV, str(MAIN))
    db = make_db(tmp_path / "k.db")  # mail x3, maps x1 on "Test iPhone"
    monkeypatch.setattr(usage, "KNOWLEDGE_DB", db)
    monkeypatch.setattr(usage, "BIOME_STREAMS", tmp_path / "no-biome")
    return tmp_path


def test_cmd_score(env, capsys):
    draft = layout(
        ["com.example.phone", "com.example.mail"],
        [
            ["com.example.maps"],
            ["com.example.notes", {"folder": "Work", "pages": [["com.example.slack"]]}],
        ],
    )
    p = env / "draft.json"
    p.write_text(json.dumps(draft))
    code, out = run_cli(capsys, "layout", "score", str(p))
    assert code == 0 and out["ok"], out
    d = out["data"]
    assert d["available"] and d["snapshot"] == SNAP
    assert d["before"]["total"] == 9 and d["after"]["total"] == 0 and d["delta"] == -9
    assert d["top_changes"][0]["id"] == "com.example.mail"


def test_cmd_score_unknown_snapshot(env, capsys):
    p = env / "draft.json"
    p.write_text(json.dumps(layout([], [], snapshot="nope")))
    code, out = run_cli(capsys, "layout", "score", str(p))
    assert code == 1 and out["error"]["code"] == "NOT_FOUND"


def test_cmd_score_bad_draft(env, capsys):
    p = env / "draft.json"
    p.write_text("[1, 2]")
    code, out = run_cli(capsys, "layout", "score", str(p))
    assert code == 1 and out["error"]["code"] == "BAD_INPUT"


def test_cmd_score_usage_unavailable(env, capsys, monkeypatch):
    monkeypatch.setattr(usage, "KNOWLEDGE_DB", env / "absent.db")
    p = env / "draft.json"
    p.write_text(json.dumps(CURRENT))
    code, out = run_cli(capsys, "layout", "score", str(p))
    assert code == 0 and out["data"]["available"] is False and out["data"]["reason"]


# ---- edge cases found in review


def write(env, obj, name="draft.json"):
    p = env / name
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return str(p)


# ---- removing an app from the Home Screen must not look like an improvement


def test_compare_does_not_reward_dropping_an_app():
    u = {"com.example.mail": {"launches": 10, "minutes": 0}}
    after = layout(["com.example.phone"], [["com.example.maps"], ["com.example.notes"]])
    ch = compare(CURRENT, after, u)
    assert ch == [
        {
            "id": "com.example.mail",
            "launches": 10,
            "before_cost": 3,
            "after_cost": None,
            "delta": None,
        }
    ]


def test_cmd_score_warns_when_draft_drops_used_apps(env, capsys):
    # The draft leaves out mail (used 3 times): its after total is not comparable.
    draft = layout(["com.example.phone"], [["com.example.maps", "com.example.notes"]])
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 0, out
    d = out["data"]
    assert any("com.example.mail" in w for w in d["warnings"]), d["warnings"]
    assert d["top_changes"][0]["delta"] is None


# ---- malformed drafts are BAD_INPUT, never INTERNAL or garbage ids


@pytest.mark.parametrize(
    "dock,pages",
    [
        ("com.example.phone", []),  # dock is a string
        ([], ["com.example.maps"]),  # a page is a string
        ([], {"1": []}),  # pages is a dict
    ],
)
def test_cmd_score_rejects_malformed_structure(env, capsys, dock, pages):
    code, out = run_cli(capsys, "layout", "score", write(env, layout(dock, pages)))
    assert code == 1 and out["error"]["code"] == "BAD_INPUT", out


def test_app_costs_ignores_malformed_folder_pages():
    lay = layout([], [[{"folder": "Bad", "pages": ["com.example.mail"]}]])
    assert app_costs(lay) == {}
    lay = layout([], [[{"folder": "Bad", "pages": None}]])
    assert app_costs(lay) == {}


def test_cmd_score_device_not_an_object(env, capsys):
    draft = layout(["com.example.phone"], CURRENT["pages"])
    draft["device"] = "Test iPhone"
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 0 and out["ok"], out


def test_cmd_score_snapshot_not_a_string(env, capsys):
    draft = dict(CURRENT, snapshot=123)
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 1 and out["error"]["code"] == "BAD_INPUT", out


# ---- the snapshot id and udid come from an agent-edited file: no path traversal


def test_cmd_score_snapshot_id_cannot_escape_store(env, capsys):
    outside = env / "outside" / "snapshots" / "x"
    outside.mkdir(parents=True)
    (outside / "layout.json").write_text(json.dumps(CURRENT))
    (outside / "meta.json").write_text("{}")
    draft = dict(CURRENT, snapshot="../../../outside/snapshots/x")
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 1 and out["error"]["code"] in ("BAD_INPUT", "NOT_FOUND"), out


def test_cmd_score_udid_cannot_escape_store(env, capsys):
    escape = env / "outside" / "snapshots" / SNAP
    escape.mkdir(parents=True)
    (escape / "meta.json").write_text("{}")
    draft = json.loads(json.dumps(CURRENT))
    draft["device"]["udid"] = "../outside"
    # Falls back to a store-wide search, which finds the real snapshot, not the escaped one.
    (escape / "layout.json").write_text(json.dumps(layout(["com.example.mail"], [])))
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 0, out
    assert out["data"]["before"]["total"] == 9  # the stored CURRENT, not the planted file


def test_cmd_score_stale_udid_falls_back_to_store_search(env, capsys):
    draft = json.loads(json.dumps(CURRENT))
    draft["device"]["udid"] = "11111111-1111111111111111"
    code, out = run_cli(capsys, "layout", "score", write(env, draft))
    assert code == 0 and out["data"]["snapshot"] == SNAP, out


# ---- bad numeric flags


@pytest.mark.parametrize("argv", [["--days", "0"], ["--days", "-3"], ["--top", "-1"]])
def test_usage_summary_rejects_bad_numbers(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setattr(usage, "KNOWLEDGE_DB", make_db(tmp_path / "k.db"))
    code, out = run_cli(capsys, "usage", "summary", *argv)
    assert code == 1 and out["error"]["code"] == "BAD_INPUT", out


def test_score_rejects_bad_days(env, capsys):
    code, out = run_cli(capsys, "layout", "score", write(env, CURRENT), "--days", "0")
    assert code == 1 and out["error"]["code"] == "BAD_INPUT", out


class _NoPhone:
    def session(self):
        raise device.IphoneError("NO_DEVICE", "no phone", "plug it in")


def test_hint_without_phone_uses_the_drafts_recorded_build():
    from iphonectl.score import _hint

    draft = {"device": {"udid": UDID, "name": "Test iPhone", "ios": "27.0", "build": "00A000"}}
    hint, warnings = _hint(_NoPhone(), draft)
    assert hint["build"] == "00A000" and "recorded" in warnings[0]


def test_hint_without_phone_or_build_matches_nothing_in_biome():
    from iphonectl.score import _hint

    hint, warnings = _hint(_NoPhone(), {"device": {"udid": UDID, "name": "Test iPhone"}})
    assert hint["build"] is None and "no OS build" in warnings[0]
    peers = [{"id": "A", "me": False, "name": None, "build": "1A1", "platform": 2}]
    assert usage.match_biome_peers(peers, hint) == ([], "none")


def test_layout_read_records_the_build(env, capsys):
    code, out = run_cli(capsys, "layout", "read")
    assert code == 0 and out["data"]["layout"]["device"]["build"] == "00A000"
