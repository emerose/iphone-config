"""`probe dump`: developer-only raw dump for local checks. Read-only.

Writes plists in the FakeBackend layout, so a dump can be replayed with
``IPHONECTL_FAKE_DEVICE=<dir>``: the Home Screen (icon state and metrics), the app list,
battery, disk usage and device info (lockdown values and the device list). Nothing
else is dumped (profiles, backups, files, crash reports, syslog, app sizes, region
settings): on a replay those reads fail with ``SERVICE_UNAVAILABLE``.
Dumps are never committed; `tests/test_private_dump.py` checks them locally.
Output contains personal data: ``--out`` goes through ``store.guard_destination``, so it
is refused inside this repo except under ``private/`` (gitignored).
"""

from __future__ import annotations

import plistlib
from pathlib import Path
from typing import Any

from iphonectl import store
from iphonectl.errors import IphoneError


def _write(path: Path, obj: Any) -> None:
    with path.open("wb") as f:
        plistlib.dump(obj, f)


def cmd_dump(args, ctx) -> dict[str, Any]:
    out = store.guard_destination(args.out, "--out")
    out.mkdir(parents=True, exist_ok=True)
    s = ctx.session()
    written = []
    _write(out / "devices.plist", [s.ref.to_dict()])
    written.append("devices.plist")
    for name, fn in [
        ("lockdown.plist", s.lockdown_values),
        ("disk_usage.plist", s.disk_usage),
        ("battery.plist", s.battery),
        ("icon_state.plist", s.icon_state),
        ("metrics.plist", s.icon_metrics),
        ("apps.plist", s.apps),
    ]:
        try:
            _write(out / name, fn())
            written.append(name)
        except IphoneError as e:
            written.append(f"{name}: {e.code}")
    return {"dir": str(out), "files": written}
