"""usage.py against a synthetic knowledgeC-like database. No real Screen Time data."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from conftest import MAIN, run_cli
from iphonectl import cli, device, usage
from iphonectl.usage import (
    BiomeSource,
    KnowledgeCSource,
    get_usage,
    match_peers,
)


@pytest.fixture(autouse=True)
def _real_usage_sources(monkeypatch):
    """These tests point the Screen Time readers at test databases; under the fake phone
    the default would be the fixture's usage.json only."""
    monkeypatch.setattr(
        usage, "default_sources", lambda: [usage.BiomeSource(), usage.KnowledgeCSource()]
    )


PHONE = {"udid": "00000000-0000000000000000", "name": "Test iPhone", "model": "iPhone99,1"}


def now_mac() -> float:
    return time.time() - usage.MAC_EPOCH


def make_db(path: Path, peers=None, rows=None) -> Path:
    """Build a tiny knowledgeC-shaped DB.

    peers: [(pk, deviceid, name, model)]; rows: [(bundle, age_days, minutes, source_pk|None)].
    """
    peers = (
        peers
        if peers is not None
        else [
            (1, "DEV-PHONE", "Test iPhone", "iPhone99,1"),
            (2, "DEV-IPAD", "Test iPad", "iPad13,1"),
        ]
    )
    rows = (
        rows
        if rows is not None
        else [
            ("com.example.mail", 1, 5, 1),
            ("com.example.mail", 2, 3, 1),
            ("com.example.mail", 3, 2, 1),
            ("com.example.maps", 1, 10, 1),
            ("com.example.mail", 1, 60, None),  # the Mac's own usage
            ("com.example.games", 1, 30, 2),  # the iPad
            ("com.example.old", 90, 5, 1),  # outside a 30-day window
        ]
    )
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE ZSYNCPEER (Z_PK INTEGER PRIMARY KEY, ZDEVICEID TEXT, ZNAME TEXT,
                                ZMODEL TEXT, ZRAPPORTID TEXT);
        CREATE TABLE ZSOURCE (Z_PK INTEGER PRIMARY KEY, ZDEVICEID TEXT, ZBUNDLEID TEXT);
        CREATE TABLE ZOBJECT (Z_PK INTEGER PRIMARY KEY, ZSTREAMNAME TEXT, ZVALUESTRING TEXT,
                              ZSTARTDATE REAL, ZENDDATE REAL, ZSOURCE INTEGER);
        """
    )
    for pk, dev, name, model in peers:
        con.execute("INSERT INTO ZSYNCPEER VALUES (?,?,?,?,NULL)", (pk, dev, name, model))
        con.execute("INSERT INTO ZSOURCE VALUES (?,?,NULL)", (pk, dev))
    con.execute("INSERT INTO ZSOURCE VALUES (99, NULL, 'com.apple.mac')")
    base = now_mac()
    for bundle, age, minutes, src in rows:
        start = base - age * 86400
        con.execute(
            "INSERT INTO ZOBJECT (ZSTREAMNAME, ZVALUESTRING, ZSTARTDATE, ZENDDATE, ZSOURCE) "
            "VALUES ('/app/usage', ?, ?, ?, ?)",
            (bundle, start, start + minutes * 60, src if src is not None else 99),
        )
    con.execute(
        "INSERT INTO ZOBJECT (ZSTREAMNAME, ZVALUESTRING, ZSTARTDATE, ZENDDATE, ZSOURCE) "
        "VALUES ('/display/isBacklit', 'x', ?, ?, 1)",
        (base, base + 60),
    )
    con.commit()
    con.close()
    return path


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = make_db(tmp_path / "knowledgeC.db")
    monkeypatch.setattr(usage, "KNOWLEDGE_DB", p)
    monkeypatch.setattr(usage, "BIOME_STREAMS", tmp_path / "no-biome")
    monkeypatch.setattr(usage, "BIOME_SYNC_DB", tmp_path / "no-biome.db")
    return p


# ---- peer matching


def test_match_peers_rules():
    peers = [
        {"deviceid": "A", "name": "Alex’s iPhone", "model": "iPhone99,1"},
        {"deviceid": "B", "name": "Alex's iPhone", "model": "iPhone12,1"},
        {"deviceid": "C", "name": "iPad", "model": "iPad13,1"},
    ]
    m, rule = match_peers(peers, {"name": "Alex's iPhone", "model": "iPhone99,1"})
    assert (rule, [p["deviceid"] for p in m]) == ("name+model", ["A"])
    m, rule = match_peers(peers, {"name": "alex's iphone", "model": "iPhone99,9"})
    assert (rule, [p["deviceid"] for p in m]) == ("name", ["A", "B"])
    m, rule = match_peers(peers, {"name": "Renamed", "model": "iPhone12,1"})
    assert (rule, [p["deviceid"] for p in m]) == ("model", ["B"])
    assert match_peers(peers, {"name": "Other", "model": "iPhone1,1"}) == ([], "none")
    assert match_peers(peers, None) == (peers, "all-remote")


# ---- knowledgeC reader


def test_knowledgec_filters_to_phone_and_window(db):
    src = KnowledgeCSource(db)
    u = src.read(30, PHONE)
    assert set(u) == {"com.example.mail", "com.example.maps"}
    assert u["com.example.mail"]["launches"] == 3
    assert u["com.example.mail"]["minutes"] == pytest.approx(10)
    assert u["com.example.maps"] == {"launches": 1, "minutes": pytest.approx(10)}
    assert src.device_filter["rule"] == "name+model"


def test_knowledgec_no_hint_counts_all_remote_but_not_mac(db):
    u = KnowledgeCSource(db).read(30, None)
    assert set(u) == {"com.example.mail", "com.example.maps", "com.example.games"}
    assert u["com.example.mail"]["launches"] == 3  # the Mac's 60-minute row is excluded


def test_knowledgec_short_window(db):
    u = KnowledgeCSource(db).read(2, PHONE)  # the 2-day-old row falls just outside
    assert set(u) == {"com.example.mail", "com.example.maps"}
    assert u["com.example.mail"]["launches"] == 1


def test_knowledgec_unknown_phone_is_unavailable(db):
    with pytest.raises(usage.Unavailable, match="no Screen Time sync peer"):
        KnowledgeCSource(db).read(30, {"name": "Nope", "model": "iPhone1,1"})


def test_knowledgec_no_phone_rows_is_unavailable(tmp_path):
    p = make_db(tmp_path / "k.db", rows=[("com.example.mail", 1, 5, None)])
    with pytest.raises(usage.Unavailable, match="no /app/usage rows"):
        KnowledgeCSource(p).read(30, PHONE)


def test_knowledgec_missing_file(tmp_path):
    ok, reason = KnowledgeCSource(tmp_path / "absent.db").available()
    assert not ok and "does not exist" in reason


def test_knowledgec_permission_denied_mentions_fda(tmp_path):
    p = make_db(tmp_path / "k.db")
    p.chmod(0)
    try:
        ok, reason = KnowledgeCSource(p).available()
    finally:
        p.chmod(0o600)
    assert not ok and "Full Disk Access" in reason


def test_knowledgec_bad_schema_is_unavailable(tmp_path):
    p = tmp_path / "k.db"
    sqlite3.connect(p).execute("CREATE TABLE ZOTHER (x)").connection.commit()
    with pytest.raises(usage.Unavailable, match="schema"):
        KnowledgeCSource(p).read(30, PHONE)


def test_reader_never_writes(db):
    before = db.read_bytes()
    KnowledgeCSource(db).read(30, PHONE)
    assert db.read_bytes() == before
    assert sorted(x.name for x in db.parent.iterdir()) == ["knowledgeC.db"]


# ---- Biome and the facade


def test_biome_missing_store_is_unavailable(tmp_path):
    ok, reason = BiomeSource(tmp_path / "absent", tmp_path / "sync.db").available()
    assert not ok and "does not exist" in reason


def test_device_hint_carries_build(monkeypatch):
    monkeypatch.setenv(device.FAKE_ENV, str(MAIN))
    ctx = cli.Context(udid=None)
    hint, warning = usage.device_hint(ctx)
    assert warning is None and hint["build"] == "00A000" and hint["model"] == "iPhone99,1"


def test_get_usage_falls_through(tmp_path):
    r = get_usage(30, PHONE, [KnowledgeCSource(tmp_path / "x.db"), BiomeSource(tmp_path / "b")])
    assert r["available"] is False and r["source"] is None
    assert [t["source"] for t in r["tried"]] == ["knowledgeC", "biome"]


def test_get_usage_first_answer_wins(db, tmp_path):
    r = get_usage(30, PHONE, [BiomeSource(tmp_path / "b"), KnowledgeCSource(db)])
    assert r["available"] and r["source"] == "knowledgeC"
    assert r["tried"][0]["source"] == "biome"


# ---- CLI


def test_cli_summary_with_fake_phone(db, monkeypatch, capsys):
    monkeypatch.setenv(device.FAKE_ENV, str(MAIN))
    code, out = run_cli(capsys, "usage", "summary", "--days", "30", "--top", "1")
    assert code == 0 and out["ok"]
    d = out["data"]
    assert d["available"] and d["source"] == "knowledgeC" and d["days"] == 30
    assert d["top"] == [{"id": "com.example.mail", "launches": 3, "minutes": 10.0}]
    assert d["total_apps"] == 2
    assert d["device_filter"]["rule"] == "name+model"


def test_cli_summary_without_phone_warns(db, monkeypatch, capsys, tmp_path):
    empty = tmp_path / "nodevice"
    empty.mkdir()
    monkeypatch.setenv(device.FAKE_ENV, str(empty))
    code, out = run_cli(capsys, "usage", "summary")
    d = out["data"]
    assert code == 0 and d["available"] and d["total_apps"] == 3
    assert any("not filtered" in w for w in d["warnings"])


def test_cli_summary_unavailable_is_ok_envelope(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(usage, "KNOWLEDGE_DB", tmp_path / "absent.db")
    monkeypatch.setattr(usage, "BIOME_STREAMS", tmp_path / "absent")
    monkeypatch.setattr(usage, "BIOME_SYNC_DB", tmp_path / "absent.db")
    monkeypatch.setenv(device.FAKE_ENV, str(MAIN))
    code, out = run_cli(capsys, "usage", "summary")
    assert code == 0 and out["ok"]
    d = out["data"]
    assert d["available"] is False and d["source"] is None
    assert d["reason"] and len(d["tried"]) == 2
