"""Per-app usage for the connected iPhone, read from Screen Time data synced to the Mac.

Sources sit behind one small interface (``UsageSource``) and are tried in order:

1. ``BiomeSource``: App.InFocus events the phone syncs to the Mac, in
   ``~/Library/Biome/streams/restricted/App.InFocus/remote/<device id>/`` (SEGB files),
   with ``~/Library/Biome/sync/sync.db`` mapping each device id to an OS build. The
   phone is matched by its BuildVersion. Format notes are in ``biome.py``.
2. ``KnowledgeCSource``: ``~/Library/Application Support/Knowledge/knowledgeC.db``,
   stream ``/app/usage``. On older macOS, rows synced from another device carry a
   ``ZSOURCE`` whose ``ZDEVICEID`` matches a row in ``ZSYNCPEER``. On macOS 27 the store
   holds only the Mac's own usage and ``ZSYNCPEER`` has no name column.

Both stores need Full Disk Access for the process running this code. Nothing read here
is written to disk: usage lives in memory and in the JSON handed to the agent.

With ``IPHONECTL_FAKE_DEVICE`` set, the only source is ``FixtureUsageSource``, which
reads ``usage.json`` from the fixture; the Mac's own Screen Time data is never read.

Coverage: a source sets ``oldest_event`` (Mac absolute time) when it knows how far
back the phone's data goes. ``get_usage`` turns it into ``coverage_days``, so callers
can tell "not used in 30 days" from "no data before last week".
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from iphonectl import biome
from iphonectl.errors import IphoneError

KNOWLEDGE_DB = Path.home() / "Library/Application Support/Knowledge/knowledgeC.db"
BIOME_STREAMS = Path.home() / "Library/Biome/streams"
BIOME_SYNC_DB = Path.home() / "Library/Biome/sync/sync.db"

# Mac absolute time counts seconds from 2001-01-01T00:00:00Z.
MAC_EPOCH = 978307200

FDA_FIX = (
    "Grant Full Disk Access to the app that runs the CLI: System Settings > Privacy & "
    "Security > Full Disk Access, then restart that app. In the Claude desktop app the "
    "shell runs as a separate helper listed as 'claude' (lowercase): turn that entry on "
    "as well as 'Claude'. Terminal and iTerm need only their own entry. "
    "On the phone, Settings > Screen Time > Share Across Devices must be on."
)


class Unavailable(Exception):
    """A source cannot answer; the message is the reason shown to the agent."""


def _readable(path: Path) -> None:
    """Raise Unavailable with a precise reason if ``path`` cannot be read."""
    try:
        exists = path.exists()
    except PermissionError:
        exists = True
    if not exists:
        raise Unavailable(f"{path} does not exist")
    try:
        if path.is_dir():
            next(path.iterdir(), None)
        else:
            path.open("rb").close()
    except PermissionError as e:
        raise Unavailable(f"{path} exists but is not readable: Full Disk Access needed") from e


class UsageSource:
    """Common interface. ``read`` returns {bundle id: {"launches": int, "minutes": float}}."""

    name = "base"

    def __init__(self) -> None:
        # Set by read(): how rows were matched to the phone, and anything uncertain.
        self.device_filter: dict[str, Any] | None = None
        self.warnings: list[str] = []
        # Oldest event seen from the phone (Mac absolute time), when the source knows it.
        self.oldest_event: float | None = None

    def available(self) -> tuple[bool, str]:
        raise NotImplementedError

    def read(self, days: int, device_hint: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        raise NotImplementedError


# --------------------------------------------------------------------------- knowledgeC


def _norm(s: Any) -> str:
    return str(s or "").replace("’", "'").strip().casefold()


def match_peers(
    peers: list[dict[str, Any]], hint: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], str]:
    """Pick the sync peers that are the connected phone.

    Rules, first that yields a match wins:
      1. name and model both equal the phone's DeviceName and ProductType;
      2. name equals DeviceName;
      3. model equals ProductType, and exactly one peer has that model.
    With no hint every peer counts (all remote devices). Returns (peers, rule).
    """
    if not hint:
        return peers, "all-remote"
    name, model = _norm(hint.get("name")), _norm(hint.get("model"))
    both = [
        p
        for p in peers
        if name and model and _norm(p.get("name")) == name and _norm(p.get("model")) == model
    ]
    if both:
        return both, "name+model"
    by_name = [p for p in peers if name and _norm(p.get("name")) == name]
    if by_name:
        return by_name, "name"
    by_model = [p for p in peers if model and _norm(p.get("model")) == model]
    if len(by_model) == 1:
        return by_model, "model"
    return [], "none"


class KnowledgeCSource(UsageSource):
    name = "knowledgeC"

    def __init__(self, path: Path | None = None) -> None:
        super().__init__()
        self.path = path or KNOWLEDGE_DB

    def available(self) -> tuple[bool, str]:
        try:
            _readable(self.path)
        except Unavailable as e:
            return False, str(e)
        return True, ""

    def _connect(self) -> sqlite3.Connection:
        # Read-only. If the live database is locked or its WAL cannot be opened
        # read-only, fall back to immutable mode (skips the WAL: newest rows may be missing).
        uri = self.path.resolve().as_uri()
        try:
            con = sqlite3.connect(f"{uri}?mode=ro", uri=True)
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return con
        except sqlite3.OperationalError:
            con = sqlite3.connect(f"{uri}?mode=ro&immutable=1", uri=True)
            self.warnings.append("database opened immutable; the newest rows may be missing")
            return con

    def _peers(self, con: sqlite3.Connection) -> list[dict[str, Any]]:
        cols = {r[1] for r in con.execute("PRAGMA table_info(ZSYNCPEER)")}
        if "ZDEVICEID" not in cols:
            raise Unavailable("unexpected knowledgeC schema: no ZSYNCPEER.ZDEVICEID")
        wanted = [c for c in ("ZDEVICEID", "ZNAME", "ZMODEL") if c in cols]
        rows = con.execute(f"SELECT {', '.join(wanted)} FROM ZSYNCPEER").fetchall()
        keys = [c[1:].lower() for c in wanted]  # ZDEVICEID -> deviceid
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def read(self, days: int, device_hint: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        ok, reason = self.available()
        if not ok:
            raise Unavailable(reason)
        try:
            con = self._connect()
        except sqlite3.Error as e:
            raise Unavailable(f"cannot open {self.path}: {e}") from e
        try:
            return self._read(con, days, device_hint)
        except sqlite3.Error as e:
            raise Unavailable(f"unexpected knowledgeC schema: {e}") from e
        finally:
            con.close()

    def _read(self, con, days, device_hint):
        peers = self._peers(con)
        matched, rule = match_peers(peers, device_hint)
        self.device_filter = {
            "rule": rule,
            "peers_seen": len(peers),
            "matched": [{"name": p.get("name"), "model": p.get("model")} for p in matched],
            "ambiguous": len(matched) > 1,
        }
        if not matched:
            raise Unavailable(
                f"no Screen Time sync peer matches the phone ({len(peers)} peers seen)"
            )
        if len(matched) > 1:
            self.warnings.insert(0, combined_warning(len(matched), rule))
        ids = {p["deviceid"] for p in matched if p.get("deviceid")}

        since = time.time() - MAC_EPOCH - days * 86400
        rows = con.execute(
            "SELECT o.ZVALUESTRING, o.ZSTARTDATE, o.ZENDDATE, s.ZDEVICEID "
            "FROM ZOBJECT o LEFT JOIN ZSOURCE s ON o.ZSOURCE = s.Z_PK "
            "WHERE o.ZSTREAMNAME = '/app/usage' AND o.ZSTARTDATE >= ?",
            (since,),
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for bundle, start, end, device_id in rows:
            # Rows with no device id are the Mac's own usage.
            if not bundle or not device_id or device_id not in ids:
                continue
            u = out.setdefault(bundle, {"launches": 0, "minutes": 0.0})
            u["launches"] += 1
            if start is not None and end is not None and end > start:
                u["minutes"] += (end - start) / 60
        if not out:
            raise Unavailable(f"no /app/usage rows from the phone in the last {days} days")
        return out


# --------------------------------------------------------------------------- matching

_COMBINED_WHY = {
    "build": "they run the same iOS build",
    "name+model": "they have the same name and model",
    "name": "they have the same name",
    "model": "they are the same model",
    "all-remote": "no phone was connected to match against",
}


def combined_warning(n: int, rule: str) -> str:
    """The warning for usage combined from several phones. It goes first in the
    warnings: an app used only on another of them counts as used on this one."""
    why = _COMBINED_WHY.get(rule, f"rule {rule}")
    return (
        f"Usage is combined from {n} phones that cannot be told apart ({why}): an app "
        "used only on another of them counts as used here, so it is not listed as unused, "
        "and its launches add to this phone's. Tell the user this first."
    )


def warnings_with(result: dict[str, Any], *extra: str | None) -> list[str]:
    """``result``'s warnings with the caller's ``extra`` ones put before them, but
    after the combined-phones warning when there is one, so that warning stays first."""
    warnings = list(result.get("warnings") or [])
    first = 1 if (result.get("device_filter") or {}).get("ambiguous") and warnings else 0
    return warnings[:first] + [w for w in extra if w] + warnings[first:]


# --------------------------------------------------------------------------- Biome


def match_biome_peers(
    peers: list[dict[str, Any]], hint: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], str]:
    """Pick the Biome sync peers that are the connected phone.

    Only remote iOS peers count. Rules, first that yields a match wins:
      1. name equals the phone's DeviceName (Biome left names empty on macOS 27);
      2. OS build equals the phone's BuildVersion.
    A hint with neither matches nothing: another phone's usage is never guessed in.
    With no hint every remote iOS peer counts. Returns (peers, rule).
    """
    ios = [p for p in peers if not p.get("me") and p.get("platform") == biome.PLATFORM_IOS]
    if not hint:
        return ios, "all-remote"
    name, build = _norm(hint.get("name")), _norm(hint.get("build"))
    by_name = [p for p in ios if name and _norm(p.get("name")) == name]
    if by_name:
        return by_name, "name"
    by_build = [p for p in ios if build and _norm(p.get("build")) == build]
    if by_build:
        return by_build, "build"
    return [], "none"


class BiomeSource(UsageSource):
    """App.InFocus events synced from the phone into the Mac's Biome store."""

    name = "biome"

    def __init__(self, root: Path | None = None, sync_db: Path | None = None) -> None:
        super().__init__()
        self.root = root or BIOME_STREAMS
        self.sync_db = sync_db or BIOME_SYNC_DB

    @property
    def remote(self) -> Path:
        return self.root / "restricted" / "App.InFocus" / "remote"

    def available(self) -> tuple[bool, str]:
        for path in (self.remote, self.sync_db):
            try:
                _readable(path)
            except Unavailable as e:
                return False, str(e)
        return True, ""

    def read(self, days: int, device_hint: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        ok, reason = self.available()
        if not ok:
            raise Unavailable(reason)
        try:
            peers = biome.device_peers(self.sync_db)
        except (sqlite3.Error, biome.FormatError) as e:
            raise Unavailable(f"cannot read Biome device list {self.sync_db}: {e}") from e
        peers = [p for p in peers if p.get("id") and (self.remote / p["id"]).is_dir()]
        matched, rule = match_biome_peers(peers, device_hint)
        ios_seen = sum(1 for p in peers if p.get("platform") == biome.PLATFORM_IOS)
        self.device_filter = {
            "rule": rule,
            "peers_seen": ios_seen,
            "matched": [
                {"build": p.get("build"), "last_sync": p.get("last_sync")} for p in matched
            ],
            "ambiguous": len(matched) > 1,
        }
        if not matched:
            want = (device_hint or {}).get("build")
            raise Unavailable(
                f"no Biome sync peer matches the phone (build {want}; {ios_seen} iOS peers seen)"
            )
        if len(matched) > 1:
            self.warnings.insert(0, combined_warning(len(matched), rule))
        now = time.time() - MAC_EPOCH
        out: dict[str, dict[str, Any]] = {}
        skipped = 0
        for p, info in zip(matched, self.device_filter["matched"], strict=True):
            # One device at a time: sessions on two phones must not close each other.
            events: list[tuple[float, str, bool]] = []
            for f in sorted((self.remote / p["id"]).iterdir()):
                if not f.is_file():
                    continue  # e.g. the tombstone directory
                try:
                    events.extend(biome.infocus_events(f.read_bytes()))
                except (OSError, biome.FormatError):
                    skipped += 1
            if events:
                first = min(e[0] for e in events)
                self.oldest_event = (
                    first if self.oldest_event is None else min(self.oldest_event, first)
                )
            usage, newest = biome.usage_from_events(events, now - days * 86400, now)
            for bundle, u in usage.items():
                total = out.setdefault(bundle, {"launches": 0, "minutes": 0.0})
                total["launches"] += u["launches"]
                total["minutes"] += u["minutes"]
            if newest is None:
                continue
            info["newest_event"] = _iso(newest)
            lag_h = (now - newest) / 3600
            if lag_h >= 1:
                self.warnings.append(
                    f"the newest synced event from the phone (build {p.get('build')}) is "
                    f"{lag_h:.0f} h old; Screen Time sync can lag, so recent use may be missing"
                )
        if skipped:
            self.warnings.append(f"{skipped} Biome files could not be read and were skipped")
        if not out:
            raise Unavailable(f"no App.InFocus events from the phone in the last {days} days")
        return out


def _iso(mac_time: float) -> str:
    return datetime.fromtimestamp(mac_time + MAC_EPOCH, UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- facade


class FixtureUsageSource(UsageSource):
    """Usage for the fake phone: ``usage.json`` in the fixture (or a base fixture)::

        {"coverage_days": 90, "apps": {"<bundle id>": {"launches": 3, "minutes": 1.5}}}

    Without that file it is unavailable, as a real Mac with no matching phone would be.
    """

    name = "fixture"

    def __init__(self, fixture: Path) -> None:
        super().__init__()
        self.fixture = fixture

    def available(self) -> tuple[bool, str]:
        from iphonectl.device import fixture_file

        if fixture_file(self.fixture, "usage.json") is None:
            return False, "no Screen Time data on this Mac matches the phone (simulated phone)"
        return True, ""

    def read(self, days: int, device_hint: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        from iphonectl.device import fixture_file

        ok, reason = self.available()
        if not ok:
            raise Unavailable(reason)
        p = fixture_file(self.fixture, "usage.json")
        assert p is not None
        data = json.loads(p.read_text())
        self.device_filter = {
            "rule": "fixture",
            "peers_seen": 1,
            "matched": [{"build": "fixture"}],
            "ambiguous": False,
        }
        cover = float(data.get("coverage_days", days))
        self.oldest_event = time.time() - MAC_EPOCH - cover * 86400
        apps = data.get("apps", {})
        scale = min(1.0, days / cover) if cover > 0 else 1.0
        return {
            k: {"launches": round(v["launches"] * scale), "minutes": v["minutes"] * scale}
            for k, v in apps.items()
            if round(v["launches"] * scale) > 0 or v["minutes"] * scale > 0
        }


def default_sources() -> list[UsageSource]:
    fake = os.environ.get("IPHONECTL_FAKE_DEVICE")
    if fake:
        return [FixtureUsageSource(Path(fake))]
    # Biome first: on current macOS it holds the phone's usage and knowledgeC holds only
    # the Mac's own. knowledgeC remains for older macOS releases.
    return [BiomeSource(), KnowledgeCSource()]


def get_usage(
    days: int,
    device_hint: dict[str, Any] | None,
    sources: list[UsageSource] | None = None,
) -> dict[str, Any]:
    """Try each source in order. Returns a dict with ``available`` and, when true, ``usage``."""
    tried = []
    for src in sources if sources is not None else default_sources():
        try:
            usage = src.read(days, device_hint)
        except Unavailable as e:
            tried.append({"source": src.name, "reason": str(e)})
            continue
        coverage = None
        oldest = None
        if src.oldest_event is not None:
            now = time.time() - MAC_EPOCH
            coverage = round(min(days, max(0.0, (now - src.oldest_event) / 86400)), 1)
            oldest = _iso(src.oldest_event)
        return {
            "available": True,
            "source": src.name,
            "usage": usage,
            "device_filter": src.device_filter,
            "warnings": src.warnings,
            "coverage_days": coverage,
            "oldest_event": oldest,
            "tried": tried,
        }
    reason = "; ".join(f"{t['source']}: {t['reason']}" for t in tried) or "no usage sources"
    if any("Full Disk Access" in t["reason"] for t in tried):
        reason += ". " + FDA_FIX
    return {"available": False, "source": None, "reason": reason, "tried": tried}


def device_hint(ctx) -> tuple[dict[str, Any] | None, str | None]:
    """The connected phone's name, model and UDID, or (None, warning) if none is reachable."""
    try:
        values = ctx.session().lockdown_values()
    except IphoneError as e:
        return None, f"no phone reachable ({e.code}); usage is not filtered to one phone"
    return {
        "udid": values.get("UniqueDeviceID"),
        "name": values.get("DeviceName"),
        "model": values.get("ProductType"),
        "build": values.get("BuildVersion"),
    }, None


def top_usage(usage: dict[str, dict[str, Any]], n: int) -> list[dict[str, Any]]:
    rows = sorted(usage.items(), key=lambda kv: (-kv[1]["launches"], -kv[1]["minutes"], kv[0]))
    return [
        {"id": k, "launches": v["launches"], "minutes": round(v["minutes"], 1)} for k, v in rows[:n]
    ]


def cmd_summary(args, ctx) -> dict[str, Any]:
    hint, warning = device_hint(ctx)
    result = get_usage(args.days, hint)
    if not result["available"]:
        return result
    warnings = warnings_with(result, warning)
    return {
        "available": True,
        "source": result["source"],
        "days": args.days,
        "device_filter": result["device_filter"],
        "top": top_usage(result["usage"], args.top),
        "total_apps": len(result["usage"]),
        "coverage_days": result["coverage_days"],
        "warnings": warnings,
    }
