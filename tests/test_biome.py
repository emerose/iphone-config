"""biome.py and BiomeSource against synthetic SEGB files and a synthetic sync.db.

Nothing here comes from a real Mac: the writer below builds files in the layout
documented in biome.py, with made-up bundle ids and builds.
"""

from __future__ import annotations

import sqlite3
import struct
import time
import zlib
from pathlib import Path

import pytest
from iphonectl import biome, usage
from iphonectl.biome import FormatError
from iphonectl.usage import BiomeSource, match_biome_peers

PHONE_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
WATCH_ID = "33333333-3333-3333-3333-333333333333"


# ---- writers


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def infocus(t: float, bundle: str, starting: bool, kind: int = 1) -> bytes:
    """One App.InFocus protobuf: type, starting, time, bundle id, plus a version string."""
    b = bundle.encode()
    return (
        _varint(2 << 3) + _varint(kind)
        + _varint(3 << 3) + _varint(1 if starting else 0)
        + _varint((4 << 3) | 1) + struct.pack("<d", t)
        + _varint((6 << 3) | 2) + _varint(len(b)) + b
        + _varint((9 << 3) | 2) + _varint(3) + b"1.0"
    )  # fmt: skip


def segb(
    records: list[tuple[bytes, int]], *, size: int = 4096, bad_crc: frozenset[int] = frozenset()
) -> bytes:
    """A SEGB v2 file. records: [(protobuf, state)]; deleted records are zeroed like on disk."""
    body = bytearray()
    trailer = []
    for i, (pb, state) in enumerate(records):
        crc = zlib.crc32(pb) ^ (1 if i in bad_crc else 0)
        rec = struct.pack("<II", crc, 10) + pb
        if state != biome.STATE_LIVE:
            rec = bytes(len(rec))
        body += rec
        trailer.append((len(body), state, 800000000.0 + i))
        body += bytes((-len(body)) % 4)
    header = biome.MAGIC + struct.pack("<Id", len(records), 800000000.0) + bytes(16)
    tail = b"".join(struct.pack("<IId", *e) for e in reversed(trailer))
    pad = size - len(header) - len(body) - len(tail)
    assert pad >= 0
    return header + bytes(body) + bytes(pad) + tail


def make_sync_db(path: Path, rows=None) -> Path:
    rows = (
        rows
        if rows is not None
        else [
            ("MAC-ID", 1, None, "99A1", 3),
            (PHONE_ID, 0, None, "99B100", 2),
            (OTHER_ID, 0, None, "99B200", 2),
            (WATCH_ID, 0, None, "99C1", 5),
        ]
    )
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE DevicePeer (device_identifier STRING NOT NULL, me BOOLEAN, name STRING, "
        "model STRING, platform INTEGER, last_sync_date INTEGER, "
        "protocol_version INTEGER NOT NULL, ids_device_identifier STRING)"
    )
    for r in rows:
        con.execute("INSERT INTO DevicePeer VALUES (?,?,?,?,?,1700000000,1,NULL)", r)
    con.commit()
    con.close()
    return path


def now_mac() -> float:
    return time.time() - usage.MAC_EPOCH


@pytest.fixture
def store(tmp_path):
    """A Biome tree with the phone, another iPhone and a watch, each with one file."""
    root = tmp_path / "streams"
    remote = root / "restricted" / "App.InFocus" / "remote"
    t = now_mac() - 7200
    files = {
        PHONE_ID: [
            (infocus(t, "com.example.mail", True), 1),
            (infocus(t + 300, "com.example.mail", False), 1),
            (infocus(t + 300, "com.example.maps", True), 1),
            (infocus(t + 420, "com.example.maps", False), 1),
            (infocus(t + 500, "com.example.mail", True), 1),
            (infocus(t + 560, "com.example.mail", False), 1),
            (infocus(t + 600, "com.example.cc", True, kind=3), 1),  # a system scene
            (infocus(t + 610, "com.example.cc", False, kind=3), 1),
            (infocus(t + 700, "com.example.deleted", True), 3),
        ],
        OTHER_ID: [
            (infocus(t, "com.example.games", True), 1),
            (infocus(t + 60, "com.example.games", False), 1),
        ],
        WATCH_ID: [
            (infocus(t, "com.example.workout", True), 1),
            (infocus(t + 60, "com.example.workout", False), 1),
        ],
    }
    for dev, recs in files.items():
        d = remote / dev
        (d / "tombstone").mkdir(parents=True)
        (d / "812345678901234").write_bytes(segb(recs))
    db = make_sync_db(tmp_path / "sync.db")
    return root, db


# ---- SEGB and protobuf parsing


def test_segb_reads_live_records_and_skips_deleted_and_bad_crc():
    recs = [(infocus(1.0, "a.b", True), 1), (infocus(2.0, "c.d", True), 3)]
    recs.append((infocus(3.0, "e.f", True), 1))
    data = segb(recs, bad_crc=frozenset({2}))
    got = [biome.protobuf_fields(b)[6] for _, b in biome.segb_records(data)]
    assert got == [b"a.b"]


def test_segb_rejects_other_files():
    with pytest.raises(FormatError):
        list(biome.segb_records(b"not a segb file" * 10))
    bad_count = biome.MAGIC + struct.pack("<Id", 10**6, 0.0) + bytes(100)
    with pytest.raises(FormatError):
        list(biome.segb_records(bad_count))


def test_protobuf_fields_and_truncation():
    f = biome.protobuf_fields(infocus(12.5, "x.y", False))
    assert (f[2], f[3], f[4], f[6]) == (1, 0, 12.5, b"x.y")
    with pytest.raises(FormatError):
        biome.protobuf_fields(infocus(1.0, "x.y", True)[:-2])
    with pytest.raises(FormatError):
        biome.protobuf_fields(bytes([(1 << 3) | 3]))  # group wire types are not used


def test_infocus_events_drops_impossible_times():
    recs = [(infocus(t, "x.y", True), 1) for t in (float("nan"), float("inf"), -1.0, 1e300)]
    recs.append((infocus(5.0, "ok", True), 1))
    assert list(biome.infocus_events(segb(recs))) == [(5.0, "ok", True)]


def test_infocus_events_keeps_apps_only():
    data = segb([(infocus(1.0, "app", True), 1), (infocus(2.0, "scene", True, kind=3), 1)])
    assert list(biome.infocus_events(data)) == [(1.0, "app", True)]


# ---- folding events into usage


def test_usage_from_events_pairs_and_clips():
    ev = [
        (100.0, "a", True),
        (160.0, "a", False),  # 1 minute
        (160.0, "b", True),  # same instant as a's end
        (280.0, "b", False),  # 2 minutes
        (50.0, "c", True),  # starts before the window: minutes clipped, no launch
        (130.0, "c", False),
        (900.0, "d", False),  # end with no start: ignored
        (950.0, "e", True),  # still open: a launch, no minutes
    ]
    out, newest = biome.usage_from_events(ev, since=100.0, until=1000.0)
    assert out["a"] == {"launches": 1, "minutes": pytest.approx(1)}
    assert out["b"] == {"launches": 1, "minutes": pytest.approx(2)}
    assert out["c"] == {"launches": 0, "minutes": pytest.approx(0.5)}
    assert out["e"] == {"launches": 1, "minutes": 0.0}
    assert "d" not in out and newest == 950.0


def test_usage_from_events_same_app_end_then_restart_at_same_instant():
    ev = [(0.0, "a", True), (60.0, "a", False), (60.0, "a", True), (120.0, "a", False)]
    out, _ = biome.usage_from_events(ev, since=0.0, until=1000.0)
    assert out["a"] == {"launches": 2, "minutes": pytest.approx(2)}


# ---- device peers and matching


def test_device_peers_reads_build_and_platform(tmp_path):
    peers = biome.device_peers(make_sync_db(tmp_path / "s.db"))
    phone = next(p for p in peers if p["id"] == PHONE_ID)
    assert phone["build"] == "99B100" and phone["platform"] == 2 and not phone["me"]
    assert next(p for p in peers if p["id"] == "MAC-ID")["me"]


def test_device_peers_rejects_other_schema(tmp_path):
    p = tmp_path / "s.db"
    sqlite3.connect(p).execute("CREATE TABLE DevicePeer (x)").connection.commit()
    with pytest.raises(FormatError):
        biome.device_peers(p)


def test_match_biome_peers_rules():
    peers = [
        {"id": "M", "me": True, "build": "99B100", "platform": 2},
        {"id": "A", "me": False, "name": None, "build": "99B100", "platform": 2},
        {"id": "B", "me": False, "name": "Alex's iPhone", "build": "99B200", "platform": 2},
        {"id": "W", "me": False, "name": None, "build": "99B100", "platform": 5},
    ]
    ids = lambda r: ([p["id"] for p in r[0]], r[1])  # noqa: E731
    assert ids(match_biome_peers(peers, {"name": "alex’s iphone", "build": "99B100"})) == (
        ["B"],
        "name",
    )
    assert ids(match_biome_peers(peers, {"name": "Other", "build": "99b100"})) == (["A"], "build")
    assert ids(match_biome_peers(peers, {"name": "Other", "build": "1A1"})) == ([], "none")
    assert ids(match_biome_peers(peers, None)) == (["A", "B"], "all-remote")
    # No build and no name match: never guess, even when only one iPhone syncs.
    only = [p for p in peers if p["id"] != "B"]
    assert ids(match_biome_peers(only, {"name": "Other", "build": None})) == ([], "none")


# ---- BiomeSource


def test_source_reads_the_matched_phone_only(store):
    root, db = store
    src = BiomeSource(root, db)
    u = src.read(1, {"name": "Test iPhone", "build": "99B100"})
    assert set(u) == {"com.example.mail", "com.example.maps"}
    assert u["com.example.mail"] == {"launches": 2, "minutes": pytest.approx(6)}
    assert u["com.example.maps"] == {"launches": 1, "minutes": pytest.approx(2)}
    assert src.device_filter["rule"] == "build"
    assert src.device_filter["matched"][0]["build"] == "99B100"
    assert any("h old" in w for w in src.warnings)  # newest event is about two hours ago


def test_source_without_hint_combines_iphones_not_watch(store):
    root, db = store
    src = BiomeSource(root, db)
    u = src.read(1, None)
    assert "com.example.games" in u and "com.example.workout" not in u
    assert any("combined" in w for w in src.warnings)


def test_two_phones_on_one_build_are_flagged_first(store, tmp_path):
    """Usage from two phones on the same build is combined, and that warning leads
    `apps unused`, `usage summary` and `layout score`."""
    from iphonectl import cleanup

    root, _ = store
    db = make_sync_db(
        tmp_path / "same.db",
        [
            ("MAC-ID", 1, None, "99A1", 3),
            (PHONE_ID, 0, None, "99B100", 2),
            (OTHER_ID, 0, None, "99B100", 2),
        ],
    )
    r = usage.get_usage(1, {"name": "Test iPhone", "build": "99B100"}, [BiomeSource(root, db)])
    assert r["available"] and r["device_filter"]["ambiguous"] is True
    assert r["device_filter"]["rule"] == "build"
    assert r["warnings"][0].startswith("Usage is combined from 2 phones")
    assert "com.example.games" in r["usage"]  # the other phone's app counts as used
    # A caller's own warning goes after it, not before.
    w = usage.warnings_with(r, "no phone reachable", None)
    assert w[0] == r["warnings"][0] and w[1] == "no phone reachable"
    inv = [
        {"id": a, "name": a, "type": "user", "hidden": False, "app_clip": False}
        for a in ("com.example.games", "com.example.unused")
    ]
    report = cleanup.unused_report(inv, {}, {**r, "warnings": w}, 1, 10)
    assert report["warnings"][0].startswith("Usage is combined from 2 phones")
    assert [a["id"] for a in report["candidates"]] == ["com.example.unused"]


def test_one_matching_phone_is_not_ambiguous(store):
    root, db = store
    r = usage.get_usage(1, {"build": "99B100"}, [BiomeSource(root, db)])
    assert r["device_filter"]["ambiguous"] is False
    assert not any("combined" in w for w in r["warnings"])
    assert usage.warnings_with(r, "x")[0] == "x"


def test_source_folds_each_phone_separately(tmp_path):
    """Overlapping sessions of one app on two phones must not close each other."""
    root = tmp_path / "streams"
    remote = root / "restricted" / "App.InFocus" / "remote"
    t = now_mac() - 7200
    for dev, (a, z) in {PHONE_ID: (0, 600), OTHER_ID: (60, 120)}.items():
        (remote / dev).mkdir(parents=True)
        recs = [(infocus(t + a, "m", True), 1), (infocus(t + z, "m", False), 1)]
        (remote / dev / "1").write_bytes(segb(recs))
    db = make_sync_db(tmp_path / "sync.db")
    src = BiomeSource(root, db)
    u = src.read(1, None)
    assert u["m"] == {"launches": 2, "minutes": pytest.approx(11)}
    assert all("newest_event" in m for m in src.device_filter["matched"])
    assert sum("h old" in w for w in src.warnings) == 2


def test_source_window_excludes_old_events(tmp_path):
    root = tmp_path / "streams"
    d = root / "restricted" / "App.InFocus" / "remote" / PHONE_ID
    d.mkdir(parents=True)
    t = now_mac() - 40 * 86400
    d.joinpath("1").write_bytes(
        segb([(infocus(t, "old", True), 1), (infocus(t + 60, "old", False), 1)])
    )
    db = make_sync_db(tmp_path / "sync.db")
    with pytest.raises(usage.Unavailable, match="no App.InFocus events"):
        BiomeSource(root, db).read(30, {"build": "99B100"})


def test_source_skips_unreadable_files_with_warning(store):
    root, db = store
    d = root / "restricted" / "App.InFocus" / "remote" / PHONE_ID
    (d / "999").write_bytes(b"garbage")
    src = BiomeSource(root, db)
    assert src.read(1, {"build": "99B100"})
    assert any("1 Biome files" in w for w in src.warnings)


def test_source_unknown_phone_is_unavailable(store):
    root, db = store
    with pytest.raises(usage.Unavailable, match="no Biome sync peer"):
        BiomeSource(root, db).read(1, {"name": "Nope", "build": "1A1"})


def test_source_missing_store(tmp_path):
    ok, reason = BiomeSource(tmp_path / "absent", tmp_path / "sync.db").available()
    assert not ok and "does not exist" in reason


def test_source_permission_denied_mentions_fda(store):
    root, db = store
    remote = root / "restricted" / "App.InFocus" / "remote"
    remote.chmod(0)
    try:
        ok, reason = BiomeSource(root, db).available()
    finally:
        remote.chmod(0o755)
    assert not ok and "Full Disk Access" in reason


def test_source_never_writes(store):
    root, db = store
    before = {p: p.read_bytes() for p in [*root.rglob("*"), db] if p.is_file()}
    BiomeSource(root, db).read(1, {"build": "99B100"})
    after = {p: p.read_bytes() for p in [*root.rglob("*"), db] if p.is_file()}
    assert before == after
    assert sorted(x.name for x in db.parent.iterdir()) == ["streams", "sync.db"]


def test_default_sources_try_biome_first():
    assert [s.name for s in usage.default_sources()] == ["biome", "knowledgeC"]
