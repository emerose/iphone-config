"""homeplan.py: `layout inventory`, `layout build` from a plan file, and `layout preview
--widgets`. All on the fake phone with the synthetic usage fixture; nothing is written to
the phone."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest
from conftest import FIXTURES, MAIN, run_cli, writes
from iphonectl import homeplan

USAGE = FIXTURES / "usage"


@pytest.fixture
def home(fake_phone):
    return fake_phone(USAGE)


def inventory(capsys) -> list[dict]:
    code, obj = run_cli(capsys, "layout", "inventory")
    assert code == 0, obj
    return obj["data"]["rows"]


def full_plan(rows: list[dict]) -> dict:
    """A plan that keeps every used, installed or system app in folders by category,
    spread over pages of six folders with room for one 4x2 widget each, and a page for
    the widgets and web clips that are not on page one."""
    by_cat = defaultdict(list)
    for r in rows:
        if r["launches"] or not r["offloaded"] or r["type"] == "system":
            by_cat[r["category"] or "Other"].append(r["id"])
    names = sorted(by_cat)
    pages = [
        {"title": f"Page {i // 6 + 2}", "apps": [], "folders": names[i : i + 6], "widget_cells": 8}
        for i in range(0, len(names), 6)
    ]
    pages.append(
        {"title": "Widgets", "apps": [], "folders": [], "webclips": True, "existing_widgets": True}
    )
    return {"folders": dict(by_cat), "pages": pages}


def build(capsys, tmp_path, plan: dict, *extra: str) -> tuple[int, dict]:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    return run_cli(capsys, "layout", "build", p, "--out", tmp_path / "draft.json", *extra)


# --------------------------------------------------------------------------- inventory


def test_inventory_lists_every_home_screen_app_most_used_first(home, capsys):
    code, obj = run_cli(capsys, "layout", "inventory")
    assert code == 0
    d = obj["data"]
    assert d["usage"]["available"] is True
    rows = d["rows"]
    assert len(rows) == d["counts"]["home_screen_apps"] == len({r["id"] for r in rows})
    launches = [r["launches"] for r in rows]
    assert launches == sorted(launches, reverse=True)
    assert {"id", "name", "launches", "category", "offloaded", "total_mb", "place"} <= set(rows[0])
    assert any(r["place"] == "dock" for r in rows)
    assert any("/" in r["place"] for r in rows)  # inside a folder
    assert writes(home) == []


def test_inventory_out_writes_rows_and_prints_only_the_top(home, capsys, tmp_path):
    out = tmp_path / "inv.json"
    code, obj = run_cli(capsys, "layout", "inventory", "--out", out)
    assert code == 0
    assert "rows" not in obj["data"] and len(obj["data"]["top"]) <= homeplan.TOP
    saved = json.loads(out.read_text())
    assert len(saved["rows"]) == obj["data"]["counts"]["home_screen_apps"]


def test_inventory_out_refuses_the_repo(home, capsys, repo):
    code, obj = run_cli(capsys, "layout", "inventory", "--out", repo / "inv.json")
    assert code == 1 and obj["error"]["code"] == "BAD_INPUT"
    assert not (repo / "inv.json").exists()


def test_inventory_without_usage_still_lists_apps(fake_phone, capsys):
    fake_phone(MAIN)  # no usage.json
    code, obj = run_cli(capsys, "layout", "inventory")
    assert code == 0
    assert obj["data"]["usage"]["available"] is False
    assert obj["data"]["counts"]["used"] == 0


# --------------------------------------------------------------------------- build


def test_build_writes_a_draft_that_validates(home, capsys, tmp_path):
    code, obj = build(capsys, tmp_path, full_plan(inventory(capsys)))
    assert code == 0, obj
    d = obj["data"]
    assert d["ok"] is True, d["problems"]
    assert d["problems"] == [] and d["check"]["ok"] is True
    code, v = run_cli(capsys, "layout", "validate", tmp_path / "draft.json")
    assert code == 0 and v["data"]["ok"] is True, v
    assert writes(home) == []


def test_build_keeps_page_one_widgets_and_fills_free_cells_by_usage(home, capsys, tmp_path):
    rows = inventory(capsys)
    code, obj = build(capsys, tmp_path, full_plan(rows))
    assert code == 0
    draft = json.loads((tmp_path / "draft.json").read_text())
    page1 = draft["pages"][0]
    widgets = [it for it in page1 if isinstance(it, dict)]
    assert widgets and all(w["kind"] in ("widget", "stack") for w in widgets)
    apps = [it for it in page1 if isinstance(it, str)]
    assert len(apps) == obj["data"]["page1_free_cells"]
    used = [r["id"] for r in rows if r["launches"] and r["place"] != "dock"]
    assert apps == used[: len(apps)]


def test_build_puts_unused_offloaded_apps_in_review_folders(home, capsys, tmp_path):
    rows = inventory(capsys)
    code, obj = build(capsys, tmp_path, full_plan(rows))
    assert code == 0
    review = obj["data"]["review"]
    assert all(name.startswith("Delete? ") for name in review)
    expected = sum(
        1 for r in rows if r["offloaded"] and not r["launches"] and r["type"] != "system"
    )
    assert obj["data"]["review_total"]["count"] == expected
    draft = json.loads((tmp_path / "draft.json").read_text())
    last = draft["pages"][-1]
    assert all(isinstance(f, dict) and f["folder"].startswith("Delete? ") for f in last)


def test_build_defunct_apps_go_to_their_own_folder(home, capsys, tmp_path):
    rows = inventory(capsys)
    plan = full_plan(rows)
    victim = next(r["id"] for r in rows if r["type"] == "user" and not r["offloaded"])
    for ids in plan["folders"].values():
        if victim in ids:
            ids.remove(victim)
    plan["defunct"] = [victim]
    code, obj = build(capsys, tmp_path, plan)
    assert code == 0, obj
    assert obj["data"]["review"]["Delete? Defunct"]["count"] == 1


def test_build_reports_unplaced_kept_apps_and_writes_nothing(home, capsys, tmp_path):
    rows = inventory(capsys)
    plan = full_plan(rows)
    dropped = plan["folders"][sorted(plan["folders"])[0]].pop()
    code, obj = build(capsys, tmp_path, plan)
    assert code == 0
    assert obj["data"]["ok"] is False
    assert any(p.startswith(f"unplaced: {dropped}") for p in obj["data"]["problems"])
    assert not (tmp_path / "draft.json").exists()


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda p: p["folders"].setdefault("X", []).append("com.example.nope"), "not on the Home"),
        (lambda p: p["pages"][0].update(widget_cells=24), "for widgets >"),
        (lambda p: p["pages"][0]["folders"].append("Nowhere"), "which is not defined"),
        (lambda p: p["folders"].update(Spare=[]), "defined but on no page"),
    ],
)
def test_build_reports_plan_problems(home, capsys, tmp_path, mutate, needle):
    plan = full_plan(inventory(capsys))
    mutate(plan)
    code, obj = build(capsys, tmp_path, plan)
    assert code == 0 and obj["data"]["ok"] is False
    assert any(needle in p for p in obj["data"]["problems"]), obj["data"]["problems"]
    assert not (tmp_path / "draft.json").exists()


@pytest.mark.parametrize(
    "plan",
    [
        [],
        {"pages": []},
        {"pages": [{"apps": []}]},
        {"pages": [{"title": "A", "widget_cells": -1}]},
        {"pages": [{"title": "A"}], "folders": {"F": "com.example.app001"}},
        {"pages": [{"title": "A"}], "review": {"groups": {"G": "Games"}}},
    ],
)
def test_build_refuses_a_malformed_plan(home, capsys, tmp_path, plan):
    code, obj = build(capsys, tmp_path, plan)
    assert code == 1 and obj["error"]["code"] == "BAD_INPUT"
    assert "Plan:" in obj["error"]["message"]


def test_build_refuses_a_repo_destination_before_reading(home, capsys, tmp_path, repo):
    p = tmp_path / "plan.json"
    p.write_text("{}")
    code, obj = run_cli(capsys, "layout", "build", p, "--out", repo / "d.json")
    assert code == 1 and obj["error"]["code"] == "BAD_INPUT"


def test_build_auto_page_one_needs_usage(fake_phone, capsys, tmp_path):
    fake_phone(MAIN)
    code, obj = run_cli(capsys, "layout", "inventory")
    plan = full_plan(obj["data"]["rows"])
    code, obj = build(capsys, tmp_path, plan)
    assert obj["data"]["ok"] is False
    assert any("no usage" in p for p in obj["data"]["problems"])


# --------------------------------------------------------------------------- preview --widgets


def built_draft(capsys, tmp_path) -> str:
    code, obj = build(capsys, tmp_path, full_plan(inventory(capsys)))
    assert code == 0 and obj["data"]["ok"], obj
    return str(tmp_path / "draft.json")


def preview(capsys, tmp_path, draft: str, spec) -> tuple[int, dict]:
    w = tmp_path / "widgets.json"
    w.write_text(json.dumps(spec))
    return run_cli(capsys, "layout", "preview", draft, "--widgets", w, "--out", tmp_path / "p.html")


def test_preview_draws_planned_widgets_titles_and_notes(home, capsys, tmp_path):
    draft = built_draft(capsys, tmp_path)
    first_widget = next(
        it["opaque"]
        for it in json.loads(Path(draft).read_text())["pages"][0]
        if isinstance(it, dict)
    )
    spec = {
        "pages": {
            "1": {"title": "Home <b>", "notes": {first_widget: ["kept <i>"]}},
            "2": {
                "title": "Work",
                "add": [
                    {
                        "cols": 4,
                        "rows": 2,
                        "app": "com.apple.mobilenotes",
                        "title": "Notes",
                        "lines": ["Pinned notes"],
                    }
                ],
            },
        }
    }
    code, obj = preview(capsys, tmp_path, draft, spec)
    assert code == 0, obj
    page = (tmp_path / "p.html").read_text()
    assert 'class="tile widget planned"' in page and "add by hand" in page
    assert "Page 2 · Work" in page and "Pinned notes" in page
    assert "Home &lt;b&gt;" in page and "kept &lt;i&gt;" in page  # escaped
    assert "1 planned widgets" in page
    assert "warnings" not in obj["data"]


def test_preview_warns_when_planned_widgets_do_not_fit(home, capsys, tmp_path):
    draft = built_draft(capsys, tmp_path)
    big = {"cols": 4, "rows": 4, "title": "Big"}
    code, obj = preview(capsys, tmp_path, draft, {"pages": {"2": {"add": [big, big]}}})
    assert code == 0
    assert any("Page 2 does not fit" in w for w in obj["data"]["warnings"])


@pytest.mark.parametrize(
    "spec",
    [
        [],
        {"pages": {"99": {}}},
        {"pages": {"2": {"add": [{"cols": 9, "rows": 2, "title": "X"}]}}},
        {"pages": {"2": {"add": [{"cols": 2, "rows": 2}]}}},
        {"pages": {"2": {"add": [{"cols": 2, "rows": 2, "title": "X", "app": "../etc"}]}}},
        {"pages": {"1": {"replace": {"w999": {"title": "X"}}}}},
        {"pages": {"2": {"add": [{"cols": 2, "rows": 2, "title": "X", "lines": "one"}]}}},
    ],
)
def test_preview_refuses_a_malformed_widgets_file(home, capsys, tmp_path, spec):
    draft = built_draft(capsys, tmp_path)
    code, obj = preview(capsys, tmp_path, draft, spec)
    assert code == 1 and obj["error"]["code"] == "BAD_INPUT"


def test_preview_widgets_never_change_the_draft(home, capsys, tmp_path):
    draft = built_draft(capsys, tmp_path)
    before = Path(draft).read_text()
    spec = {"pages": {"2": {"add": [{"cols": 2, "rows": 2, "title": "X"}]}}}
    code, _ = preview(capsys, tmp_path, draft, spec)
    assert code == 0
    assert Path(draft).read_text() == before


# --------------------------------------------------------------------------- app_library


def test_build_sends_listed_apps_to_the_app_library(home, capsys, tmp_path):
    rows = inventory(capsys)
    plan = full_plan(rows)
    name = sorted(plan["folders"])[0]
    sent = plan["folders"][name][:2]
    plan["folders"][name] = plan["folders"][name][2:]
    if not plan["folders"][name]:
        del plan["folders"][name]
        for p in plan["pages"]:
            if name in p["folders"]:
                p["folders"].remove(name)
    plan["app_library"] = sent
    code, obj = build(capsys, tmp_path, plan)
    assert code == 0 and obj["data"]["ok"], obj["data"]["problems"]
    assert obj["data"]["app_library"]["count"] == len(sent)
    draft = json.loads((tmp_path / "draft.json").read_text())
    assert draft["app_library"] == sent
    code, v = run_cli(capsys, "layout", "validate", tmp_path / "draft.json")
    assert code == 0 and v["data"]["ok"] is True, v
    code, d = run_cli(capsys, "layout", "diff", tmp_path / "draft.json")
    assert {r["id"] for r in d["data"]["diff"]["to_app_library"]} == set(sent)


def test_build_refuses_an_app_both_kept_and_sent(home, capsys, tmp_path):
    rows = inventory(capsys)
    plan = full_plan(rows)
    plan["app_library"] = [plan["folders"][sorted(plan["folders"])[0]][0]]
    code, obj = build(capsys, tmp_path, plan)
    assert code == 0 and obj["data"]["ok"] is False
    assert any("and in app_library" in p for p in obj["data"]["problems"])
    assert not (tmp_path / "draft.json").exists()


def test_preview_lists_apps_sent_to_the_app_library(home, capsys, tmp_path):
    rows = inventory(capsys)
    plan = full_plan(rows)
    name = sorted(plan["folders"])[0]
    sent = plan["folders"][name].pop()
    plan["app_library"] = [sent]
    build(capsys, tmp_path, plan)
    code, obj = run_cli(
        capsys, "layout", "preview", tmp_path / "draft.json", "--out", tmp_path / "p.html"
    )
    assert code == 0, obj
    page = (tmp_path / "p.html").read_text()
    assert "Sent to the App Library (1)" in page and sent in page
