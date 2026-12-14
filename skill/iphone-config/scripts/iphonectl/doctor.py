"""`doctor`: preflight checks, run before every task.

Fails (ok=false) on the first blocking problem, with a fix to relay. On success,
returns the selected device and a list of warnings.
"""

from __future__ import annotations

import os
import platform
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

from iphonectl import __version__, errors
from iphonectl.errors import IphoneError

PINNED_LIBRARY = "11.70.0"
IOS_BASELINE = 26


def _fda_probes() -> tuple[Path, ...]:
    """The usage databases, only readable with Full Disk Access, in the order usage reads
    them (Biome first). Used only to tell the user whether usage-based scoring will
    work: at most one byte is read."""
    from iphonectl import usage

    return (usage.BIOME_SYNC_DB, usage.KNOWLEDGE_DB)


def _major(version: str) -> int:
    try:
        return int(version.split(".")[0])
    except ValueError:
        return 0


def full_disk_access(probes: tuple[Path, ...] | None = None) -> bool | None:
    """True when the first usage database present can be read, False when reading it is
    not permitted, None when none is present (or none can be checked)."""
    for p in _fda_probes() if probes is None else probes:
        try:
            with p.open("rb") as f:
                f.read(1)
            return True
        except PermissionError:
            return False
        except OSError:  # missing, or not a file: try the next
            continue
    return None


def host_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "platform": sys.platform,
        "python": platform.python_version(),
        "iphonectl": __version__,
    }
    if sys.platform == "darwin":
        info["macos"] = platform.mac_ver()[0]
    try:
        from importlib.metadata import version

        info["pymobiledevice3"] = version("pymobiledevice3")
    except PackageNotFoundError:
        info["pymobiledevice3"] = None
    return info


def cmd_doctor(args, ctx) -> dict[str, Any]:
    from iphonectl.device import FAKE_ENV, get_backend, not_macos_error

    host = host_info()
    warnings: list[str] = []
    fake = bool(os.environ.get(FAKE_ENV))

    if not fake and sys.platform != "darwin":
        raise not_macos_error()
    if host["pymobiledevice3"] is None:
        raise IphoneError(
            errors.LIBRARY_MISSING,
            "pymobiledevice3 is not installed in this environment.",
            "Run commands through scripts/iphone, which sets up the pinned environment.",
        )
    if host["pymobiledevice3"] != PINNED_LIBRARY:
        warnings.append(
            f"pymobiledevice3 {host['pymobiledevice3']} differs from the tested "
            f"{PINNED_LIBRARY}; results may differ."
        )

    # One listing: it gives devices_seen, and the session picks its phone from it.
    refs = get_backend().list_devices()
    session = ctx.session(refs)  # selects and connects; raises NOT_TRUSTED / LOCKED / ...
    ref = session.ref
    values = session.lockdown_values()
    ios = values.get("ProductVersion", ref.ios)
    # A cheap SpringBoard call proves the phone is unlocked and services start.
    session.icon_metrics()

    if _major(ios) < IOS_BASELINE:
        warnings.append(
            f"iOS {ios} is older than iOS {IOS_BASELINE}, the oldest supported version."
        )
    transport = session.transport
    if transport == "Network":
        warnings.append(
            "Connected over Wi-Fi: commands are slower, a sleeping phone can stall a "
            "command, and if the link drops during a change the phone must be read back "
            "before anything else. Keep it awake and unlocked. Backups need the cable."
        )
    elif getattr(ctx, "allow_wifi", False):
        warnings.append("--allow-wifi was given, but the phone is on the cable, so USB is used.")
    elif "Network" in ref.connections:
        warnings.append("The phone is also visible over Wi-Fi; only the USB connection is used.")
    # Listed only: nothing connects to a phone nobody named.
    wifi_only = [r.udid for r in refs if not r.usb and r.udid != ref.udid]
    if wifi_only:
        warnings.append(
            f"{len(wifi_only)} other phone(s) are visible over Wi-Fi only; check the name "
            "and UDID with the user before any change."
        )

    fda = None if fake else full_disk_access()
    if fda is False:
        from iphonectl.usage import FDA_FIX

        warnings.append("No Full Disk Access: usage-based scoring is unavailable. " + FDA_FIX)

    return {
        "host": host,
        "device": {
            "udid": ref.udid,
            "name": values.get("DeviceName", ref.name),
            "product_type": values.get("ProductType", ref.product_type),
            "ios": ios,
            "device_class": values.get("DeviceClass", ref.device_class),
            "connections": ref.connections,
            "transport": transport,
        },
        "devices_seen": len(refs),
        "wifi_only_udids": wifi_only,
        "trusted": True,
        "unlocked": True,
        "full_disk_access": fda,
        "warnings": warnings,
    }
