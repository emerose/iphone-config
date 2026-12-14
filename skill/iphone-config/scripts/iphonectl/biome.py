"""Read-only parsing of the Biome stores that hold Screen Time app usage on macOS.

Two pieces, both undocumented by Apple and described from inspection on macOS 27:

* SEGB v2 stream files, e.g. ``~/Library/Biome/streams/restricted/App.InFocus/remote/<id>/<n>``.
  Layout: a 32-byte header (``b"SEGB"``, entry count u32 little-endian, creation time
  f64, padding). Records follow from offset 32. A trailer of 16-byte entries sits at the
  very end of the file, first entry last: ``(end offset u32, state u32, time f64)``, where
  the end offset is relative to offset 32 and each record starts at the previous end
  rounded up to 4. A record is ``crc32 u32, u32, protobuf``; the CRC covers the protobuf.
  State 1 is a live record; other states (3 seen) are deleted and zeroed.
* ``~/Library/Biome/sync/sync.db``, table ``DevicePeer``: one row per synced device, with
  ``device_identifier`` (the ``remote/<id>`` directory name), ``platform`` (2 for the
  iPhones seen), and ``model``, which holds the OS build (e.g. ``99B100``), not a model.
  ``name`` was empty for every row seen.

App.InFocus protobuf fields used: 2 type (1 an app, 3 a system scene such as Control
Center), 3 starting (1 came to the foreground, 0 left it), 4 time (Mac absolute seconds),
6 bundle id. Other fields (versions, transition reasons) are ignored.
"""

from __future__ import annotations

import sqlite3
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

MAGIC = b"SEGB"
HEADER = 32
TRAILER_ENTRY = 16
STATE_LIVE = 1
TYPE_APP = 1
PLATFORM_IOS = 2
# Plausible event times in Mac absolute seconds: 2001 to about 2064.
MIN_TIME, MAX_TIME = 0.0, 2e9


class FormatError(ValueError):
    """A file is not a SEGB v2 file this module understands."""


def segb_records(data: bytes) -> Iterator[tuple[float, bytes]]:
    """Yield (entry time, protobuf bytes) for each live record whose CRC checks out."""
    if len(data) < HEADER or data[:4] != MAGIC:
        raise FormatError("not a SEGB v2 file")
    (count,) = struct.unpack_from("<I", data, 4)
    if count * TRAILER_ENTRY > len(data) - HEADER:
        raise FormatError(f"entry count {count} does not fit the file")
    start = 0
    for i in range(count):
        end, state, ts = struct.unpack_from("<IId", data, len(data) - TRAILER_ENTRY * (i + 1))
        lo, hi = HEADER + start, HEADER + end
        start = (end + 3) & ~3
        if state != STATE_LIVE or hi > len(data) - count * TRAILER_ENTRY or hi - lo < 8:
            continue
        crc = struct.unpack_from("<I", data, lo)[0]
        body = data[lo + 8 : hi]
        if zlib.crc32(body) != crc:
            continue
        yield ts, body


def _varint(b: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if i >= len(b):
            raise FormatError("truncated varint")
        c = b[i]
        i += 1
        result |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return result, i
        if shift > 63:
            raise FormatError("varint too long")


def protobuf_fields(b: bytes) -> dict[int, Any]:
    """First value of each top-level field. Strings stay bytes; fixed64 is read as a double."""
    out: dict[int, Any] = {}
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(b, i)
        elif wire == 1:
            if i + 8 > len(b):
                raise FormatError("truncated fixed64")
            (v,) = struct.unpack_from("<d", b, i)
            i += 8
        elif wire == 2:
            n, i = _varint(b, i)
            if i + n > len(b):
                raise FormatError("truncated bytes")
            v, i = b[i : i + n], i + n
        elif wire == 5:
            if i + 4 > len(b):
                raise FormatError("truncated fixed32")
            (v,) = struct.unpack_from("<f", b, i)
            i += 4
        else:
            raise FormatError(f"unsupported wire type {wire}")
        out.setdefault(field, v)
    return out


def infocus_events(data: bytes) -> Iterator[tuple[float, str, bool]]:
    """Yield (time, bundle id, starting) for each app event in one App.InFocus file."""
    for _, body in segb_records(data):
        try:
            f = protobuf_fields(body)
        except FormatError:
            continue
        bundle, t = f.get(6), f.get(4)
        if f.get(2) != TYPE_APP or not isinstance(bundle, bytes) or not isinstance(t, float):
            continue
        if not (MIN_TIME < t < MAX_TIME):  # also rejects NaN and infinities
            continue
        try:
            yield t, bundle.decode(), f.get(3) == 1
        except UnicodeDecodeError:
            continue


def device_peers(sync_db: Path) -> list[dict[str, Any]]:
    """Rows of DevicePeer as dicts: id, me, name, build, platform, last_sync (Unix time)."""
    uri = sync_db.resolve().as_uri()
    try:
        con = sqlite3.connect(f"{uri}?mode=ro", uri=True)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.OperationalError:
        con = sqlite3.connect(f"{uri}?mode=ro&immutable=1", uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(DevicePeer)")}
        if "device_identifier" not in cols:
            raise FormatError("no DevicePeer.device_identifier in sync.db")
        want = ["device_identifier", "me", "name", "model", "platform", "last_sync_date"]
        sel = ", ".join(c if c in cols else "NULL" for c in want)
        rows = con.execute(f"SELECT {sel} FROM DevicePeer").fetchall()
    finally:
        con.close()
    return [
        {
            "id": r[0],
            "me": bool(r[1]),
            "name": r[2] or None,
            "build": r[3] or None,
            "platform": r[4],
            "last_sync": r[5],
        }
        for r in rows
    ]


def usage_from_events(
    events: list[tuple[float, str, bool]], since: float, until: float
) -> tuple[dict[str, dict[str, Any]], float | None]:
    """Fold foreground events into {bundle: {launches, minutes}} for [since, until).

    A start opens a session for its bundle; the next end for that bundle closes it. A
    launch counts when the session starts in the window; minutes are clipped to it. A
    session still open at the last event has no known end and adds no minutes.
    Returns the usage and the time of the newest event seen.
    """
    out: dict[str, dict[str, Any]] = {}
    open_at: dict[str, float] = {}
    newest = None
    # Stable sort by time only: events at the same instant keep their recorded order
    # (an app's end, then the next app's start).
    for t, bundle, starting in sorted(events, key=lambda e: e[0]):
        newest = t if newest is None else max(newest, t)
        if starting:
            open_at[bundle] = t
            if since <= t < until:
                out.setdefault(bundle, {"launches": 0, "minutes": 0.0})["launches"] += 1
            continue
        s = open_at.pop(bundle, None)
        if s is None:
            continue
        a, z = max(s, since), min(t, until)
        if z > a:
            out.setdefault(bundle, {"launches": 0, "minutes": 0.0})["minutes"] += (z - a) / 60
    return out, newest
