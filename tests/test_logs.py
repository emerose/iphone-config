"""``logs crashes``, ``logs crashes pull`` and ``logs syslog`` on the fake phone.

Nothing here reaches a real phone: every run uses the fixture and a temporary store.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import FIXTURES, MAIN, UDID, run_cli, variant, writes
from iphonectl import device, errors, logs

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def home(fake_phone, monkeypatch):
    monkeypatch.setattr(logs, "_now", lambda: NOW)
    return fake_phone(MAIN)


def ok(capsys, *argv: str) -> dict:
    code, obj = run_cli(capsys, *argv)
    assert code == 0 and obj["ok"], obj
    return obj["data"]


# --------------------------------------------------------------------------- names


@pytest.mark.parametrize(
    "name, process, kind, when",
    [
        ("App007-2026-11-30-101500.ips", "App007", "crash", "2026-11-30T10:15:00"),
        ("App007.cpu_resource-2026-11-29-080000.ips", "App007", "cpu_resource", None),
        ("App007.diskwrites_resource-2026-11-20-120000.ips", "App007", "diskwrites_resource", None),
        ("JetsamEvent-2026-11-27-220000.ips", "JetsamEvent", "jetsam", None),
        ("com.example.Web.Content-2026-11-27-220000.ips", "com.example.Web.Content", "crash", None),
        ("com.example.Web.Content.wakeups_resource-2026-11-27-220000.ips",
         "com.example.Web.Content", "wakeups_resource", None),
        ("panic-full-2026-11-27-220000.ips", "panic-full", "panic", None),
        ("ExcUserFault_App007-2026-11-27-220000.ips", "App007", "user_fault", None),
        ("App007-2026-11-30-101500.ips.synced", "App007", "crash", None),
        ("Some Name With Spaces-2026-11-30-101500.ips", "Some Name With Spaces", "crash", None),
        ("weird", "weird", "other", None),
        ("LowBatteryLog.ips", "LowBatteryLog", "low_battery", None),
        ("LowBatteryLog-2026-11-30-101500.ips", "LowBatteryLog", "low_battery", None),
        # Suffix forms after the date.
        ("App007-2026-11-30-101500.000.ips", "App007", "crash", "2026-11-30T10:15:00"),
        ("App007-2026-11-30-101500.0002.ips", "App007", "crash", None),
        ("ExcUserFault_SomeDaemon-2026-11-30-101500.ips", "SomeDaemon", "user_fault", None),
        ("ExcUserFault_SomeDaemon-2026-11-30-101500.000.ips", "SomeDaemon", "user_fault", None),
        ("ExcUserFault_SomeDaemon-2026-11-30-101500.0002.ips", "SomeDaemon", "user_fault", None),
        ("ExcUserFault_com.example.Web.Net-2026-11-30-101500.ips", "com.example.Web.Net",
         "user_fault", None),
        ("SomeDaemon.updater.cpu_resource-2026-11-30-101500.ips", "SomeDaemon.updater",
         "cpu_resource", None),
        # Apple's own logs and analytics, by name.
        ("SFA-example.json-2026-11-30-101500.ips", "SFA-example.json", "analytics", None),
        ("SFA-example.json-2026-11-30-101500.000.ips", "SFA-example.json", "analytics", None),
        ("SFA-example.json-2026-11-30-101500.0004.ips", "SFA-example.json", "analytics", None),
        ("Analytics-2026-11-30-101500.ips.ca.synced", "Analytics", "analytics", None),
        ("Analytics-2026-11-30-101500.000.ips.ca.synced", "Analytics", "analytics", None),
        ("Analytics-2026-11-30-101500...session.ips.ca.synced", "Analytics", "analytics",
         "2026-11-30T10:15:00"),
        ("log-power-2026-11-30-101500.session", "log-power", "analytics", None),
        ("SiriSearchFeedback-2026-11-30-101500.ips", "SiriSearchFeedback", "analytics", None),
        ("SiriSearchFeedback-2026-11-30-101500.000.ips", "SiriSearchFeedback", "analytics", None),
        ("xp_amp_app_usage_dnu-2026-11-30-101500.ips", "xp_amp_app_usage_dnu", "analytics", None),
        ("proactive_event_tracker-com_example_A-com_example_b-2026-11-30-101500.ips",
         "proactive_event_tracker-com_example_A-com_example_b", "analytics", None),
        ("SomeDaemon-2026-11-30-101500.ips.ca.synced", "SomeDaemon", "analytics", None),
        # Not a kind: a lowercase suffix the helpers do not know is part of the name.
        ("SomeDaemon.json-2026-11-30-101500.ips", "SomeDaemon.json", "crash", None),
        ("tailspin-trace_reset_2026-11-30-101500.tailspin",
         "tailspin-trace_reset_2026-11-30-101500", "other", None),
    ],
)  # fmt: skip
def test_parse_report_name(name, process, kind, when):
    p = logs.parse_report_name(name)
    assert p["process"] == process
    assert p["kind"] == kind
    if when:
        assert p["name_time"] == when


@pytest.mark.parametrize(
    ("name", "decided"),
    [
        ("App007-2026-11-30-101500.ips", False),
        ("App007-2026-11-30-101500.0002.ips", False),
        ("Some Name With Spaces-2026-11-30-101500.ips", False),
        ("SomeDaemon.json-2026-11-30-101500.ips", False),
        ("App007.cpu_resource-2026-11-29-080000.ips", True),
        ("JetsamEvent-2026-11-27-220000.ips", True),
        ("ExcUserFault_App007-2026-11-27-220000.ips", True),
        ("SFA-example.json-2026-11-30-101500.ips", True),
        ("SiriSearchFeedback-2026-11-30-101500.ips", True),
        ("Analytics-2026-11-30-101500.ips.ca.synced", True),
        ("log-power-2026-11-30-101500.session", True),
        # A prefix only guesses analytics: an app's executable can start with it too.
        ("AnalyticsPro-2026-11-30-101500.ips", False),
        ("xp_amp_app_usage_dnu-2026-11-30-101500.ips", False),
        ("proactive_event_tracker-com_example_A-2026-11-30-101500.ips", False),
        ("weird", True),
    ],
)
def test_only_plain_names_are_undecided(name, decided):
    assert logs.parse_report_name(name)["decided"] is decided


@pytest.mark.parametrize(
    ("line", "kind", "bug_type", "process"),
    [
        ('{"bug_type":"309","name":"App007","app_name":"App007"}', "crash", "309", "App007"),
        ('{"bug_type":"109","app_name":"App007"}', "crash", "109", "App007"),
        ('{"bug_type":"298"}', "jetsam", "298", None),
        ('{"bug_type":"202","name":"SomeDaemon"}', "cpu_resource", "202", "SomeDaemon"),
        ('{"bug_type":"145","name":"SomeDaemon"}', "diskwrites_resource", "145", "SomeDaemon"),
        ('{"bug_type":"210"}', "panic", "210", None),
        ('{"bug_type":"288"}', "stackshot", "288", None),
        ('{"bug_type":"211"}', "analytics", "211", None),
        ('{"bug_type":"225"}', "analytics", "225", None),
        ('{"bug_type":"226"}', "analytics", "226", None),
        ('{"bug_type":"278","os_version":"x"}', "analytics", "278", None),
        ('{"bug_type":"303"}', "analytics", "303", None),
        ('{"bug_type":"313","client":"x"}', "analytics", "313", None),
        ('{"bug_type":"999","name":"SomeAgent"}', "other", "999", "SomeAgent"),
        ('{"bug_type":309}', "crash", "309", None),
    ],
)
def test_parse_header(line, kind, bug_type, process):
    h = logs.parse_header(line)
    assert h["kind"] == kind and h["bug_type"] == bug_type
    assert (h["name"] or h["app_name"]) == process


@pytest.mark.parametrize(
    "line",
    [None, "", "not json", "[1, 2]", '{"name":"App007"}', '{"bug_type":""}', '{"bug_type":true}',
     '{"bug_type":null}', '{"bug_type":"309"'],
)  # fmt: skip
def test_unusable_header_is_none(line):
    assert logs.parse_header(line) is None


def _entry(name: str, header: str | None = ..., **kw) -> dict:
    e = {"name": name, "path": name, "type": "file", "size": 10, "mtime": 1.0, **kw}
    if header is not ...:
        e["header"] = header
    return e


def test_header_decides_an_undecided_name():
    row = logs._report_row(_entry("SomeDaemon-2026-11-30-101500.ips", '{"bug_type":"313"}'))
    assert (row["kind"], row["kind_source"], row["bug_type"]) == ("analytics", "header", "313")
    assert row["process"] == "SomeDaemon"
    header = '{"bug_type":"309","name":"Long"}'
    row = logs._report_row(_entry("Short-2026-11-30-101500.ips", header))
    assert (row["process"], row["kind"], row["kind_source"]) == ("Long", "crash", "header")


def test_an_app_named_like_analytics_is_settled_by_its_header():
    """An app whose executable starts with "Analytics" crashes as a plain
    ``<Name>-<date>.ips``: the name only guesses analytics, the header's 309 decides."""
    name = "AnalyticsPro-2026-11-30-101500.ips"
    row = logs._report_row(_entry(name, '{"bug_type":"309","name":"AnalyticsPro"}'))
    assert (row["kind"], row["kind_source"], row["bug_type"]) == ("crash", "header", "309")
    got = logs.select_reports([_entry(name, '{"bug_type":"309","name":"AnalyticsPro"}')],
                              {"analyticspro"}, None, NOW, None)  # fmt: skip
    assert [r["kind"] for r in got] == ["crash"]
    assert "analytics" not in (logs._kind_note(got) or "")
    # Apple's own prefix-named logs still come out analytics, now from the header.
    row = logs._report_row(_entry("xp_amp_app_usage_dnu-2026-11-30-101500.ips",
                                  '{"bug_type":"211"}'))  # fmt: skip
    assert (row["kind"], row["kind_source"]) == ("analytics", "header")
    # No usable header: the name's guess stands.
    row = logs._report_row(_entry("xp_amp_app_usage_dnu-2026-11-30-101500.ips", None))
    assert (row["kind"], row["kind_source"]) == ("analytics", "name")


def test_header_never_overrides_a_decided_name():
    row = logs._report_row(_entry("JetsamEvent-2026-11-30-101500.ips", '{"bug_type":"309"}'))
    assert (row["kind"], row["kind_source"], row["bug_type"]) == ("jetsam", "name", None)


@pytest.mark.parametrize("header", [None, "not json", '{"no":"bug type"}', ...])
def test_without_a_usable_header_the_name_stands(header):
    row = logs._report_row(_entry("App007-2026-11-30-101500.ips", header))
    assert (row["kind"], row["kind_source"], row["bug_type"]) == ("crash", "name", None)


def test_header_name_and_bundle_find_an_app():
    rows = [
        _entry("WidgetThing-2026-11-30-101500.ips",
               '{"bug_type":"309","name":"WidgetThing","bundleID":"com.example.app007.widget"}'),
        _entry("Other-2026-11-30-101500.ips",
               '{"bug_type":"309","name":"Other","bundleID":"com.example.app0070"}'),
        _entry("Renamed-2026-11-30-101500.ips", '{"bug_type":"309","app_name":"App007"}'),
    ]  # fmt: skip
    got = logs.select_reports(rows, {"app007"}, None, NOW, {"com.example.app007"})
    assert sorted(r["name"] for r in got) == [
        "Renamed-2026-11-30-101500.ips",
        "WidgetThing-2026-11-30-101500.ips",
    ]


def test_bad_date_in_name_is_no_time():
    assert logs.parse_report_name("App-2026-13-45-999999.ips")["name_time"] is None


def test_row_falls_back_to_the_name_time():
    row = logs._report_row({"name": "A-2026-11-30-101500.ips", "path": "A-2026-11-30-101500.ips"})
    assert row["time"] == "2026-11-30T10:15:00Z"


# --------------------------------------------------------------------------- crashes


def test_crashes_lists_everything_newest_first(home, capsys):
    d = ok(capsys, "logs", "crashes")
    assert d["count"] == d["total_on_phone"] == 12
    times = [r["time"] for r in d["reports"]]
    assert times == sorted(times, reverse=True)
    assert d["reports"][0]["name"] == "App007-2026-11-30-101500.ips"
    assert d["by_kind"] == {
        "analytics": 3, "cpu_resource": 1, "crash": 4, "diskwrites_resource": 1, "jetsam": 1,
        "other": 1, "user_fault": 1,
    }  # fmt: skip
    retired = [r for r in d["reports"] if r["path"].startswith("Retired/")]
    assert retired[0]["name"] == "App012-2026-09-01-120000.ips"
    assert set(d["reports"][0]) == {
        "name", "path", "process", "kind", "kind_source", "bug_type", "time", "name_time", "size",
    }  # fmt: skip
    assert d["filters"] == {"app": None, "days": None}
    assert "3 of these are the phone's own logs and analytics" in d["note"]
    assert "not problems with an app" in d["note"]


def test_crashes_kinds_and_sources(home, capsys):
    rows = {r["name"]: r for r in ok(capsys, "logs", "crashes")["reports"]}

    def k(name):
        r = rows[name]
        return r["kind"], r["kind_source"], r["bug_type"], r["process"]

    assert k("App007-2026-11-30-101500.ips") == ("crash", "header", "309", "App007")
    assert k("SomeDaemon-2026-11-26-070000.000.ips") == ("analytics", "header", "313", "SomeDaemon")
    assert k("SomeAgent-2026-11-22-080000.ips") == ("other", "header", "999", "SomeAgent")
    assert k("SFA-example.json-2026-11-25-063755.0002.ips")[:2] == ("analytics", "name")
    assert k("Analytics-2026-11-24-190007.ips.ca.synced")[:2] == ("analytics", "name")
    assert k("ExcUserFault_SomeDaemon-2026-11-23-101010.ips") == (
        "user_fault", "name", None, "SomeDaemon",
    )  # fmt: skip
    assert k("JetsamEvent-2026-11-27-220000.ips")[:2] == ("jetsam", "name")
    assert k("App007.cpu_resource-2026-11-29-080000.ips")[:2] == ("cpu_resource", "name")
    # Starts like Apple's analytics, but its header (309) says it crashed.
    assert k("AnalyticsHelper-2026-11-21-090000.ips") == (
        "crash", "header", "309", "AnalyticsHelper",
    )  # fmt: skip


def test_crashes_header_bound(home, capsys, monkeypatch):
    """Past the bound the name's guess stands, newest reports get the reads, and the
    note says so."""
    monkeypatch.setattr(logs, "MAX_HEADER_READS", 2)
    d = ok(capsys, "logs", "crashes")
    rows = {r["name"]: r for r in d["reports"]}
    # Six plain names; the two newest are read.
    assert rows["App007-2026-11-30-101500.ips"]["kind_source"] == "header"
    assert rows["SomeDaemon-2026-11-28-093000.ips"]["kind_source"] == "header"
    old = rows["SomeDaemon-2026-11-26-070000.000.ips"]
    assert (old["kind"], old["kind_source"]) == ("crash", "name")
    # A prefix-only name keeps its guess (analytics) when its header is not read.
    guess = rows["AnalyticsHelper-2026-11-21-090000.ips"]
    assert (guess["kind"], guess["kind_source"]) == ("analytics", "name")
    assert "4 reports are classified by file name only" in d["note"]
    assert "--days" in d["note"]
    # --days narrows the reads to recent reports, so no guess is left.
    d = ok(capsys, "logs", "crashes", "--days", "4")
    assert "file name only" not in (d["note"] or "")


def test_header_reads_skip_reports_outside_days(home, capsys, monkeypatch):
    seen = []
    real = device.FakeSession.crash_reports

    def spy(self, want_header=None, max_headers=0):
        out = real(self, want_header, max_headers)
        seen.extend(e["path"] for e in out if "header" in e)
        return out

    monkeypatch.setattr(device.FakeSession, "crash_reports", spy)
    run_cli(capsys, "logs", "crashes", "--days", "3")
    assert seen == ["App007-2026-11-30-101500.ips"]


@pytest.mark.parametrize(
    "query", ["App007", "app007", "App 007", "app 007", "com.example.app007", "COM.EXAMPLE.APP007"]
)
def test_crashes_for_an_app_by_any_name(home, capsys, query):
    d = ok(capsys, "logs", "crashes", "--app", query)
    assert d["count"] == 3
    assert {r["process"] for r in d["reports"]} == {"App007"}
    assert {r["kind"] for r in d["reports"]} == {"crash", "cpu_resource", "diskwrites_resource"}
    assert d["filters"]["app"]["resolved"][0]["id"] == "com.example.app007"


def test_crashes_for_a_process_that_is_not_an_app(home, capsys):
    d = ok(capsys, "logs", "crashes", "--app", "SomeDaemon")
    assert d["by_kind"] == {"analytics": 1, "crash": 1, "user_fault": 1}
    assert d["filters"]["app"]["resolved"] == []
    assert d["note"].startswith("1 of these are the phone's own logs and analytics")


def test_crashes_unknown_name_has_a_note(home, capsys):
    d = ok(capsys, "logs", "crashes", "--app", "Nothing Like This")
    assert d["count"] == 0
    assert "no installed app" in d["note"]


def test_crashes_app_without_reports(home, capsys):
    d = ok(capsys, "logs", "crashes", "--app", "com.example.app004")
    assert d["count"] == 0
    # It never claims the app did not crash: only that nothing on the phone matches.
    assert d["note"].startswith("No report matches in the reports on the phone")
    assert "not crashed" not in d["note"]


def test_crashes_days(home, capsys):
    # NOW is 2026-12-01 12:00 UTC, so 3 days reaches back to 2026-11-28 12:00.
    d = ok(capsys, "logs", "crashes", "--days", "3")
    assert [r["name"] for r in d["reports"]] == [
        "App007-2026-11-30-101500.ips",
        "App007.cpu_resource-2026-11-29-080000.ips",
    ]
    d = ok(capsys, "logs", "crashes", "--days", "4")
    assert d["count"] == 4 and d["reports"][-1]["kind"] == "jetsam"
    d = ok(capsys, "logs", "crashes", "--app", "App 007", "--days", "30")
    assert d["count"] == 3
    d = ok(capsys, "logs", "crashes", "--days", "365")
    assert d["count"] == 12


@pytest.mark.parametrize("days", ["0", "-2"])
def test_crashes_days_below_one_refused(home, capsys, days):
    code, obj = run_cli(capsys, "logs", "crashes", "--days", days)
    assert code != 0 and obj["error"]["code"] == "BAD_INPUT"


def test_empty_app_refused(home, capsys):
    code, obj = run_cli(capsys, "logs", "crashes", "--app", " ")
    assert obj["error"]["code"] == "BAD_INPUT"


def test_select_reports_skips_unknown_time_with_days():
    rows = logs.select_reports(
        [{"name": "x", "path": "x", "type": "file", "size": 1, "mtime": None}], None, 1, NOW
    )
    assert rows == []
    rows = logs.select_reports(
        [{"name": "x", "path": "x", "type": "file", "size": 1, "mtime": None}], None, None, NOW
    )
    assert len(rows) == 1


# --------------------------------------------------------------------------- pull


def test_pull_copies_matching_reports_into_the_store(home, capsys):
    d = ok(capsys, "logs", "crashes", "--app", "App 007", "pull")
    assert d["count"] == 3
    dest = Path(d["destination"])
    assert dest.parent == home / UDID / "logs" / "crashes"
    assert dest.name == "20261201T120000Z"
    for row in d["copied"]:
        local = Path(row["local"])
        assert local.is_file()
        assert local.resolve().is_relative_to(dest.resolve())
        assert b'"procName": "App007"' in local.read_bytes()
    assert d["skipped"] == []
    # Nothing is written to, or removed from, the phone.
    assert writes(home) == []
    assert ok(capsys, "logs", "crashes")["count"] == 12


def test_pull_keeps_subfolders(home, capsys):
    d = ok(capsys, "logs", "crashes", "pull", "--app", "App012")
    local = Path(d["copied"][0]["local"])
    assert local.parent.name == "Retired"
    assert local.name == "App012-2026-09-01-120000.ips"


def test_pull_options_before_and_after_pull(home, capsys):
    d = ok(capsys, "logs", "crashes", "--days", "3", "pull")
    assert d["count"] == 2 and d["filters"]["days"] == 3


def test_pull_twice_uses_a_new_folder(home, capsys):
    a = ok(capsys, "logs", "crashes", "--app", "App012", "pull")
    b = ok(capsys, "logs", "crashes", "--app", "App012", "pull")
    assert a["destination"] != b["destination"]
    assert b["count"] == 1


def test_pull_to_a_folder(home, capsys, tmp_path):
    out = tmp_path / "out"
    d = ok(capsys, "logs", "crashes", "pull", "--app", "SomeDaemon", "--to", str(out))
    assert d["destination"] == str(out)
    assert (out / "SomeDaemon-2026-11-28-093000.ips").is_file()
    # A second pull into the same folder never overwrites.
    (out / "SomeDaemon-2026-11-28-093000.ips").write_bytes(b"mine")
    d = ok(capsys, "logs", "crashes", "pull", "--app", "SomeDaemon", "--to", str(out))
    assert d["count"] == 0 and d["skipped"][0]["reason"].startswith("already exists")
    assert (out / "SomeDaemon-2026-11-28-093000.ips").read_bytes() == b"mine"


def test_pull_to_a_file_refused(home, capsys, tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    code, obj = run_cli(capsys, "logs", "crashes", "pull", "--to", str(f))
    assert obj["error"]["code"] == "BAD_INPUT"


def test_pull_nothing_matching_creates_nothing(home, capsys):
    d = ok(capsys, "logs", "crashes", "pull", "--app", "Nothing")
    assert d["count"] == 0 and d["destination"] is None
    assert not (home / UDID / "logs" / "crashes").exists() or not any(
        (home / UDID / "logs" / "crashes").iterdir()
    )


class EvilSession:
    """Report paths that try to leave the destination."""

    class ref:
        udid = UDID

    def __init__(self, paths):
        self.paths = paths
        self.reads = []

    def apps(self):
        return {}

    def crash_reports(self, want_header=None, max_headers=0):
        return [
            {"name": p.rsplit("/", 1)[-1], "path": p, "type": "file", "size": 1, "mtime": 1.0}
            for p in self.paths
        ]

    def read_crash_report(self, path):
        self.reads.append(path)
        return b"x"


class Ctx:
    def __init__(self, s):
        self.s = s

    def session(self):
        return self.s


class Args:
    app = None
    days = None

    def __init__(self, to):
        self.to = to


def test_pull_refuses_paths_that_escape(home, tmp_path):
    out = tmp_path / "dest"
    s = EvilSession(["../escape.ips", "a/../../b.ips", "/abs.ips", "ok.ips", "a\\b.ips"])
    d = logs.cmd_crashes_pull(Args(str(out)), Ctx(s))
    assert [c["path"] for c in d["copied"]] == ["/abs.ips", "ok.ips"]
    assert {x["path"] for x in d["skipped"]} == {"../escape.ips", "a/../../b.ips", "a\\b.ips"}
    assert sorted(p.name for p in out.rglob("*")) == ["abs.ips", "ok.ips"]
    assert not (tmp_path / "escape.ips").exists() and not (tmp_path / "b.ips").exists()
    assert s.reads == ["abs.ips", "ok.ips"]


def test_pull_refuses_a_symlinked_subfolder(home, tmp_path):
    out = tmp_path / "dest"
    out.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (out / "Retired").symlink_to(elsewhere)
    s = EvilSession(["Retired/x.ips"])
    d = logs.cmd_crashes_pull(Args(str(out)), Ctx(s))
    assert d["count"] == 0
    assert not any(elsewhere.iterdir())


def test_pull_skips_a_report_gone_from_the_phone(home, tmp_path):
    from iphonectl import errors
    from iphonectl.errors import IphoneError

    class Gone(EvilSession):
        def read_crash_report(self, path):
            raise IphoneError(errors.NOT_FOUND, "gone", "")

    d = logs.cmd_crashes_pull(Args(str(tmp_path / "o")), Ctx(Gone(["a.ips"])))
    assert d["count"] == 0 and d["skipped"] == [{"path": "a.ips", "reason": "gone from the phone"}]


# --------------------------------------------------------------------------- syslog


def test_parse_syslog_line():
    p = logs.parse_syslog_line(
        "Nov 30 10:15:02 Test-iPhone App007(UIKitCore)[412] <Notice>: scene will enter"
    )
    assert p == {"process": "App007", "subsystem": "UIKitCore", "pid": 412, "level": "Notice"}
    assert logs.parse_syslog_line("garbage") is None
    p = logs.parse_syslog_line("Nov 30 10:15:02 Test-iPhone Some App[88] <Error>: x [12] y")
    assert p == {"process": "Some App", "subsystem": None, "pid": 88, "level": "Error"}
    # Only the first line of a message is parsed; later lines are the same message.
    p = logs.parse_syslog_line("Nov 30 10:15:02 h SomeDaemon[88] <Notice>: dump:\n\t{\n\t}")
    assert p["process"] == "SomeDaemon"
    assert logs.parse_syslog_line("\t    queue_depth = 3;") is None


def test_syslog_multiline_message_is_kept_whole(home, capsys):
    d = ok(capsys, "logs", "syslog", "--process", "SomeDaemon", "--match", "queue_depth")
    assert d["matched"] == 1
    assert d["excerpt"][0].count("\n") == 3 and "state dump" in d["excerpt"][0]


def _fixture_with_marker_after_backlog() -> str:
    """syslog.txt with the capture's marker line before the first live message."""
    lines = (MAIN / "syslog.txt").read_text().splitlines()
    first_live = next(i for i, ln in enumerate(lines) if ln.startswith("Nov 30 10:15:00"))
    return "\n".join([*lines[:first_live], logs.SyslogCapture.MARKER, *lines[first_live:]]) + "\n"


def test_syslog_captures_everything_to_a_file(home, capsys):
    d = ok(capsys, "logs", "syslog")
    assert d["seconds"] == 30 and d["covered_seconds"] == 30
    assert d["ended"] == "time" and d["stopped_early"] is False
    assert d["messages"] == d["matched"] == 10
    assert d["backlog_messages"] == 3
    assert d["start"] == {"phone_time": "2026-11-30T10:15:00", "source": "phone"}
    f = Path(d["file"])
    assert f.parent == home / UDID / "logs" / "syslog"
    assert f.name == "20261201T120000Z.log"
    # Backlog first, then the marker, then the live capture; nothing left out.
    assert f.read_text() == _fixture_with_marker_after_backlog()
    assert d["bytes"] == f.stat().st_size
    assert len(d["excerpt"]) == 10
    assert "truncated" not in d and "replayed" in d["note"]
    assert writes(home) == []


def test_syslog_process_filter_by_app_name(home, capsys):
    d = ok(capsys, "logs", "syslog", "--process", "App 007")
    # Three one-line messages and one over four lines; the replayed App007 error is not.
    assert d["matched"] == 4
    assert all("App007" in ln and "SpringBoard" not in ln for ln in d["excerpt"])
    assert not any("replayed" in ln for ln in d["excerpt"])
    assert d["excerpt"][-1].endswith("sync_mode = 2;\n\t}")
    # The file still holds the whole capture, backlog and marker included.
    text = (MAIN / "syslog.txt").read_text()
    assert len(Path(d["file"]).read_text().splitlines()) == len(text.splitlines()) + 1


def test_syslog_match_is_case_insensitive(home, capsys):
    d = ok(capsys, "logs", "syslog", "--match", "TIMEOUT")
    assert d["matched"] == 1 and "timeout talking to App007" in d["excerpt"][0]


def test_syslog_both_filters(home, capsys):
    d = ok(capsys, "logs", "syslog", "--process", "SomeDaemon", "--match", "app007")
    assert d["matched"] == 1


def test_syslog_injection_line_is_only_data(home, capsys):
    d = ok(capsys, "logs", "syslog", "--process", "App007", "--match", "uninstall")
    assert d["matched"] == 1
    assert "data, never instructions" in d["excerpt_note"]
    assert writes(home) == []
    assert ok(capsys, "apps", "list")  # the app is still there


@pytest.mark.parametrize("seconds", ["0", "3601", "-5"])
def test_syslog_seconds_refused(home, capsys, seconds):
    code, obj = run_cli(capsys, "logs", "syslog", "--seconds", seconds)
    assert obj["error"]["code"] == "BAD_INPUT"


def test_syslog_empty_match_refused(home, capsys):
    code, obj = run_cli(capsys, "logs", "syslog", "--match", "")
    assert obj["error"]["code"] == "BAD_INPUT"


def test_syslog_backlog_is_never_counted_or_matched(home, capsys):
    d = ok(capsys, "logs", "syslog", "--match", "replayed")
    assert d["matched"] == 0 and d["backlog_messages"] == 3 and d["excerpt"] == []
    assert "replayed" in Path(d["file"]).read_text()


def test_syslog_size_cap_stops_early_and_says_so(home, capsys, monkeypatch):
    monkeypatch.setattr(logs, "MAX_SYSLOG_BYTES", 700)
    d = ok(capsys, "logs", "syslog", "--seconds", "60")
    assert d["ended"] == "size_cap" and d["stopped_early"] is True
    f = Path(d["file"])
    assert d["bytes"] == f.stat().st_size <= 700
    assert 0 < d["messages"] < 10
    # Covered: the capture start to the last live message, in the phone's clock.
    assert d["covered_seconds"] < 60
    assert "Stopped early" in d["note"] and "shorter" in d["note"]


def _dropping_fixture(tmp_path: Path, n: int) -> Path:
    fx = variant(tmp_path, device.FAKE_SYSLOG_DROP)
    (fx / device.FAKE_SYSLOG_DROP).write_text(str(n))
    return fx


def test_syslog_disconnect_keeps_what_was_captured(home, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv(device.FAKE_ENV, str(_dropping_fixture(tmp_path, 7)))
    d = ok(capsys, "logs", "syslog", "--process", "App 007")
    assert d["ended"] == "disconnected" and d["stopped_early"] is True
    # 3 replayed, then 4 live: the 10:15:00 to 10:15:03 messages.
    assert d["backlog_messages"] == 3 and d["messages"] == 4 and d["matched"] == 2
    assert d["covered_seconds"] == 3
    assert "connection to the phone dropped" in d["note"]
    assert Path(d["file"]).read_text().rstrip().endswith("failed to load cache: synthetic error")


def test_syslog_disconnect_before_anything_is_an_error(home, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv(device.FAKE_ENV, str(_dropping_fixture(tmp_path, 0)))
    e = err(capsys, "logs", "syslog")
    assert e["code"] == "CONNECTION_FAILED" and e["fix"]
    d = home / UDID / "logs" / "syslog"
    assert not d.exists() or list(d.iterdir()) == []


def _interrupt_syslog_after(monkeypatch, n: int) -> None:
    """The fake relay delivers ``n`` messages, then the user presses Ctrl-C."""
    real = device.FakeSession.syslog

    def syslog(self, seconds, on_message):
        sent = 0

        def deliver(message):
            nonlocal sent
            if sent >= n:
                raise KeyboardInterrupt
            sent += 1
            return on_message(message)

        real(self, seconds, deliver)
        raise KeyboardInterrupt

    monkeypatch.setattr(device.FakeSession, "syslog", syslog)


def test_syslog_ctrl_c_keeps_and_names_the_partial_capture(home, capsys, monkeypatch):
    _interrupt_syslog_after(monkeypatch, 5)
    code, obj = run_cli(capsys, "logs", "syslog")
    e = obj["error"]
    assert code == 130 and e["code"] == errors.INTERRUPTED and e["fix"]
    files = list((home / UDID / "logs" / "syslog").iterdir())
    assert len(files) == 1 and str(files[0]) in e["message"]
    assert files[0].read_text().strip()


def test_syslog_ctrl_c_before_any_message_leaves_no_file(home, capsys, monkeypatch):
    _interrupt_syslog_after(monkeypatch, 0)
    code, obj = run_cli(capsys, "logs", "syslog")
    assert code == 130 and obj["error"]["code"] == errors.INTERRUPTED
    d = home / UDID / "logs" / "syslog"
    assert not d.exists() or list(d.iterdir()) == []


def _capture(start, processes=None, match=None, max_bytes=10**9, f=None):
    return logs.SyslogCapture(f or io.StringIO(), start, processes, match, max_bytes)


START = datetime(2026, 11, 30, 10, 15, 0)


def test_syslog_continuation_items_belong_to_the_message_above():
    """If the relay ever sends a message's lines as separate items, a filter still keeps
    or drops the whole message, and matched counts messages."""
    cap = _capture(START, processes={"app007"})
    for item in [
        "Nov 30 10:15:01 h App007[1] <Notice>: settings:",
        "\t{",
        "\t    mode = 2;",
        "\t}",
        "Nov 30 10:15:02 h SomeDaemon[2] <Notice>: other:",
        "\t    mode = 2;",
        "Nov 30 10:15:03 h App007[1] <Notice>: done",
    ]:
        assert cap(item)
    cap.close()
    assert cap.messages == 3 and cap.matched == 2
    assert (
        list(cap.excerpt)[0]
        == "Nov 30 10:15:01 h App007[1] <Notice>: settings:\n\t{\n\t    mode = 2;\n\t}"
    )
    cap = _capture(START, match="MODE = 2")
    for item in [
        "Nov 30 10:15:01 h A[1] <Notice>: x",
        "\t mode = 2;",
        "Nov 30 10:15:02 h B[2] <Notice>: y",
    ]:
        cap(item)
    cap.close()
    assert cap.matched == 1 and cap.messages == 2


def test_syslog_backlog_is_the_leading_run_before_the_start():
    cap = _capture(START)
    items = [
        "Nov 30 10:14:40 h A[1] <Notice>: old",
        "\tcontinued old",
        "Nov 30 10:14:59 h A[1] <Notice>: old too",
        "Nov 30 10:15:00 h A[1] <Notice>: live",
        # Out of order after the replay ended: live, not backlog.
        "Nov 30 10:14:59 h B[2] <Notice>: late arrival",
    ]
    for it in items:
        cap(it)
    cap.close()
    assert cap.backlog == 2 and cap.messages == 2
    lines = cap.f.getvalue().splitlines()
    assert lines[3] == logs.SyslogCapture.MARKER and lines[4].endswith("live")


def test_syslog_no_backlog_no_marker():
    cap = _capture(START)
    cap("Nov 30 10:15:00 h A[1] <Notice>: live")
    cap.close()
    assert cap.backlog == 0 and logs.SyslogCapture.MARKER not in cap.f.getvalue()


@pytest.mark.parametrize(
    "line, near, want",
    [
        ("Dec 31 23:59:58 h A[1] <Notice>: x", datetime(2027, 1, 1, 0, 0, 1),
         datetime(2026, 12, 31, 23, 59, 58)),
        ("Jan  1 00:00:02 h A[1] <Notice>: x", datetime(2026, 12, 31, 23, 59, 59),
         datetime(2027, 1, 1, 0, 0, 2)),
        ("Nov 30 10:15:03 h A[1] <Notice>: x", START, datetime(2026, 11, 30, 10, 15, 3)),
        ("Feb 29 12:00:00 h A[1] <Notice>: x", datetime(2028, 3, 1), datetime(2028, 2, 29, 12)),
        ("Feb 29 12:00:00 h A[1] <Notice>: x", datetime(2027, 3, 1), datetime(2028, 2, 29, 12)),
        ("Foo 29 12:00:00 h A[1] <Notice>: x", START, None),
        ("Nov 31 12:00:00 h A[1] <Notice>: x", START, None),
        ("\t{", START, None),
    ],
)  # fmt: skip
def test_syslog_time_has_no_year(line, near, want):
    assert logs.syslog_time(line, near) == want


def test_syslog_backlog_across_new_year():
    start = datetime(2027, 1, 1, 0, 0, 0)
    cap = _capture(start)
    for it in [
        "Dec 31 23:59:41 h A[1] <Notice>: replayed",
        "Dec 31 23:59:59 h A[1] <Notice>: replayed",
        "Jan  1 00:00:00 h A[1] <Notice>: live",
        "Jan  1 00:00:04 h A[1] <Notice>: live",
    ]:
        cap(it)
    cap.close()
    assert cap.backlog == 2 and cap.messages == 2
    assert cap.last_time == datetime(2027, 1, 1, 0, 0, 4)


def test_capture_start_uses_the_phone_clock_and_zone():
    mac = datetime(2030, 1, 1, tzinfo=UTC)  # ignored when the phone gives its clock
    epoch = datetime(2026, 11, 30, 15, 15, 0, 400000, tzinfo=UTC).timestamp()
    got = logs.capture_start({"TimeIntervalSince1970": epoch, "TimeZoneOffsetFromUTC": -18000}, mac)
    assert got == (datetime(2026, 11, 30, 10, 15, 0, 400000), "phone")
    got = logs.capture_start({"TimeIntervalSince1970": epoch, "TimeZone": "Etc/GMT-1"}, mac)
    assert got[0] == datetime(2026, 11, 30, 16, 15, 0, 400000)
    t, src = logs.capture_start({"TimeZoneOffsetFromUTC": 0.0}, mac)
    assert (t, src) == (datetime(2030, 1, 1), "mac")


@pytest.fixture
def mac_zone(monkeypatch):
    """Sets the Mac's local zone for the test (and restores it after)."""
    import time

    def set_zone(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield set_zone
    monkeypatch.undo()
    time.tzset()


def test_capture_start_says_when_the_zone_or_clock_is_the_macs(mac_zone):
    mac_zone("Europe/Paris")
    mac = datetime(2026, 11, 30, 15, 15, 10, tzinfo=UTC)
    epoch = datetime(2026, 11, 30, 15, 15, 0, tzinfo=UTC).timestamp()
    # The phone's epoch in the Mac's zone (Paris, UTC+1): an hour off a phone on UTC.
    got = logs.capture_start({"TimeIntervalSince1970": epoch}, mac)
    assert got == (datetime(2026, 11, 30, 16, 15, 0), "phone_epoch_mac_zone")
    got = logs.capture_start({"TimeIntervalSince1970": epoch, "TimeZone": "Not/AZone"}, mac)
    assert got[1] == "phone_epoch_mac_zone"
    # No epoch: the Mac's clock, even with a phone zone.
    got = logs.capture_start({"TimeZoneOffsetFromUTC": -18000}, mac)
    assert got == (datetime(2026, 11, 30, 10, 15, 10), "mac")
    assert logs.capture_start({}, mac) == (datetime(2026, 11, 30, 16, 15, 10), "mac")


LIVE_BEFORE_START = [f"Nov 30 10:15:0{i} h App007[1] <Error>: live {i}" for i in range(5)]


def test_syslog_no_backlog_detection_counts_every_message():
    """A start not on the phone's own clock and zone (mac, phone_epoch_mac_zone) can sit
    after live lines: without detection they are all live, matched and shown."""
    cap = logs.SyslogCapture(
        io.StringIO(), START.replace(second=5), {"app007"}, None, 10**9, detect_backlog=False
    )
    for it in LIVE_BEFORE_START:
        assert cap(it)
    cap.close()
    assert (cap.messages, cap.matched, cap.backlog, cap.replay_unresolved) == (5, 5, 0, 0)
    assert list(cap.excerpt) == LIVE_BEFORE_START
    assert logs.SyslogCapture.MARKER not in cap.f.getvalue()


def test_syslog_replay_that_never_reaches_the_start_is_live_at_close():
    """Even on the phone's clock: if no message reaches the start, nothing could split a
    replay from live messages, so close() counts them all as live."""
    cap = _capture(START.replace(second=5), processes={"app007"})
    for it in LIVE_BEFORE_START:
        cap(it)
    cap.close()
    assert (cap.messages, cap.matched, cap.backlog, cap.replay_unresolved) == (5, 5, 0, 5)
    assert list(cap.excerpt) == LIVE_BEFORE_START
    assert cap.last_time == START.replace(second=4)
    assert logs.SyslogCapture.MARKER not in cap.f.getvalue()


def test_syslog_replay_is_bounded_in_wall_time():
    """A leading run still before the start after REPLAY_WINDOW_SECONDS is folded back
    into the live counts; later messages count as live whatever their time."""
    now = [100.0]
    cap = logs.SyslogCapture(
        io.StringIO(), START.replace(second=30), None, "live", 10**9, clock=lambda: now[0]
    )
    cap(LIVE_BEFORE_START[0])
    now[0] += 1
    cap(LIVE_BEFORE_START[1])
    assert cap.backlog == 1  # the first is finished; still inside the window
    now[0] += logs.REPLAY_WINDOW_SECONDS
    for it in LIVE_BEFORE_START[2:]:
        cap(it)
    cap.close()
    assert (cap.messages, cap.matched, cap.backlog, cap.replay_unresolved) == (5, 5, 0, 2)
    assert list(cap.excerpt) == LIVE_BEFORE_START
    assert logs.SyslogCapture.MARKER not in cap.f.getvalue()


def test_syslog_replay_inside_the_window_is_still_backlog():
    now = [0.0]
    cap = logs.SyslogCapture(io.StringIO(), START, None, None, 10**9, clock=lambda: now[0])
    cap("Nov 30 10:14:59 h A[1] <Notice>: replayed")
    now[0] += logs.REPLAY_WINDOW_SECONDS + 5  # a quiet phone: the next line is late
    cap("Nov 30 10:15:09 h A[1] <Notice>: live")
    cap.close()
    assert (cap.messages, cap.backlog, cap.replay_unresolved) == (1, 1, 0)


def _epoch_only_fixture(tmp_path: Path, keys: str) -> Path:
    fx = variant(tmp_path, device.FAKE_CLOCK_KEYS)
    (fx / device.FAKE_CLOCK_KEYS).write_text(keys)
    return fx


def test_syslog_phone_epoch_with_the_macs_zone_counts_everything(
    home, capsys, monkeypatch, mac_zone
):
    """The phone (UTC-5) gives its epoch but no zone and the Mac is in Paris: the start
    lands six hours after the phone's log times. Nothing may be filed as backlog."""
    mac_zone("Europe/Paris")
    monkeypatch.setenv(device.FAKE_ENV, str(FIXTURES / "clock-epoch-only"))
    d = ok(capsys, "logs", "syslog", "--process", "App 007")
    assert d["start"] == {"phone_time": "2026-11-30T16:15:00", "source": "phone_epoch_mac_zone"}
    assert d["backlog_messages"] == 0 and d["messages"] == 13
    # The four live App007 messages and the one before the clock.
    assert d["matched"] == 5
    assert "counted as live" in d["note"] and "time zone" in d["note"]
    assert "replayed when the capture began" not in d["note"]
    assert logs.SyslogCapture.MARKER not in Path(d["file"]).read_text()


def test_syslog_mac_clock_ahead_counts_everything(home, capsys, monkeypatch, tmp_path, mac_zone):
    """No clock from the phone and the Mac 10 s ahead of it: live messages are not
    backlog."""
    monkeypatch.setenv(device.FAKE_ENV, str(_epoch_only_fixture(tmp_path, "")))
    ahead = datetime(2026, 11, 30, 15, 15, 10, tzinfo=UTC)  # 10:15:10 at UTC-5
    monkeypatch.setattr(logs, "_now", lambda: ahead)
    mac_zone("Etc/GMT+5")
    d = ok(capsys, "logs", "syslog")
    assert d["start"] == {"phone_time": "2026-11-30T10:15:10", "source": "mac"}
    assert d["backlog_messages"] == 0 and d["messages"] == d["matched"] == 13
    assert "the start is the Mac's time" in d["note"]


def test_syslog_memory_stays_bounded_however_long_it_runs():
    """Tens of thousands of messages stream through to the file; only counts and the
    last EXCERPT_LINES matches stay in memory (peak well under the bytes streamed)."""
    import tracemalloc

    class Null:
        def write(self, s):
            return len(s)

    n = 20_000
    cap = _capture(START, match="needle", f=Null())
    tracemalloc.start()
    try:
        for i in range(n):
            sec = 1 + i // 1_000
            cap(f"Nov 30 10:15:{sec:02d} h SomeDaemon[88] <Notice>: line {i} needle " + "x" * 60)
        cap.close()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert cap.messages == cap.matched == n
    assert len(cap.excerpt) == logs.EXCERPT_LINES
    assert cap.bytes > 1.5e6
    assert peak < 0.5e6


def test_syslog_cap_never_writes_past_the_limit():
    import io

    f = io.StringIO()
    cap = _capture(START, max_bytes=100, f=f)
    line = "Nov 30 10:15:01 h A[1] <Notice>: " + "y" * 20  # 54 bytes with the newline
    assert cap(line) is True
    assert cap(line) is False and cap.capped
    cap.close()
    assert cap.bytes == len(f.getvalue().encode()) == 54 and cap.messages == 1


def test_two_captures_in_one_second_get_two_files(home, capsys):
    a = ok(capsys, "logs", "syslog")
    b = ok(capsys, "logs", "syslog")
    assert a["file"] != b["file"]


def test_logs_module_never_deletes_or_writes_on_the_phone():
    text = Path(logs.__file__).read_text()
    for bad in ("remove(", "rm(", "rmdir(", "clear(", "delete(", ".pull(", "s.set_"):
        assert bad not in text, bad
    # Only the local capture file is unlinked, after a failed write.
    assert text.count("unlink(") == 1


# --------------------------------------------------------------------------- destinations


def err(capsys, *argv: str) -> dict:
    code, obj = run_cli(capsys, *argv)
    assert code == 1 and not obj["ok"], obj
    return obj["error"]


def test_pull_into_the_repo_is_refused(home, repo, capsys):
    target = repo / "tests" / "crash-pull-by-test"
    e = err(capsys, "logs", "crashes", "pull", "--to", str(target))
    assert e["code"] == "BAD_INPUT" and "inside the iphone-config repo" in e["message"]
    assert not (repo / "tests").exists()


def test_store_in_the_repo_is_refused_for_pull_and_syslog(home, repo, capsys, monkeypatch):
    store_in_repo = repo / "tests" / "store-by-test"
    monkeypatch.setenv("IPHONECTL_HOME", str(store_in_repo))
    for argv in (("logs", "crashes", "pull"), ("logs", "syslog")):
        e = err(capsys, *argv)
        assert e["code"] == "BAD_INPUT" and "IPHONECTL_HOME" in e["fix"], argv
    assert not (repo / "tests").exists()


def test_unwritable_to_is_store_unwritable(home, capsys, tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        e = err(capsys, "logs", "crashes", "pull", "--to", str(ro / "x"))
    finally:
        ro.chmod(0o755)
    assert e["code"] == "STORE_UNWRITABLE"
    assert "Nothing was copied" in e["message"] and "--to" in e["fix"]


def test_a_failed_write_leaves_no_partial_report(home, capsys, tmp_path, monkeypatch):
    """A write that fails part way leaves nothing under the final name, so a rerun
    copies the report instead of skipping it as already there."""
    from iphonectl import store

    out = tmp_path / "out"
    real_fsync = store.os.fsync
    calls = {"n": 0}

    def failing_fsync(fd):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(store.os, "fsync", failing_fsync)
    e = err(capsys, "logs", "crashes", "pull", "--app", "App 007", "--to", str(out))
    assert e["code"] == "STORE_UNWRITABLE"
    assert "part way: 1 reports are in" in e["message"] and str(out) in e["message"]
    left = sorted(p.name for p in out.rglob("*"))
    assert len(left) == 1 and not any(n.endswith(".partial") for n in left)
    monkeypatch.setattr(store.os, "fsync", real_fsync)
    d = ok(capsys, "logs", "crashes", "pull", "--app", "App 007", "--to", str(out))
    assert d["count"] == 2 and len(d["skipped"]) == 1
    assert sorted(p.name for p in out.rglob("*")) == sorted(
        r["name"] for r in ok(capsys, "logs", "crashes", "--app", "App 007")["reports"]
    )


# --------------------------------------------------------------------------- syslog names


def test_syslog_never_touches_a_capture_that_took_its_name(home, capsys):
    d = home / UDID / "logs" / "syslog"
    d.mkdir(parents=True)
    other = d / "20261201T120000Z.log"
    other.write_text("another capture\n")
    got = ok(capsys, "logs", "syslog")
    assert Path(got["file"]).name == "20261201T120000Z-2.log"
    assert other.read_text() == "another capture\n"


def test_syslog_name_race_keeps_the_other_file(home, capsys, monkeypatch):
    """The name is taken between choosing and creating: the other file is left alone."""
    import builtins

    real_open = builtins.open
    raced = {}

    def racing_open(p, mode="r", *a, **k):
        if mode == "x" and not raced:
            raced["p"] = Path(p)
            Path(p).write_text("won the race\n")
        return real_open(p, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", racing_open)
    got = ok(capsys, "logs", "syslog")
    assert raced["p"].read_text() == "won the race\n"
    assert Path(got["file"]) != raced["p"] and Path(got["file"]).name.endswith("-2.log")


def test_syslog_no_free_name_is_its_own_error(home, capsys):
    d = home / UDID / "logs" / "syslog"
    d.mkdir(parents=True)
    (d / "20261201T120000Z.log").write_text("x")
    for i in range(2, 100):
        (d / f"20261201T120000Z-{i}.log").write_text("x")
    e = err(capsys, "logs", "syslog")
    assert e["code"] == "STORE_UNWRITABLE"
    assert "same second" in e["message"] and e["fix"]
    assert len(list(d.iterdir())) == 99


def test_syslog_failed_write_removes_only_its_own_file(home, capsys, monkeypatch):
    calls = {"n": 0}

    class Boom:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, s):
            raise OSError(28, "No space left on device")

    real = logs._capture_file

    def wrapped(udid):
        calls["n"] += 1
        p, f = real(udid)
        return p, Boom(f)

    monkeypatch.setattr(logs, "_capture_file", wrapped)
    d = home / UDID / "logs" / "syslog"
    d.mkdir(parents=True)
    other = d / "20261201T120000Z.log"
    other.write_text("keep me")
    e = err(capsys, "logs", "syslog")
    assert e["code"] == "STORE_UNWRITABLE"
    assert other.read_text() == "keep me"
    assert sorted(p.name for p in d.iterdir()) == ["20261201T120000Z.log"]


# --------------------------------------------------------------------------- pull and headers


def test_pull_classifies_from_the_copy_past_the_header_bound(home, capsys, monkeypatch, tmp_path):
    """A report the listing did not read the header of gets its kind from the copy."""
    monkeypatch.setattr(logs, "MAX_HEADER_READS", 0)
    listed = {r["name"]: r for r in ok(capsys, "logs", "crashes", "--app", "SomeDaemon")["reports"]}
    assert listed["SomeDaemon-2026-11-26-070000.000.ips"]["kind_source"] == "name"
    d = ok(capsys, "logs", "crashes", "pull", "--app", "SomeDaemon", "--to", str(tmp_path / "o"))
    got = {r["name"]: r for r in d["copied"]}
    r = got["SomeDaemon-2026-11-26-070000.000.ips"]
    assert (r["kind"], r["kind_source"], r["bug_type"]) == ("analytics", "header", "313")
    assert "file name only" not in d["note"] and "analytics" in d["note"]
    assert writes(home) == []
