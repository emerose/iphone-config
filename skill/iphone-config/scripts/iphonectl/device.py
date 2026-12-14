"""Device access: find the phone, connect over usbmux, run the async library synchronously.

Everything that touches ``pymobiledevice3`` lives here. Other modules talk to a
``Session`` (one connected phone) obtained from a ``Backend``. Two backends exist:

* ``RealBackend`` talks to ``usbmuxd`` on the Mac.
* ``FakeBackend`` replays a fixture directory. It is selected by setting the
  environment variable ``IPHONECTL_FAKE_DEVICE`` to that directory, and is used by
  tests and skill evals. Writes go to a state file in the local store, so a later
  command (a new session) reads back what was written; ``fake_writes_log`` lists them. A fixture
  directory may hold a ``base`` file naming another fixture directory (relative path)
  to fall back on for files it lacks, and an ``overrides.json`` that renames folders
  and apps (see ``FakeSession``), so variants need not copy the large plists.

Eight ``Session`` methods change the phone, and each has exactly one caller, which
runs it only after a confirm token (``tests/test_core.py`` checks the callers):

* ``set_icon_state``: ``write.py``, after validation and a saved snapshot. It refuses a
  state that is not a non-empty list of lists, because the library sends an empty
  layout for ``None``.
* ``uninstall_app``: ``cleanup.py``. Only for ``User`` apps (App Store and similar);
  deletes the app and its data.
* ``set_device_name``, ``set_international`` and ``set_switch``: ``settings.py``.
  ``set_international`` takes only the ``Language`` and ``Locale`` keys, and
  ``set_switch`` only the switches in ``SWITCHES`` (24-hour time, AssistiveTouch).
* ``restart``: ``power.py``.
* ``install_profile`` and ``remove_profile``: ``profiles.py``. The only profile
  sent is a Wi-Fi profile the helpers build; the phone then asks the user to install it.

``make_backup`` changes nothing on the phone but its record of the last backup; it
writes a local backup on the Mac and has one caller too, ``backup.py``. The remaining
methods only read: profiles, the backup domain, crash reports, syslog, a file-sharing
app's ``/Documents`` and the media folder. Nothing deletes, renames or pushes a file on
the phone. Phone paths go through ``check_phone_path`` (no ``..``), and listings return
names exactly as the phone sent them, so callers must check them before using one as a
local path.

The operations SPEC.md lists as deliberately excluded have no method here and must
never get one.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import errno
import json
import os
import plistlib
import posixpath
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from iphonectl import errors
from iphonectl.errors import IphoneError

FAKE_ENV = "IPHONECTL_FAKE_DEVICE"

# Attributes requested from installation_proxy for the app inventory.
APP_ATTRIBUTES = [
    "CFBundleIdentifier",
    "CFBundleDisplayName",
    "CFBundleName",
    "CFBundleShortVersionString",
    "ApplicationType",
    "IsDemotedApp",
    "IsPlaceholder",
    "IsAppClip",
    "SBAppTags",
    "Path",
    "CFBundleExecutable",
    "UIFileSharingEnabled",
    "iTunesMetadata",
]

# Attributes for app sizes (bytes): the app itself and its documents and data.
SIZE_ATTRIBUTES = ["CFBundleIdentifier", "StaticDiskUsage", "DynamicDiskUsage"]

# The only lockdown keys set_international may change (domain com.apple.international).
INTERNATIONAL_DOMAIN = "com.apple.international"
INTERNATIONAL_KEYS = ("Language", "Locale")

# The only on/off settings set_switch may change: name -> (lockdown domain, key). The
# 24-hour clock is a bool in the default domain; AssistiveTouch is 0 or 1 in the
# accessibility domain, as iTunes set it.
SWITCHES: dict[str, tuple[str | None, str]] = {
    "Uses24HourClock": (None, "Uses24HourClock"),
    "AssistiveTouch": ("com.apple.Accessibility", "AssistiveTouchEnabledByiTunes"),
}

# Lockdown domain with the backup settings and dates.
BACKUP_DOMAIN = "com.apple.mobile.backup"

# Profile metadata keys kept from an installed profile (the fake phone; never a payload's
# own settings, which can hold a password).
PROFILE_META_KEYS = (
    "PayloadDisplayName",
    "PayloadOrganization",
    "PayloadDescription",
    "PayloadUUID",
    "PayloadVersion",
    "PayloadRemovalDisallowed",
)
PROFILE_ITEM_KEYS = ("PayloadType", "PayloadDisplayName", "PayloadIdentifier")

# Mac absolute time (lockdown's backup dates): seconds since this moment.
MAC_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)

ProgressFn = Callable[[float], None]

# How long a crash report listing waits for the phone's crash report mover.
CRASH_FLUSH_SECONDS = 5.0
# A syslog message starts with "Mon dd hh:mm:ss "; other lines continue the one before.
_SYSLOG_START = re.compile(r"^\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s")
# A report's header is its first line, a small JSON object. At most this many bytes are
# read for it (never the whole report: one can be tens of MB).
HEADER_READ_BYTES = 4096

# ``crash_reports(want_header=...)``: decides which listing entries need a header.
WantHeader = Callable[[dict[str, Any]], bool]

# ``syslog(seconds, on_message)``: called with each message as it arrives (one relay item;
# it can hold newlines). Returns False to end the capture now (the caller's size cap).
OnMessage = Callable[[str], bool]
# Lockdown's clock keys, read just before a capture starts so the caller can tell the
# relay's replay of earlier messages from live ones, in the phone's own clock.
CLOCK_KEYS = ("TimeIntervalSince1970", "TimeZoneOffsetFromUTC", "TimeZone")
# Fixture marker: a file holding a number N makes the fake relay drop the connection
# after N messages (0: before the first).
FAKE_SYSLOG_DROP = "SYSLOG_DROP_AFTER"
# Fixture marker: a file listing (one per line) the clock keys the fake phone gives; the
# others are left out, as an iOS version that lacks them would. Empty: none.
FAKE_CLOCK_KEYS = "CLOCK_KEYS"

# Free space the fake phone reports for the Mac (deterministic, so evals do not depend on
# the host's disk): IPHONECTL_FAKE_FREE_GB, else FreeBytes in the fixture's mac.plist,
# else this default.
FAKE_FREE_ENV = "IPHONECTL_FAKE_FREE_GB"
FAKE_FREE_DEFAULT = 500 * 10**9

# Errors from one icon request that mean every later request fails too: ``icon_png``
# raises these instead of reporting a missing icon.
ICON_FATAL = frozenset(
    {
        errors.CONNECTION_FAILED,
        errors.LOCKED,
        errors.NO_DEVICE,
        errors.USBMUXD_UNAVAILABLE,
        errors.NOT_TRUSTED,
        errors.PAIRING_PENDING,
        errors.PAIRING_DENIED,
    }
)

# iTunesMetadata keys kept; the rest (purchase info, Apple ID details) are dropped.
ITUNES_KEYS = ("genre", "genreId", "subgenres", "itemName", "artistName", "kind")


@dataclass
class DeviceRef:
    """One phone as usbmuxd lists it (deduplicated across USB and Wi-Fi)."""

    udid: str
    name: str
    product_type: str
    ios: str
    device_class: str
    connections: list[str] = field(default_factory=list)

    @property
    def usb(self) -> bool:
        return "USB" in self.connections

    def to_dict(self) -> dict[str, Any]:
        return {
            "udid": self.udid,
            "name": self.name,
            "product_type": self.product_type,
            "ios": self.ios,
            "device_class": self.device_class,
            "connections": self.connections,
        }


class Session(Protocol):
    """A connected phone. All methods are synchronous. The seven write methods (and
    ``make_backup``) are listed in the module docstring with their one caller each."""

    ref: DeviceRef
    transport: str  # "USB" or "Network" (Wi-Fi, only with --udid and --allow-wifi)

    def lockdown_values(self) -> dict[str, Any]: ...
    def disk_usage(self) -> dict[str, Any]: ...
    def battery(self) -> dict[str, Any]: ...
    def icon_state(self) -> list[Any]: ...
    def icon_metrics(self) -> dict[str, Any]: ...
    def apps(self) -> dict[str, dict[str, Any]]: ...
    def app_sizes(self) -> dict[str, dict[str, int | None]]: ...
    def international(self) -> dict[str, Any]: ...
    def switches(self) -> dict[str, bool | None]: ...
    def icon_png(self, bundle_id: str) -> bytes | None: ...
    # reads: profiles, backup domain, crash reports, syslog, files
    def profiles(self) -> dict[str, Any]: ...
    def backup_info(self) -> dict[str, Any]: ...
    def crash_reports(
        self, want_header: WantHeader | None = None, max_headers: int = 0
    ) -> list[dict[str, Any]]: ...
    def read_crash_report(self, path: str) -> bytes: ...
    def clock(self) -> dict[str, Any]: ...
    def syslog(self, seconds: float, on_message: OnMessage) -> dict[str, Any]: ...
    def documents(self, bundle_id: str, path: str = "") -> dict[str, Any]: ...
    def read_document(self, bundle_id: str, path: str) -> bytes: ...
    def media(self, path: str = "") -> dict[str, Any]: ...
    def read_media(self, path: str) -> bytes: ...
    def mac_free_bytes(self, path: Path) -> int: ...
    # writes
    def set_icon_state(self, state: list[Any]) -> None: ...
    def uninstall_app(self, bundle_id: str) -> None: ...
    def set_device_name(self, name: str) -> None: ...
    def set_international(self, key: str, value: str) -> None: ...
    def set_switch(self, name: str, on: bool) -> None: ...
    def restart(self) -> None: ...
    def install_profile(self, payload: bytes) -> None: ...
    def remove_profile(self, identifier: str) -> None: ...
    # long-running; writes only to the Mac
    def make_backup(
        self, directory: Path, full: bool, progress: ProgressFn | None = None
    ) -> Path: ...
    def close(self) -> None: ...


def check_international_key(key: str) -> None:
    if key not in INTERNATIONAL_KEYS:
        raise IphoneError(
            errors.INTERNAL,
            f"Refusing to set {key!r}: only {', '.join(INTERNATIONAL_KEYS)} may be changed.",
            "This is a bug in iphonectl; nothing was written to the phone.",
        )


def check_switch(name: str) -> None:
    if name not in SWITCHES:
        raise IphoneError(
            errors.INTERNAL,
            f"Refusing to set {name!r}: only {', '.join(SWITCHES)} may be changed.",
            "This is a bug in iphonectl; nothing was written to the phone.",
        )


def switch_value(v: Any) -> bool | None:
    """A switch as the phone reports it (a bool, or 0/1), or None if it is missing or
    of another type."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    return None


def sizes_from_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, int | None]]:
    """``{bundle id: {"app": bytes, "data": bytes}}`` from installation_proxy rows; a size
    the phone did not report is None. Offloaded apps are included (small ``app``, their
    kept data in ``data``)."""
    out = {}
    for r in rows:
        app_id = r.get("CFBundleIdentifier")
        if not app_id:
            continue
        static, dynamic = r.get("StaticDiskUsage"), r.get("DynamicDiskUsage")
        out[app_id] = {
            "app": static if isinstance(static, int) else None,
            "data": dynamic if isinstance(dynamic, int) else None,
        }
    return out


def international_from_values(v: dict[str, Any]) -> dict[str, Any]:
    def strs(x: Any) -> list[str]:
        return sorted(s for s in x if isinstance(s, str)) if isinstance(x, list) else []

    return {
        "language": v.get("Language") if isinstance(v.get("Language"), str) else None,
        "locale": v.get("Locale") if isinstance(v.get("Locale"), str) else None,
        "supported_languages": strs(v.get("SupportedLanguages")),
        "supported_locales": strs(v.get("SupportedLocales")),
    }


def check_writable_state(state: Any) -> None:
    """Refuse anything that is not a plausible formatVersion 2 icon state.

    ``SpringBoardServicesService.set_icon_state(None)`` sends an empty layout, and a
    malformed state could scatter the Home Screen, so this guard runs before every write.
    """
    ok = (
        isinstance(state, list)
        and len(state) >= 1
        and all(isinstance(p, list) for p in state)
        and all(isinstance(x, dict) for p in state for x in p)
        and sum(len(p) for p in state) > 0
    )
    if not ok:
        raise IphoneError(
            errors.INTERNAL,
            "Refusing to write: the new Home Screen state is empty or malformed.",
            "This is a bug in iphonectl; nothing was written to the phone.",
        )


# --------------------------------------------------------------------------- phone paths


def check_phone_path(path: str | None) -> str:
    """A phone path, relative to a service's root (``/Documents``, the media folder or
    the crash reports folder), normalised to ``a/b/c`` with no leading slash; ``""`` is
    the root. A leading slash is taken as the root. ``..`` anywhere, NUL bytes and
    non-strings are refused with BAD_INPUT."""
    if path is None:
        return ""
    if not isinstance(path, str) or "\0" in path:
        raise IphoneError(
            errors.BAD_INPUT, f"Invalid phone path {path!r}.", "Pass a path from a listing."
        )
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise IphoneError(
            errors.BAD_INPUT,
            f"Refusing the phone path {path!r}: it contains '..'.",
            "Use a path inside the folder, as a listing shows it.",
        )
    return "/".join(parts)


def check_syslog_limits(seconds: float, max_bytes: int | None = None) -> None:
    if not (isinstance(seconds, int | float) and 0 < seconds <= 3600):
        raise IphoneError(
            errors.BAD_INPUT, f"Invalid capture length {seconds!r}.", "Use 1 to 3600 seconds."
        )
    if max_bytes is not None and not (isinstance(max_bytes, int) and max_bytes > 0):
        raise IphoneError(
            errors.BAD_INPUT, f"Invalid size limit {max_bytes!r}.", "Use a positive number."
        )


def clock_values(values: dict[str, Any]) -> dict[str, Any]:
    """The lockdown clock keys that are present, from a full or partial value dict."""
    return {k: values[k] for k in CLOCK_KEYS if values.get(k) is not None}


def syslog_result(ended: str, delivered: int, error: str | None = None) -> dict[str, Any]:
    """What ``Session.syslog`` returns: why it ended ("time", "stopped" by the caller,
    or "disconnected" mid-capture), how many messages it delivered, and the error text
    for a disconnect."""
    return {"ended": ended, "messages": delivered, "error": error}


def check_profile_payload(payload: Any) -> dict[str, Any]:
    """The payload must be a plist dict of type Configuration with an identifier. Returns
    it parsed. Raises INTERNAL (a bug: the helpers build the only profile they send)."""
    try:
        data = plistlib.loads(payload) if isinstance(payload, bytes | bytearray) else None
    except Exception:
        data = None
    if (
        not isinstance(data, dict)
        or data.get("PayloadType") != "Configuration"
        or not isinstance(data.get("PayloadIdentifier"), str)
    ):
        raise IphoneError(
            errors.INTERNAL,
            "Refusing to send: the profile is not a configuration profile plist.",
            "This is a bug in iphonectl; nothing was sent to the phone.",
        )
    return data


def _not_a_file(path: Any) -> IphoneError:
    return IphoneError(
        errors.BAD_INPUT,
        f"Not a regular file on the phone: {path!r}",
        "Pass a file, or list the folder to see what it holds.",
    )


def mac_time_to_datetime(value: Any) -> datetime | None:
    """A lockdown backup date (seconds since 2001-01-01 UTC, or a datetime) as an aware
    datetime; None if it is missing or not a date."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return datetime.fromtimestamp(MAC_EPOCH.timestamp() + float(value), UTC)
    return None


def _kind(ifmt: Any) -> str:
    return {"S_IFDIR": "dir", "S_IFREG": "file", "S_IFLNK": "link"}.get(ifmt, "other")


def _entry(rel: str, kind: str, size: Any, mtime: Any, name: str | None = None) -> dict[str, Any]:
    """One listing row. ``path`` is relative to the service root and ``name`` is exactly
    what the phone sent, so it can hold ``..`` or a slash-free oddity: check it."""
    if isinstance(mtime, datetime):
        mtime = mtime.timestamp()
    return {
        "name": name if name is not None else (rel.rsplit("/", 1)[-1] if rel else ""),
        "path": rel,
        "type": kind,
        "size": int(size) if isinstance(size, int | float) and kind == "file" else 0,
        "mtime": float(mtime) if isinstance(mtime, int | float) else None,
    }


def header_line(data: bytes) -> str | None:
    """A crash report's header: its first line, from the first ``HEADER_READ_BYTES`` of
    the file. None when that span holds no complete line (a header longer than that is
    not read whole, so it is not a header the helpers parse)."""
    head = data[:HEADER_READ_BYTES]
    nl = head.find(b"\n")
    if nl < 0:
        if len(data) > HEADER_READ_BYTES or len(head) == HEADER_READ_BYTES:
            return None
        nl = len(head)
    return head[:nl].decode("utf-8", "replace")


def _header_targets(
    entries: list[dict[str, Any]], want: WantHeader | None, max_headers: int
) -> list[dict[str, Any]]:
    """The entries whose header is read, newest first, at most ``max_headers``. Wanted
    entries past the bound get ``header_skipped: True`` and no read."""
    if want is None:
        return []
    wanted = [e for e in entries if e["type"] == "file" and want(e)]
    wanted.sort(key=lambda e: (-(e["mtime"] or 0), e["path"]))
    for e in wanted[max(max_headers, 0) :]:
        e["header_skipped"] = True
    return wanted[: max(max_headers, 0)]


async def _read_head(afc, full: str, size: Any) -> bytes:
    """At most ``HEADER_READ_BYTES`` from the start of a file, through a read-only
    handle (mode ``"r"``, AFC's O_RDONLY): never the whole file, never a write mode."""
    n = HEADER_READ_BYTES if not isinstance(size, int) else min(size, HEADER_READ_BYTES)
    if n <= 0:
        return b""
    h = await afc.fopen(full, "r")
    if not h:
        return b""
    try:
        return await afc.fread(h, n)
    finally:
        await afc.fclose(h)


def _listing(rel: str, kind: str, size: Any, mtime: Any, entries: list[dict[str, Any]]):
    """``{"path", "name", "type", "size", "mtime", "entries"}``; ``entries`` (sorted by
    name) only for a folder, empty for a file."""
    out = _entry(rel, kind, size, mtime)
    out["entries"] = sorted(entries, key=lambda e: e["name"]) if kind == "dir" else []
    return out


def _join(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name


def _reply_value_re(key: str) -> re.Pattern[str]:
    """A string value for ``key`` in the repr of the phone's reply dict: a Python string
    literal in single or double quotes (repr picks double quotes when the text holds an
    apostrophe), with backslash escapes."""
    k = re.escape(key)
    return re.compile(
        rf"""['"]{k}['"]:\s*(?P<lit>'(?:[^'\\\n]|\\.){{0,600}}'|"(?:[^"\\\n]|\\.){{0,600}}")"""
    )


_LOCALIZED_DESCRIPTION = _reply_value_re("LocalizedDescription")
_MB_DESCRIPTION = _reply_value_re("ErrorDescription")


def _reply_strings(pattern: re.Pattern[str], text: str, limit: int = 300) -> list[str]:
    """Every non-empty string value ``pattern`` finds in ``text``, decoded, each cut to
    ``limit`` characters, without repeats."""
    out: list[str] = []
    for m in pattern.finditer(text):
        try:
            value = ast.literal_eval(m.group("lit"))
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, str) and value.strip():
            out.append(value.strip()[:limit])
    return list(dict.fromkeys(out))


def _refusal_reasons(text: str) -> list[str]:
    return _reply_strings(_LOCALIZED_DESCRIPTION, text)


def _profile_refused(e: BaseException) -> IphoneError:
    # Only the phone's own error descriptions: never the request (a profile can hold a
    # password).
    detail = "; ".join(_refusal_reasons(str(e))) or "no reason given"
    return IphoneError(
        errors.PHONE_REFUSED,
        f"The phone refused the profile request: {detail}",
        "Tell the user what the phone said; do not retry without their go-ahead.",
    )


def mac_free_bytes(path: Path) -> int:
    """Free bytes on this Mac's volume holding ``path``, which need not exist yet: the
    nearest existing parent is measured."""
    p = Path(path).expanduser().absolute()
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


class Backend(Protocol):
    def list_devices(self) -> list[DeviceRef]: ...
    def connect(self, ref: DeviceRef, transport: str = "USB") -> Session: ...


def slim_itunes_metadata(raw: Any) -> dict[str, Any] | None:
    """Decode an ``iTunesMetadata`` blob and keep only non-personal catalogue keys."""
    if raw is None:
        return None
    if isinstance(raw, bytes | bytearray):
        try:
            raw = plistlib.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict):
        return None
    return {k: raw[k] for k in ITUNES_KEYS if k in raw}


def slim_app(info: dict[str, Any]) -> dict[str, Any]:
    out = {k: info[k] for k in APP_ATTRIBUTES if k in info and k != "iTunesMetadata"}
    meta = slim_itunes_metadata(info.get("iTunesMetadata"))
    if meta:
        out["iTunesMetadata"] = meta
    return out


# --------------------------------------------------------------------------- real


def _library():
    try:
        import pymobiledevice3  # noqa: F401
    except ImportError as e:  # pragma: no cover - environment problem
        raise IphoneError(
            errors.LIBRARY_MISSING,
            f"pymobiledevice3 is not importable: {e}",
            "Run the skill through scripts/iphone, which sets up the pinned environment.",
        ) from e


def _mac_file_error(e: BaseException) -> IphoneError | None:
    """A Mac file-system failure (a backup or copy writing to this Mac), or None. These
    are OSErrors too, so they must be told apart from a dropped connection."""
    if not isinstance(e, OSError) or isinstance(e, ConnectionError | TimeoutError):
        return None
    where = f" ({e.filename})" if e.filename else ""
    reason = e.strerror or errno.errorcode.get(e.errno or 0, "error")
    if e.errno in (errno.ENOSPC, errno.EDQUOT):
        return IphoneError(
            errors.NO_SPACE,
            f"This Mac ran out of disk space while writing{where}: {reason}.",
            "Free space on the Mac, then ask the user before starting again.",
        )
    # EACCES and EPERM also come from sockets, so only with a file name; EROFS is always
    # a file system.
    if e.errno == errno.EROFS or (e.errno in (errno.EACCES, errno.EPERM) and e.filename):
        return IphoneError(
            errors.STORE_UNWRITABLE,
            f"Cannot write on this Mac{where}: {reason}.",
            "Check permissions on the destination folder, pass a writable --to folder, or "
            "set IPHONECTL_HOME to a writable place.",
        )
    return None


# Errors mobilebackup2 reports in its reply ({'ErrorCode': N, 'ErrorDescription': ...});
# the library raises them as a plain PyMobileDevice3Exception with that dict in the text.
_MB_ERROR_RE = re.compile(r"'ErrorCode':\s*(\d+)")
MB_DEVICE_LOCKED = 208  # 'Device locked (MBErrorDomain/208)', seen on iOS 27


def _backup_device_error(e: BaseException) -> IphoneError | None:
    """A refusal the phone sent during a backup, or None if ``e`` is not one."""
    text = str(e)
    if "MBErrorDomain" not in text:
        return None
    m = _MB_ERROR_RE.search(text)
    code = int(m.group(1)) if m else None
    if code == MB_DEVICE_LOCKED:
        return IphoneError(
            errors.LOCKED,
            "The phone locked during the backup and stopped it.",
            "Unlock the iPhone and keep it unlocked until `backup status` shows progress "
            "(a full backup can spend several minutes preparing; setting Auto-Lock to Never "
            "for the run helps), then start again with a new preview and yes.",
        )
    found = _reply_strings(_MB_DESCRIPTION, text, limit=200)
    desc = found[0] if found else "no description"
    return IphoneError(
        errors.PHONE_REFUSED,
        f"The phone stopped the backup: {desc} (code {code}).",
        "Tell the user what the phone said; do not retry without their yes.",
    )


# Seconds to wait for a Wi-Fi lockdown connection to open. Only opening has a deadline:
# a write cancelled halfway would leave the phone's state unknown.
WIFI_CONNECT_TIMEOUT = 15.0


def link_error(kind: str, transport: str = "USB", detail: str = "") -> IphoneError:
    """The wording for a lost or missing link, by transport. ``kind``: "gone" (the phone
    is no longer listed) or "dropped" (the connection broke). Shared by the real and the
    fake phone so their wording cannot drift."""
    if transport == "Network":
        if kind == "gone":
            return IphoneError(
                errors.NO_DEVICE,
                "The iPhone is no longer visible over Wi-Fi.",
                "Ask the user to wake and unlock it and check it is on the same network as "
                "this Mac, then run `doctor` with the same --udid --allow-wifi; or connect "
                "the cable.",
            )
        return IphoneError(
            errors.CONNECTION_FAILED,
            f"The Wi-Fi link to the iPhone dropped{detail}.",
            "Ask the user to wake and unlock the phone and keep it near the Mac, or connect "
            "the cable. If a change was being written, read the phone back before anything "
            "else.",
        )
    if kind == "gone":
        return IphoneError(
            errors.NO_DEVICE,
            "No iPhone is connected over USB.",
            "Connect the iPhone with a USB data cable and unlock it.",
        )
    return IphoneError(
        errors.CONNECTION_FAILED,
        f"Lost the connection to the phone{detail}.",
        "Check the cable, unlock the phone, and try again.",
    )


def _map_exception(e: BaseException, show_text: bool = True, transport: str = "USB") -> IphoneError:
    """Translate library exceptions into contract errors. Anything unmapped is INTERNAL
    (``errors.internal``); ``show_text=False`` keeps its text out, for a call that
    carries a secret (the Wi-Fi profile)."""
    from pymobiledevice3 import exceptions as x

    name = type(e).__name__
    if isinstance(e, IphoneError):
        return e
    if isinstance(e, x.ConnectionFailedToUsbmuxdError):
        return IphoneError(
            errors.USBMUXD_UNAVAILABLE,
            "Cannot reach usbmuxd on this Mac.",
            "Run on the Mac the phone is plugged into, not in a VM or cloud sandbox.",
        )
    if isinstance(e, x.PasswordRequiredError):
        return IphoneError(
            errors.LOCKED,
            "The phone is locked.",
            "Unlock the iPhone with its passcode and keep it unlocked, then try again.",
        )
    if isinstance(e, x.PasscodeRequiredError):
        return IphoneError(
            errors.LOCKED,
            "The phone must be unlocked for this.",
            "Unlock the iPhone with its passcode and keep it unlocked, then try again.",
        )
    if isinstance(e, x.SetProhibitedError | x.GetProhibitedError | x.MCProtectedError):
        return IphoneError(
            errors.PHONE_REFUSED,
            f"The phone refused the request ({name}): a profile or restriction may block this.",
            "Tell the user; a configuration profile (Settings > General > VPN & Device "
            "Management) or a Screen Time restriction may block it. Do not retry without "
            "their go-ahead.",
        )
    if isinstance(e, x.IncorrectModeError):
        return IphoneError(
            errors.CONNECTION_FAILED,
            "The phone is not in normal mode (it may be in recovery or DFU mode).",
            "Ask the user to restart the iPhone normally and unlock it, then try again. The "
            "helpers do not handle recovery mode.",
        )
    if isinstance(e, x.PairingDialogResponsePendingError):
        return IphoneError(
            errors.PAIRING_PENDING,
            "The phone is showing a 'Trust This Computer?' prompt.",
            "Unlock the iPhone, tap Trust and enter the passcode, then try again.",
        )
    if isinstance(e, x.UserDeniedPairingError):
        return IphoneError(
            errors.PAIRING_DENIED,
            "Trust was declined on the phone.",
            "Unplug and replug the cable, then tap Trust on the phone.",
        )
    if isinstance(e, x.NotPairedError | x.NotTrustedError | x.PairingError | x.FatalPairingError):
        return IphoneError(
            errors.NOT_TRUSTED,
            "This Mac is not trusted by the phone.",
            ("Trust can only be set up over the cable: " if transport == "Network" else "")
            + "Unlock the iPhone, open Finder with the phone connected so the 'Trust This "
            "Computer?' prompt appears, tap Trust, then try again.",
        )
    # BadDevError: usbmuxd still lists the phone but refuses to connect to it. Seen on
    # the spare with its Wi-Fi turned off (after about 12 s).
    if isinstance(e, x.NoDeviceConnectedError | x.DeviceNotFoundError | x.BadDevError):
        return link_error("gone", transport)
    if isinstance(e, x.AfcFileNotFoundError):
        return IphoneError(
            errors.NOT_FOUND,
            f"No such file or folder on the phone: {e.filename or e}",
            "List the folder first and use a path exactly as the listing shows it.",
        )
    if isinstance(e, x.AfcException):
        if getattr(e, "status", None) == 7:  # AfcError.INVALID_ARG: e.g. reading a folder
            return IphoneError(
                errors.BAD_INPUT,
                f"Not a regular file on the phone: {e.filename or e}",
                "Pass a file, or list the folder to see what it holds.",
            )
        return IphoneError(
            errors.SERVICE_UNAVAILABLE,
            f"The phone refused file access: {e}",
            "The phone does not allow this path over this connection; try another path.",
        )
    if isinstance(e, x.AppNotInstalledError):
        return IphoneError(
            errors.NOT_FOUND,
            f"The app is not installed: {e}",
            "Run `files apps` or `apps list` for installed apps.",
        )
    if isinstance(e, x.NotEnoughDiskSpaceError):
        return IphoneError(
            errors.NO_SPACE,
            f"This Mac ran out of disk space: {e}",
            "Free space on the Mac, then ask the user before starting again.",
        )
    if isinstance(e, x.ProfileError):
        return _profile_refused(e)
    if isinstance(e, x.InvalidServiceError | x.StartServiceError):
        return IphoneError(
            errors.SERVICE_UNAVAILABLE,
            f"The phone does not offer the requested service: {e}",
            "This capability is not available over this connection on this iOS version.",
        )
    mac = _mac_file_error(e)
    if mac is not None:
        return mac
    backup = _backup_device_error(e)
    if backup is not None:
        return backup
    if isinstance(e, x.ConnectionFailedError | x.ConnectionTerminatedError | OSError):
        return link_error("dropped", transport, f" ({name})")
    return errors.internal(e, show_text=show_text)


async def _with_deadline(coro, seconds: float):
    """Await ``coro``, but give up after ``seconds`` with the Wi-Fi wording."""
    try:
        return await asyncio.wait_for(coro, seconds)
    except TimeoutError:
        raise IphoneError(
            errors.CONNECTION_FAILED,
            f"The iPhone did not answer over Wi-Fi within {seconds:g} s.",
            "Ask the user to wake and unlock the phone and keep it on the same network as "
            "this Mac, or to connect the cable (then run without --allow-wifi).",
        ) from None


class RealSession:
    def __init__(self, ref: DeviceRef, transport: str = "USB") -> None:
        self.ref = ref
        self.transport = transport
        self._loop = asyncio.new_event_loop()
        self._lockdown = None
        self._sb = None  # one SpringBoard service for the session, closed in close()

    # -- plumbing
    def _run(self, coro, secret: bool = False):
        """Run ``coro`` to completion; library errors become contract errors. ``secret``:
        the call carries a secret, so an unmapped error's text is not shown."""
        try:
            return self._loop.run_until_complete(coro)
        except Exception as e:
            raise _map_exception(e, show_text=not secret, transport=self.transport) from e

    def _ld(self):
        if self._lockdown is None:
            from pymobiledevice3.lockdown import create_using_usbmux

            # Always name the link: with None, usbmux falls back to Wi-Fi on its own.
            coro = create_using_usbmux(
                serial=self.ref.udid, connection_type=self.transport, autopair=False
            )
            if self.transport == "Network":
                coro = _with_deadline(coro, WIFI_CONNECT_TIMEOUT)
            self._lockdown = self._run(coro)
        return self._lockdown

    # -- reads
    def lockdown_values(self) -> dict[str, Any]:
        return self._run(self._ld().get_value())

    def disk_usage(self) -> dict[str, Any]:
        v = self._run(self._ld().get_value(domain="com.apple.disk_usage"))
        return {k: v[k] for k in v if isinstance(v[k], int | float | str | bool)}

    def battery(self) -> dict[str, Any]:
        from pymobiledevice3.services.diagnostics import DiagnosticsService

        ld = self._ld()

        async def go():
            async with DiagnosticsService(ld) as d:
                return await d.get_battery()

        b = self._run(go())
        if not b:
            raise IphoneError(
                errors.SERVICE_UNAVAILABLE,
                "The phone reported no battery information.",
                "Check Settings > Battery on the phone instead.",
            )
        return b

    def _springboard(self):
        """The session's one SpringBoard service, opened on first use (a preview asks it
        for many icons) and closed in ``close()``."""
        if self._sb is None:
            from pymobiledevice3.services.springboard import SpringBoardServicesService

            self._sb = SpringBoardServicesService(self._ld())
        return self._sb

    def _close_springboard(self) -> None:
        sb, self._sb = self._sb, None
        if sb is not None:
            with contextlib.suppress(Exception):
                self._run(sb.close())

    def icon_state(self) -> list[Any]:
        # formatVersion "2" gives flat page lists with widgets inline.
        # "1" gives row grids padded with False; not used.
        return self._run(self._springboard().get_icon_state(format_version="2"))

    def icon_metrics(self) -> dict[str, Any]:
        return self._run(self._springboard().get_homescreen_icon_metrics())

    def icon_png(self, bundle_id: str) -> bytes | None:
        """The app's icon, or None when the phone has none for it. A lost connection or a
        locked phone raises (``ICON_FATAL``), so one clear error replaces a page of
        missing icons; any other refusal for one app counts as a missing icon."""
        try:
            data = self._run(self._springboard().get_icon_pngdata(bundle_id))
        except IphoneError as e:
            if e.code in ICON_FATAL:
                raise
            return None
        return data if isinstance(data, bytes | bytearray) and data else None

    # -- the Home Screen write
    def set_icon_state(self, state: list[Any]) -> None:
        """The write gets a connection of its own, closed when it is done; the read-back
        that follows opens a fresh one."""
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        check_writable_state(state)
        self._close_springboard()
        ld = self._ld()

        async def go():
            async with SpringBoardServicesService(ld) as sb:
                await sb.set_icon_state(state)

        self._run(go())

    def apps(self) -> dict[str, dict[str, Any]]:
        from pymobiledevice3.services.installation_proxy import InstallationProxyService

        ld = self._ld()

        async def go():
            async with InstallationProxyService(ld) as ip:
                return await ip.browse(
                    {"ApplicationType": "Any", "ShowPlaceholders": True}, APP_ATTRIBUTES
                )

        rows = self._run(go())
        return {r["CFBundleIdentifier"]: slim_app(r) for r in rows if "CFBundleIdentifier" in r}

    def app_sizes(self) -> dict[str, dict[str, int | None]]:
        from pymobiledevice3.services.installation_proxy import InstallationProxyService

        ld = self._ld()

        async def go():
            async with InstallationProxyService(ld) as ip:
                return await ip.browse(
                    {"ApplicationType": "User", "ShowPlaceholders": True}, SIZE_ATTRIBUTES
                )

        return sizes_from_rows(self._run(go()))

    def international(self) -> dict[str, Any]:
        v = self._run(self._ld().get_value(domain=INTERNATIONAL_DOMAIN))
        return international_from_values(v if isinstance(v, dict) else {})

    def switches(self) -> dict[str, bool | None]:
        from pymobiledevice3.exceptions import GetProhibitedError, MissingValueError

        ld = self._ld()

        async def one(domain: str | None, key: str) -> Any:
            # A key the phone does not hold, or one a profile hides, is unreported (None),
            # so it never breaks `device settings` or the other settings commands.
            try:
                return await ld.get_value(domain=domain, key=key)
            except (MissingValueError, GetProhibitedError):
                return None

        return {
            name: switch_value(self._run(one(domain, key)))
            for name, (domain, key) in SWITCHES.items()
        }

    # -- the other writes (one caller each; see the module docstring)
    def uninstall_app(self, bundle_id: str) -> None:
        from pymobiledevice3.services.installation_proxy import InstallationProxyService

        ld = self._ld()

        async def go():
            async with InstallationProxyService(ld) as ip:
                await ip.uninstall(bundle_id)

        self._run(go())

    def set_device_name(self, name: str) -> None:
        self._run(self._ld().set_value(name, key="DeviceName"))

    def set_international(self, key: str, value: str) -> None:
        check_international_key(key)
        self._run(self._ld().set_value(value, domain=INTERNATIONAL_DOMAIN, key=key))

    def set_switch(self, name: str, on: bool) -> None:
        check_switch(name)
        domain, key = SWITCHES[name]
        # The clock is stored as a bool, AssistiveTouch as 0 or 1.
        value: Any = on if domain is None else int(on)
        self._run(self._ld().set_value(value, domain=domain, key=key))

    def restart(self) -> None:
        from pymobiledevice3.services.diagnostics import DiagnosticsService

        ld = self._ld()

        async def go():
            # The phone goes down when this service's connection closes.
            async with DiagnosticsService(ld) as d:
                await d.restart()

        self._run(go())

    # -- reads: profiles, backup domain, crash reports, syslog, files
    def profiles(self) -> dict[str, Any]:
        from pymobiledevice3.services.mobile_config import MobileConfigService

        ld = self._ld()

        async def go():
            async with MobileConfigService(ld) as mc:
                return await mc.get_profile_list()

        reply = self._run(go())
        return reply if isinstance(reply, dict) else {}

    def backup_info(self) -> dict[str, Any]:
        v = self._run(self._ld().get_value(domain=BACKUP_DOMAIN))
        return v if isinstance(v, dict) else {}

    def crash_reports(
        self, want_header: WantHeader | None = None, max_headers: int = 0
    ) -> list[dict[str, Any]]:
        """The reports folder, recursively. Entries ``want_header`` picks get ``header``
        (``header_line`` of a bounded read-only partial read, or None when unreadable),
        newest first and at most ``max_headers``, in the same session as the listing."""
        from pymobiledevice3.exceptions import AfcException
        from pymobiledevice3.services.crash_reports import CrashReportsManager

        ld = self._ld()

        async def go():
            out: list[dict[str, Any]] = []
            async with CrashReportsManager(ld) as cm:
                # Have the phone's crash report mover file pending reports first, as a
                # Finder or Xcode sync does. Best effort: the listing never fails for it.
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(CRASH_FLUSH_SECONDS):
                        await cm.flush()
                async for folder, _dirs, files in cm.afc.walk("/"):
                    for name in files:
                        full = posixpath.join(folder, name)
                        try:
                            st = await cm.afc.stat(full)
                        except AfcException:
                            continue
                        if _kind(st.get("st_ifmt")) != "file":
                            continue
                        out.append(
                            _entry(full.lstrip("/"), "file", st.get("st_size"), st.get("st_mtime"))
                        )
                for e in _header_targets(out, want_header, max_headers):
                    try:
                        head = await _read_head(cm.afc, "/" + e["path"], e["size"])
                    except AfcException:
                        e["header"] = None  # gone or unreadable: the name decides
                        continue
                    e["header"] = header_line(head)
            return out

        return sorted(self._run(go()), key=lambda e: e["path"])

    def read_crash_report(self, path: str) -> bytes:
        from pymobiledevice3.services.crash_reports import CrashReportsManager

        rel = check_phone_path(path)
        ld = self._ld()

        async def go():
            async with CrashReportsManager(ld) as cm:
                return await cm.afc.get_file_contents("/" + rel)

        return self._run(go())

    def clock(self) -> dict[str, Any]:
        """The phone's clock now (lockdown values; a read). Keys missing on this iOS
        version are left out; the caller falls back to the Mac's clock."""
        ld = self._ld()

        async def go():
            out: dict[str, Any] = {}
            for key in CLOCK_KEYS:
                with contextlib.suppress(Exception):
                    out[key] = await ld.get_value(key=key)
            return clock_values(out)

        return self._run(go())

    def syslog(self, seconds: float, on_message: OnMessage) -> dict[str, Any]:
        """Stream the relay for ``seconds``, handing each message to ``on_message`` as
        it arrives; nothing is kept here, so memory does not grow with the capture. A
        connection lost after the first message ends the capture ("disconnected") and
        keeps what was delivered; lost before it, it is an error."""
        from pymobiledevice3.services.syslog import SyslogService

        check_syslog_limits(seconds)
        ld = self._ld()

        async def go():
            n = 0
            async with SyslogService(ld) as service:
                try:
                    async with asyncio.timeout(seconds):
                        async for line in service.watch():
                            if isinstance(line, bytes):
                                line = line.decode("utf-8", "replace")
                            n += 1
                            if not on_message(line):
                                return syslog_result("stopped", n)
                except TimeoutError:
                    return syslog_result("time", n)
                except Exception as e:
                    if n == 0:
                        raise
                    return syslog_result(
                        "disconnected", n, _map_exception(e, transport=self.transport).message
                    )
            return syslog_result("disconnected", n, "The relay closed the stream.")

        return self._run(go())

    async def _afc_listing(self, afc, root: str, rel: str) -> dict[str, Any]:
        from pymobiledevice3.exceptions import AfcException

        full = posixpath.join(root, rel) if rel else root
        st = await afc.stat(full)
        kind = _kind(st.get("st_ifmt"))
        entries = []
        if kind == "dir":
            for name in await afc.listdir(full):
                if name in ("", ".", ".."):
                    continue
                try:
                    cst = await afc.stat(posixpath.join(full, name))
                except AfcException:
                    cst = {}
                entries.append(
                    _entry(
                        _join(rel, name),
                        _kind(cst.get("st_ifmt")),
                        cst.get("st_size"),
                        cst.get("st_mtime"),
                        name,
                    )
                )
        return _listing(rel, kind, st.get("st_size"), st.get("st_mtime"), entries)

    def _with_documents(self, bundle_id: str, fn):
        """Run ``fn(afc)`` on an app's vended ``/Documents`` (VendDocuments; VendContainer
        is refused on iOS 27)."""
        from pymobiledevice3.exceptions import AppNotInstalledError, PyMobileDevice3Exception
        from pymobiledevice3.services.house_arrest import HouseArrestService

        ld = self._ld()

        async def go():
            try:
                ha = await HouseArrestService.create(ld, bundle_id, documents_only=True)
            except AppNotInstalledError as e:
                raise IphoneError(
                    errors.NOT_FOUND,
                    f"No app {bundle_id} is installed.",
                    "Run `files apps` for the apps that share files.",
                ) from e
            except PyMobileDevice3Exception as e:
                if type(e) is not PyMobileDevice3Exception:
                    raise
                raise IphoneError(
                    errors.SERVICE_UNAVAILABLE,
                    f"The phone would not open the Documents folder of {bundle_id}.",
                    "Only apps listed by `files apps` share files over USB.",
                ) from e
            async with ha:
                return await fn(ha)

        return self._run(go())

    def documents(self, bundle_id: str, path: str = "") -> dict[str, Any]:
        from pymobiledevice3.services.house_arrest import DOCUMENTS_ROOT

        rel = check_phone_path(path)
        return self._with_documents(
            bundle_id, lambda afc: self._afc_listing(afc, DOCUMENTS_ROOT, rel)
        )

    def read_document(self, bundle_id: str, path: str) -> bytes:
        from pymobiledevice3.services.house_arrest import DOCUMENTS_ROOT

        rel = check_phone_path(path)
        if not rel:
            raise _not_a_file(path)
        return self._with_documents(
            bundle_id, lambda afc: afc.get_file_contents(posixpath.join(DOCUMENTS_ROOT, rel))
        )

    def media(self, path: str = "") -> dict[str, Any]:
        from pymobiledevice3.services.afc import AfcService

        rel = check_phone_path(path)
        ld = self._ld()

        async def go():
            async with AfcService(ld) as afc:
                return await self._afc_listing(afc, "/", rel)

        return self._run(go())

    def read_media(self, path: str) -> bytes:
        from pymobiledevice3.services.afc import AfcService

        rel = check_phone_path(path)
        if not rel:
            raise _not_a_file(path)
        ld = self._ld()

        async def go():
            async with AfcService(ld) as afc:
                return await afc.get_file_contents("/" + rel)

        return self._run(go())

    def mac_free_bytes(self, path: Path) -> int:
        return mac_free_bytes(path)

    # -- profile and backup writes (one caller each; see the module docstring)
    def install_profile(self, payload: bytes) -> None:
        """Send a profile; the phone shows "Profile Downloaded" and the user installs it
        in Settings. Never the silent variant."""
        from pymobiledevice3.services.mobile_config import MobileConfigService

        check_profile_payload(payload)
        ld = self._ld()

        async def go():
            async with MobileConfigService(ld) as mc:
                await mc.install_profile(payload)

        self._run(go(), secret=True)

    def remove_profile(self, identifier: str) -> None:
        from pymobiledevice3.services.mobile_config import MobileConfigService

        ld = self._ld()

        async def go():
            async with MobileConfigService(ld) as mc:
                await mc.remove_profile(identifier)

        self._run(go())

    def make_backup(self, directory: Path, full: bool, progress: ProgressFn | None = None) -> Path:
        """Back the phone up into ``directory/<udid>/`` (created). ``progress`` gets the
        percentage; its own errors are ignored so they cannot stop a backup."""
        from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

        directory = Path(directory)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise _map_exception(e) from e
        ld = self._ld()

        def report(value: Any) -> None:
            if progress is None:
                return
            with contextlib.suppress(Exception):
                progress(float(value))

        async def go():
            async with Mobilebackup2Service(ld) as mb:
                await mb.backup(full=full, backup_directory=directory, progress_callback=report)

        self._run(go())
        return directory / self.ref.udid

    def close(self) -> None:
        self._close_springboard()
        if self._lockdown is not None:
            with contextlib.suppress(Exception):
                self._run(self._lockdown.close())
            self._lockdown = None
        self._loop.close()


class RealBackend:
    def list_devices(self) -> list[DeviceRef]:
        _library()
        if sys.platform != "darwin":
            raise not_macos_error()
        from pymobiledevice3 import usbmux

        loop = asyncio.new_event_loop()
        try:
            muxed = loop.run_until_complete(usbmux.list_devices())
            refs: dict[str, DeviceRef] = {}
            for d in muxed:
                udid = d.serial
                if udid not in refs:
                    refs[udid] = DeviceRef(udid, "", "", "", "", [])
                conn = "USB" if d.is_usb else "Network"
                if conn not in refs[udid].connections:
                    refs[udid].connections.append(conn)
            # Fill names from lockdown over USB (cheap, no pairing needed for these keys).
            for ref in refs.values():
                if not ref.usb:
                    continue
                try:
                    from pymobiledevice3.lockdown import create_using_usbmux

                    ld = loop.run_until_complete(
                        create_using_usbmux(serial=ref.udid, connection_type="USB", autopair=False)
                    )
                    info: dict[str, Any] = dict(ld.short_info)
                    ref.name = info.get("DeviceName", "")
                    ref.product_type = info.get("ProductType", "")
                    ref.ios = info.get("ProductVersion", "")
                    ref.device_class = info.get("DeviceClass", "")
                    loop.run_until_complete(ld.close())
                except Exception:
                    pass  # untrusted or locked: doctor reports it when connecting
            return sorted(refs.values(), key=lambda r: r.udid)
        except Exception as e:
            raise _map_exception(e) from e
        finally:
            loop.close()

    def connect(self, ref: DeviceRef, transport: str = "USB") -> Session:
        return RealSession(ref, transport)


# --------------------------------------------------------------------------- fake


def fixture_chain(root: Path) -> list[Path]:
    """``root``, then each directory named by a ``base`` file, in lookup order."""
    chain = [root.resolve()]
    while (chain[-1] / "base").is_file():
        nxt = (chain[-1] / (chain[-1] / "base").read_text().strip()).resolve()
        if nxt in chain:
            break
        chain.append(nxt)
    return chain


def fixture_file(root: Path, name: str) -> Path | None:
    for d in fixture_chain(root):
        if (d / name).exists():
            return d / name
    return None


def fake_keychain_password(ssid: str) -> str | None:
    """Under the fake phone, the saved Wi-Fi password for ``ssid`` from the fixture's
    ``keychain.plist`` (synthetic test values), or None. The fake phone never reads the
    Mac's real keychain. Only call this when ``FAKE_ENV`` is set."""
    fake = os.environ.get(FAKE_ENV)
    if not fake:
        raise IphoneError(
            errors.INTERNAL, "fake keychain used without the fake phone", errors.BUG_FIX
        )
    p = fixture_file(Path(fake), "keychain.plist")
    if p is None:
        return None
    with p.open("rb") as f:
        data = plistlib.load(f)
    value = data.get(ssid) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


class FakeSession:
    """Replays a fixture directory. Missing files raise SERVICE_UNAVAILABLE.

    ``overrides.json`` in the fixture directory itself (not inherited from a base)::

        {"folders": {"<old folder name>": "<new name>"},
         "apps": {"<bundle id>": "<new CFBundleDisplayName>"}}

    renames every folder with that name in the icon state, and sets the display
    name of those apps in the app list.
    """

    def __init__(self, ref: DeviceRef, root: Path, transport: str = "USB") -> None:
        self.ref = ref
        self.root = root
        self.transport = transport
        self.writes: list[tuple[str, Any]] = []
        p = root / "overrides.json"
        self.overrides: dict[str, dict[str, str]] = json.loads(p.read_text()) if p.exists() else {}

    def _load(self, name: str) -> Any:
        p = fixture_file(self.root, name)
        if p is None:
            raise IphoneError(
                errors.SERVICE_UNAVAILABLE,
                f"fixture has no {name}",
                "Use a fixture (or probe dump) that holds this file.",
            )
        with p.open("rb") as f:
            return plistlib.load(f)

    # -- simulated phone state for the one-shot writes: name, language, locale, switches,
    # removed apps
    def _fake_dir(self) -> Path:
        from iphonectl import store

        return store.root() / ".fake-device" / self.ref.udid

    def _fake_state(self) -> dict[str, Any]:
        p = self._fake_dir() / "state.json"
        if p.is_file():
            data = json.loads(p.read_text())
            if isinstance(data, dict):
                return data
        return {}

    def _save_fake_state(self, data: dict[str, Any]) -> None:
        p = self._fake_dir() / "state.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")

    def _log_write(self, entry: dict[str, Any]) -> None:
        """Log a write that has been applied (every fake write ends here), then apply the
        ``LINK_DROPS`` marker."""
        log = self._fake_dir() / "writes.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            # The link is noted only when it is Wi-Fi, so USB logs read as before.
            link = {"transport": self.transport} if self.transport != "USB" else {}
            f.write(json.dumps({**entry, **link}) + "\n")
        self._link_drop()

    def _write_gate(self) -> bool:
        """Fixture markers shared by every fake write. ``WRITE_FAILS``: raise
        CONNECTION_FAILED, change nothing. ``WRITE_IGNORED``: accept the write but change
        nothing (returns False), so read-back verification fails."""
        if fixture_file(self.root, "WRITE_FAILS"):
            raise link_error("dropped", self.transport, " (simulated)")
        return not fixture_file(self.root, "WRITE_IGNORED")

    def _link_drop(self) -> None:
        """``LINK_DROPS`` (over Wi-Fi only): the write has landed, then the link drops
        before the reply, the worst case, where only a read-back can tell."""
        if self.transport == "Network" and fixture_file(self.root, "LINK_DROPS"):
            raise link_error("dropped", self.transport, " (simulated)")

    def _removed(self) -> set[str]:
        return set(self._fake_state().get("removed", []))

    def lockdown_values(self) -> dict[str, Any]:
        values = self._load("lockdown.plist")
        name = self._fake_state().get("DeviceName")
        if name is not None:
            values["DeviceName"] = name
        return values

    def disk_usage(self) -> dict[str, Any]:
        return self._load("disk_usage.plist")

    def app_sizes(self) -> dict[str, dict[str, int | None]]:
        sizes = self._load("sizes.plist")
        removed = self._removed()
        return {k: v for k, v in sizes.items() if k not in removed}

    def international(self) -> dict[str, Any]:
        values = self._load("international.plist")
        values.update({k: v for k, v in self._fake_state().items() if k in INTERNATIONAL_KEYS})
        return international_from_values(values)

    def uninstall_app(self, bundle_id: str) -> None:
        self.writes.append(("uninstall_app", bundle_id))
        apps = self.apps()
        if bundle_id not in apps:
            raise IphoneError(
                errors.INTERNAL,
                f"AppInstallError: APIInternalError: no app {bundle_id} (simulated)",
                errors.BUG_FIX,
            )
        if self._write_gate():
            # iOS also takes the app off the Home Screen.
            state = self.icon_state()
            data = self._fake_state()
            data["removed"] = sorted(set(data.get("removed", [])) | {bundle_id})
            self._save_fake_state(data)
            path = self._state_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                plistlib.dumps(_without_app(state, bundle_id), fmt=plistlib.FMT_BINARY)
            )
        self._log_write({"op": "uninstall_app", "id": bundle_id})

    def set_device_name(self, name: str) -> None:
        self.writes.append(("set_device_name", name))
        if self._write_gate():
            data = self._fake_state()
            data["DeviceName"] = name
            self._save_fake_state(data)
        self._log_write({"op": "set_device_name", "value": name})

    def set_international(self, key: str, value: str) -> None:
        check_international_key(key)
        self.writes.append(("set_international", (key, value)))
        if self._write_gate():
            data = self._fake_state()
            data[key] = value
            self._save_fake_state(data)
        self._log_write({"op": "set_international", "key": key, "value": value})

    def switches(self) -> dict[str, bool | None]:
        # The fixture's switches.plist holds the raw values by lockdown key.
        p = fixture_file(self.root, "switches.plist")
        raw = self._load("switches.plist") if p is not None else {}
        state = self._fake_state().get("switches", {})
        out = {}
        for name, (_, key) in SWITCHES.items():
            out[name] = switch_value(state[name] if name in state else raw.get(key))
        return out

    def set_switch(self, name: str, on: bool) -> None:
        check_switch(name)
        self.writes.append(("set_switch", (name, on)))
        if self._write_gate():
            data = self._fake_state()
            data.setdefault("switches", {})[name] = on
            self._save_fake_state(data)
        self._log_write({"op": "set_switch", "name": name, "on": on})

    def restart(self) -> None:
        self.writes.append(("restart", None))
        if self._write_gate():
            data = self._fake_state()
            data["restarts"] = int(data.get("restarts", 0)) + 1
            self._save_fake_state(data)
        self._log_write({"op": "restart"})

    def battery(self) -> dict[str, Any]:
        return self._load("battery.plist")

    def _state_file(self) -> Path:
        return self._fake_dir() / "icon_state.plist"

    def icon_state(self) -> list[Any]:
        written = self._state_file()
        if written.is_file():
            with written.open("rb") as f:
                return plistlib.load(f)
        state = self._load("icon_state.plist")
        renames = self.overrides.get("folders", {})
        if renames:

            def walk(items: list[Any]) -> None:
                for it in items:
                    if isinstance(it, dict) and it.get("listType") == "folder":
                        if it.get("displayName") in renames:
                            it["displayName"] = renames[it["displayName"]]
                        for page in it.get("iconLists", []):
                            walk(page)

            for page in state:
                walk(page)
        return state

    def icon_metrics(self) -> dict[str, Any]:
        return self._load("metrics.plist")

    def apps(self) -> dict[str, dict[str, Any]]:
        apps = self._load("apps.plist")
        for bundle_id, name in self.overrides.get("apps", {}).items():
            if bundle_id in apps:
                apps[bundle_id]["CFBundleDisplayName"] = name
        for bundle_id in self._removed():
            apps.pop(bundle_id, None)
        return apps

    def icon_png(self, bundle_id: str) -> bytes | None:
        p = fixture_file(self.root, f"icons/{bundle_id}.png")
        return p.read_bytes() if p else None

    def set_icon_state(self, state: list[Any]) -> None:
        """Persist the write in the local store; fixture markers simulate failures.

        ``WRITE_FAILS`` and ``WRITE_IGNORED`` work as for every fake write
        (``_write_gate``). ``REFLOW``: the phone accepts the write but swaps the first two
        items of the first page, as iOS reflowing icons would.
        """
        import copy

        check_writable_state(state)
        self.writes.append(("set_icon_state", copy.deepcopy(state)))
        if self._write_gate():
            stored = copy.deepcopy(state)
            if fixture_file(self.root, "REFLOW") and len(stored) > 1 and len(stored[1]) > 1:
                stored[1][0], stored[1][1] = stored[1][1], stored[1][0]
            path = self._state_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(stored, fmt=plistlib.FMT_BINARY))
        self._log_write({"op": "set_icon_state", "items": sum(len(p) for p in state)})

    # -- profiles, backup, crash reports, syslog, files
    #
    # Fixture files: profiles.plist (a GetProfileList reply), backup_info.plist,
    # crash_reports.plist (a list of {path, mtime, contents}), syslog.txt,
    # documents.plist ({bundle id: tree}) and media.plist (a tree). A tree is a dict: a
    # dict value is a folder, bytes a file. Profiles installed or removed through the
    # fake phone, and the date of its last local backup, are kept in state.json.

    def profiles(self) -> dict[str, Any]:
        data = self._load("profiles.plist")
        st = self._fake_state()
        removed = set(st.get("profiles_removed", []))
        installed = st.get("profiles_installed", {})
        meta = {k: v for k, v in data.get("ProfileMetadata", {}).items() if k not in removed}
        manifest = {k: v for k, v in data.get("ProfileManifest", {}).items() if k not in removed}
        order = [k for k in data.get("OrderedIdentifiers", []) if k not in removed]
        for ident, m in installed.items():
            meta[ident] = m
            manifest[ident] = {"Description": m.get("PayloadDisplayName", ""), "IsActive": True}
            if ident not in order:
                order.append(ident)
        return {
            "Status": "Acknowledged",
            "OrderedIdentifiers": order,
            "ProfileManifest": manifest,
            "ProfileMetadata": meta,
        }

    def install_profile(self, payload: bytes) -> None:
        """As the real phone after the user approves it in Settings: the profile appears
        in the list. Only metadata is kept or logged, never the payload (it can hold a
        password). ``WRITE_IGNORED``: the user never installs it."""
        data = check_profile_payload(payload)
        ident = data["PayloadIdentifier"]
        meta = {k: data[k] for k in PROFILE_META_KEYS if k in data}
        items = data.get("PayloadContent")
        meta["PayloadContent"] = [
            {k: it[k] for k in PROFILE_ITEM_KEYS if k in it}
            for it in (items if isinstance(items, list) else [])
            if isinstance(it, dict)
        ]
        types = [it.get("PayloadType") for it in meta["PayloadContent"]]
        self.writes.append(("install_profile", ident))
        if self._write_gate():
            st = self._fake_state()
            st.setdefault("profiles_installed", {})[ident] = meta
            st["profiles_removed"] = [x for x in st.get("profiles_removed", []) if x != ident]
            self._save_fake_state(st)
        self._log_write({"op": "install_profile", "identifier": ident, "types": types})

    def remove_profile(self, identifier: str) -> None:
        """Like the library: an identifier that is not installed is a silent no-op. A
        profile with PayloadRemovalDisallowed is refused, as the phone would."""
        self.writes.append(("remove_profile", identifier))
        meta = self.profiles()["ProfileMetadata"].get(identifier)
        if meta is not None and meta.get("PayloadRemovalDisallowed"):
            raise IphoneError(
                errors.PHONE_REFUSED,
                "The phone refused the profile request: removal is not allowed (simulated).",
                "Tell the user what the phone said; do not retry without their go-ahead.",
            )
        if meta is not None and self._write_gate():
            st = self._fake_state()
            st.get("profiles_installed", {}).pop(identifier, None)
            st["profiles_removed"] = sorted(set(st.get("profiles_removed", [])) | {identifier})
            self._save_fake_state(st)
        self._log_write({"op": "remove_profile", "identifier": identifier})

    def backup_info(self) -> dict[str, Any]:
        values = self._load("backup_info.plist")
        last = self._fake_state().get("last_backup")
        if last is not None:
            values["LastiTunesBackupDate"] = last
        return values

    def make_backup(self, directory: Path, full: bool, progress: ProgressFn | None = None) -> Path:
        """A small synthetic backup in ``directory/<udid>/``: Info.plist, Status.plist
        (finished), Manifest.plist and Manifest.db. ``BACKUP_LOCKED`` raises LOCKED as the
        phone does when it locks mid-run; ``BACKUP_NO_SPACE`` raises NO_SPACE;
        ``WRITE_FAILS`` raises CONNECTION_FAILED; ``WRITE_IGNORED`` leaves an unfinished
        backup (Status.plist not finished, no Manifest.db)."""
        self.writes.append(("make_backup", full))
        if fixture_file(self.root, "BACKUP_LOCKED"):
            raise _backup_device_error(
                Exception(
                    "The device reported an error: {'ErrorCode': 208, 'ErrorDescription': "
                    "'Device locked (MBErrorDomain/208)', 'MessageName': 'Response'}"
                )
            )
        if fixture_file(self.root, "BACKUP_NO_SPACE"):
            raise IphoneError(
                errors.NO_SPACE,
                "This Mac ran out of disk space (simulated).",
                "Free space on the Mac, then ask the user before starting again.",
            )
        completes = self._write_gate()
        dev = Path(directory) / self.ref.udid
        dev.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        steps = (0.0, 50.0, 100.0) if completes else (0.0, 50.0)
        if progress is not None:
            for pct in steps:
                progress(pct)
        values = self.lockdown_values()
        info = {
            "Device Name": values.get("DeviceName", ""),
            "Display Name": values.get("DeviceName", ""),
            "Product Type": values.get("ProductType", ""),
            "Product Version": values.get("ProductVersion", ""),
            "Build Version": values.get("BuildVersion", ""),
            "Unique Identifier": self.ref.udid,
            "Target Identifier": self.ref.udid,
            "Target Type": "Device",
            "Last Backup Date": now.replace(tzinfo=None),
        }
        (dev / "Info.plist").write_bytes(plistlib.dumps(info))
        status = {
            "BackupState": "new",
            "Date": now.replace(tzinfo=None),
            "IsFullBackup": bool(full),
            "SnapshotState": "finished" if completes else "uploading",
            "UUID": "00000000-0000-0000-0000-000000000B0B",
            "Version": "3.3",
        }
        (dev / "Status.plist").write_bytes(plistlib.dumps(status, fmt=plistlib.FMT_BINARY))
        manifest = {"IsEncrypted": False, "Version": "10.0", "Date": now.replace(tzinfo=None)}
        (dev / "Manifest.plist").write_bytes(plistlib.dumps(manifest))
        if completes:
            db = dev / "Manifest.db"
            db.unlink(missing_ok=True)
            con = sqlite3.connect(db)
            try:
                con.execute(
                    "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, "
                    "relativePath TEXT, flags INTEGER, file BLOB)"
                )
                con.execute("CREATE TABLE Properties (key TEXT PRIMARY KEY, value BLOB)")
                con.executemany(
                    "INSERT INTO Files VALUES (?, ?, ?, ?, NULL)",
                    [
                        ("0" * 40, "HomeDomain", "Library/Preferences/example.plist", 1),
                        ("1" * 40, "CameraRollDomain", "Media/DCIM/100APPLE", 2),
                    ],
                )
                con.commit()
            finally:
                con.close()
            st = self._fake_state()
            st["last_backup"] = (now - MAC_EPOCH).total_seconds()
            self._save_fake_state(st)
        self._log_write({"op": "make_backup", "full": bool(full), "directory": str(directory)})
        return dev

    def crash_reports(
        self, want_header: WantHeader | None = None, max_headers: int = 0
    ) -> list[dict[str, Any]]:
        rows = self._load("crash_reports.plist")
        contents = {r["path"]: r["contents"] for r in rows}
        out = sorted(
            (_entry(r["path"], "file", len(r["contents"]), r["mtime"]) for r in rows),
            key=lambda e: e["path"],
        )
        for e in _header_targets(out, want_header, max_headers):
            # As the real phone: only the first HEADER_READ_BYTES are looked at.
            e["header"] = header_line(contents[e["path"]][:HEADER_READ_BYTES])
        return out

    def read_crash_report(self, path: str) -> bytes:
        rel = check_phone_path(path)
        for r in self._load("crash_reports.plist"):
            if r["path"] == rel:
                return r["contents"]
        raise IphoneError(
            errors.NOT_FOUND,
            f"No such file or folder on the phone: /{rel}",
            "List the folder first and use a path exactly as the listing shows it.",
        )

    def clock(self) -> dict[str, Any]:
        """The fake phone's clock: the lockdown fixture's clock keys, fixed, so the
        fixture's syslog lines dated before it are the relay's replay. A ``CLOCK_KEYS``
        marker keeps only the keys it lists."""
        values = clock_values(self.lockdown_values())
        marker = fixture_file(self.root, FAKE_CLOCK_KEYS)
        if marker is not None:
            keep = set(marker.read_text().split())
            values = {k: v for k, v in values.items() if k in keep}
        return values

    def syslog(self, seconds: float, on_message: OnMessage) -> dict[str, Any]:
        """Replays ``syslog.txt`` through ``on_message`` as the relay would, then ends
        with "time" (the fake does not wait). The ``SYSLOG_DROP_AFTER`` marker (a number
        N) drops the connection after N messages, or before the first when N is 0."""
        check_syslog_limits(seconds)
        p = fixture_file(self.root, "syslog.txt")
        if p is None:
            raise IphoneError(
                errors.SERVICE_UNAVAILABLE,
                "fixture has no syslog.txt",
                "Use a fixture (or probe dump) that holds this file.",
            )
        drop_marker = fixture_file(self.root, FAKE_SYSLOG_DROP)
        drop_after = int(drop_marker.read_text().strip() or 0) if drop_marker else None
        lost = "Lost the connection to the phone (simulated)."
        n = 0
        for message in _fake_messages(p):
            if drop_after is not None and n >= drop_after:
                if n == 0:
                    raise link_error("dropped", self.transport, " (simulated)")
                return syslog_result("disconnected", n, lost)
            n += 1
            if not on_message(message):
                return syslog_result("stopped", n)
        return syslog_result("time", n)

    def _documents_tree(self, bundle_id: str) -> dict[str, Any]:
        if bundle_id not in self.apps():
            raise IphoneError(
                errors.NOT_FOUND,
                f"No app {bundle_id} is installed.",
                "Run `files apps` for the apps that share files.",
            )
        tree = self._load("documents.plist").get(bundle_id)
        if not isinstance(tree, dict):
            raise IphoneError(
                errors.SERVICE_UNAVAILABLE,
                f"The phone would not open the Documents folder of {bundle_id}.",
                "Only apps listed by `files apps` share files over USB.",
            )
        return tree

    def documents(self, bundle_id: str, path: str = "") -> dict[str, Any]:
        return _tree_listing(self._documents_tree(bundle_id), check_phone_path(path))

    def read_document(self, bundle_id: str, path: str) -> bytes:
        return _tree_read(self._documents_tree(bundle_id), check_phone_path(path), path)

    def media(self, path: str = "") -> dict[str, Any]:
        return _tree_listing(self._load("media.plist"), check_phone_path(path))

    def read_media(self, path: str) -> bytes:
        return _tree_read(self._load("media.plist"), check_phone_path(path), path)

    def mac_free_bytes(self, path: Path) -> int:
        """The Mac's free space as the fake phone pretends it: ``IPHONECTL_FAKE_FREE_GB``,
        else ``FreeBytes`` in the fixture's ``mac.plist``, else 500 GB. Never the host's
        real free space, so results do not depend on the machine running them."""
        raw = os.environ.get(FAKE_FREE_ENV)
        if raw:
            try:
                gb = float(raw)
            except ValueError:
                gb = -1.0
            if not 0 <= gb < 1e9:  # also refuses nan and inf
                raise IphoneError(
                    errors.BAD_INPUT,
                    f"{FAKE_FREE_ENV} must be a number of GB, not {raw!r}.",
                    f"Set {FAKE_FREE_ENV} to a number such as 40, or unset it.",
                )
            return int(gb * 10**9)
        p = fixture_file(self.root, "mac.plist")
        if p is not None:
            with p.open("rb") as f:
                value = plistlib.load(f).get("FreeBytes")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return FAKE_FREE_DEFAULT

    def close(self) -> None:
        pass


# Every fake file and folder has this modification time (2026-11-30 12:00 UTC).
FAKE_MTIME = datetime(2026, 11, 30, 12, 0, tzinfo=UTC).timestamp()


def _fake_messages(path: Path):
    """``syslog.txt`` as relay items, one per message, read a line at a time. A message
    can span several lines (a dumped dictionary, say); a line that does not start with
    a timestamp continues the message before it, as the relay sends it."""
    current: str | None = None
    with path.open(encoding="utf-8") as f:
        for raw in f:
            ln = raw.rstrip("\n")
            if not ln:
                continue
            if current is not None and not _SYSLOG_START.match(ln):
                current += "\n" + ln
                continue
            if current is not None:
                yield current
            current = ln
    if current is not None:
        yield current


def _tree_node(tree: dict[str, Any], rel: str) -> Any:
    node: Any = tree
    for part in rel.split("/") if rel else []:
        if not isinstance(node, dict) or part not in node:
            raise IphoneError(
                errors.NOT_FOUND,
                f"No such file or folder on the phone: /{rel}",
                "List the folder first and use a path exactly as the listing shows it.",
            )
        node = node[part]
    return node


def _tree_kind(node: Any) -> tuple[str, int]:
    if isinstance(node, dict):
        return "dir", 0
    return "file", len(node)


def _tree_listing(tree: dict[str, Any], rel: str) -> dict[str, Any]:
    node = _tree_node(tree, rel)
    kind, size = _tree_kind(node)
    entries = []
    if kind == "dir":
        for name, child in node.items():
            ck, cs = _tree_kind(child)
            entries.append(_entry(_join(rel, name), ck, cs, FAKE_MTIME, name))
    return _listing(rel, kind, size, FAKE_MTIME, entries)


def _tree_read(tree: dict[str, Any], rel: str, given: Any) -> bytes:
    node = _tree_node(tree, rel) if rel else tree
    if isinstance(node, dict):
        raise _not_a_file(given)
    return bytes(node)


def _without_app(state: list[Any], bundle_id: str) -> list[Any]:
    """A copy of a raw icon state with every icon of one app removed, as iOS does on
    uninstall. A folder page left empty is dropped, and so is a folder left empty."""

    def keep(item: Any) -> bool:
        if not isinstance(item, dict) or "iconType" in item or "webClipURL" in item:
            return True
        if item.get("listType") == "folder":
            return True
        return (item.get("bundleIdentifier") or item.get("displayIdentifier")) != bundle_id

    def walk(items: list[Any]) -> list[Any]:
        out = []
        for it in items:
            if not keep(it):
                continue
            if isinstance(it, dict) and it.get("listType") == "folder":
                pages = [walk(p) for p in it.get("iconLists") or []]
                pages = [p for p in pages if p]
                if not pages:
                    continue
                it = {**it, "iconLists": pages}
            out.append(it)
        return out

    return [walk(p) if isinstance(p, list) else p for p in state]


class FakeBackend:
    def __init__(self, root: Path) -> None:
        self.root = root

    def list_devices(self) -> list[DeviceRef]:
        p = fixture_file(self.root, "devices.plist")
        if p is None:
            return []
        with p.open("rb") as f:
            rows = plistlib.load(f)
        return [DeviceRef(**r) for r in rows]

    def connect(self, ref: DeviceRef, transport: str = "USB") -> Session:
        if transport not in ref.connections:
            # Like the library: the named link is used or nothing is, never the other one.
            raise link_error("gone", transport)
        if (self.root / "LOCKED").exists():
            raise IphoneError(
                errors.LOCKED,
                "The phone is locked.",
                "Unlock the iPhone with its passcode and keep it unlocked, then try again.",
            )
        return FakeSession(ref, self.root, transport)


# --------------------------------------------------------------------------- selection


def not_macos_error() -> IphoneError:
    return IphoneError(
        errors.NOT_MACOS,
        f"This host is {sys.platform}, not macOS; it cannot reach usbmuxd (USB, or Wi-Fi "
        "when chosen).",
        "Run the skill in Claude Code on the Mac the iPhone is plugged into. The Claude "
        "app's device shell is a Linux VM without USB access.",
    )


def get_backend() -> Backend:
    fake = os.environ.get(FAKE_ENV)
    if fake:
        root = Path(fake)
        if not root.is_dir():
            # Never fall through to the real phone, and do not pretend none is connected.
            raise IphoneError(
                errors.BAD_INPUT,
                f"{FAKE_ENV} names {fake!r}, which is not a directory (relative paths are "
                "taken from the current directory).",
                f"Set {FAKE_ENV} to the fixture directory's absolute path.",
            )
        return FakeBackend(root)
    return RealBackend()


def select_device(refs: list[DeviceRef], udid: str | None, allow_wifi: bool = False) -> DeviceRef:
    """Pick the one device to act on, applying the one-device rule. Wi-Fi is used only
    for the phone named by ``udid`` when ``allow_wifi`` is set and it has no cable; a
    phone is never picked because it is on the network."""
    if udid:
        for r in refs:
            if r.udid == udid:
                if r.usb or (allow_wifi and "Network" in r.connections):
                    return r
                raise IphoneError(
                    errors.NO_DEVICE,
                    f"{udid} is visible over Wi-Fi only.",
                    _WIFI_ONLY_FIX,
                )
        if allow_wifi:
            # The phone the user chose for Wi-Fi is not listed: asleep, or off the network.
            raise IphoneError(
                errors.DEVICE_NOT_FOUND,
                f"No phone with UDID {udid} is visible over USB or Wi-Fi.",
                "Ask the user to wake and unlock the phone and keep it on the same network as "
                "this Mac, then run `doctor` again with the same --udid --allow-wifi; or "
                "connect the cable.",
            )
        raise IphoneError(
            errors.DEVICE_NOT_FOUND,
            f"No connected device has UDID {udid}.",
            "Run `scripts/iphone doctor` without --udid to see the connected phone(s).",
        )
    usb = [r for r in refs if r.usb]
    if not usb:
        if refs:
            raise _wifi_only(refs)
        raise IphoneError(
            errors.NO_DEVICE,
            "No iPhone is connected over USB.",
            "Connect the iPhone with a USB data cable (not a charge-only cable) and unlock it.",
        )
    if len(usb) > 1:
        names = ", ".join(f"{r.name or '?'} ({r.udid})" for r in usb)
        raise IphoneError(
            errors.MULTIPLE_DEVICES,
            f"Several iPhones are connected: {names}.",
            "Ask the user which phone to use and pass --udid on every call.",
        )
    return usb[0]


_WIFI_ONLY_FIX = (
    "Connect the iPhone with a USB data cable and unlock it. Only if the user asks to work "
    "over Wi-Fi: ask which phone, then pass `--udid <UDID> --allow-wifi` before the "
    "subcommand on every call."
)


def _wifi_only(refs: list[DeviceRef]) -> IphoneError:
    # Only UDIDs: names are blank over Wi-Fi, and nothing connects to these phones.
    return IphoneError(
        errors.NO_DEVICE,
        "No iPhone is connected over USB. Visible over Wi-Fi only: "
        f"{', '.join(r.udid for r in refs)}.",
        _WIFI_ONLY_FIX,
    )


def open_session(
    udid: str | None = None,
    backend: Backend | None = None,
    refs: list[DeviceRef] | None = None,
    allow_wifi: bool = False,
) -> Session:
    """Select the phone (from ``refs`` if given, else a fresh listing) and connect. Over
    Wi-Fi, check that the phone that answered is the one named, and fill in its name,
    model and class, which the listing leaves blank for a phone it sees only on Wi-Fi."""
    backend = backend or get_backend()
    ref = select_device(backend.list_devices() if refs is None else refs, udid, allow_wifi)
    transport = "USB" if ref.usb else "Network"
    session = backend.connect(ref, transport)
    if transport == "Network":
        try:
            v = session.lockdown_values()
        except BaseException:
            session.close()
            raise
        if v.get("UniqueDeviceID") != ref.udid:
            session.close()
            raise IphoneError(
                errors.WRONG_DEVICE,
                f"The phone that answered over Wi-Fi is not {ref.udid}.",
                "Nothing was changed. Run `scripts/iphone doctor` without --allow-wifi and "
                "ask the user which phone to use.",
            )
        ref.name = str(v.get("DeviceName") or ref.name)
        ref.product_type = str(v.get("ProductType") or ref.product_type)
        ref.ios = str(v.get("ProductVersion") or ref.ios)
        ref.device_class = str(v.get("DeviceClass") or ref.device_class)
    if ref.device_class and ref.device_class != "iPhone":
        session.close()
        raise IphoneError(
            errors.NOT_IPHONE,
            f"{ref.name} is a {ref.device_class}; only iPhone is supported.",
            "Connect an iPhone instead.",
        )
    return session
