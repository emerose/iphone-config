"""Local-only checks against real phone dumps kept in private/ (gitignored).

A dump is any directory under private/ written by `iphone probe dump` (it holds
icon_state.plist and metrics.plist). Nothing here is committed and these tests skip
when no dump exists, e.g. on other machines or in CI. They catch real-world shapes the
synthetic fixture might miss.
"""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest
from iphonectl import apps, layout

PRIVATE = Path(__file__).parent.parent / "private"
DUMPS = sorted(
    p.parent for p in PRIVATE.glob("**/icon_state.plist") if (p.parent / "metrics.plist").is_file()
)


def _load(p: Path):
    with p.open("rb") as f:
        return plistlib.load(f)


@pytest.mark.skipif(not DUMPS, reason="no real dumps in private/")
@pytest.mark.parametrize("dump", DUMPS, ids=lambda p: p.name)
def test_real_dump_roundtrips(dump: Path):
    raw = _load(dump / "icon_state.plist")
    metrics = _load(dump / "metrics.plist")
    app_info = _load(dump / "apps.plist") if (dump / "apps.plist").is_file() else None
    lay, side = layout.from_raw(
        raw, metrics, {"udid": "x", "name": "x", "ios": "x"}, "SID", app_info
    )
    assert layout.to_raw(lay, side) == raw
    assert layout.summarize(lay)["unknown"] == 0, "real dump has item kinds the code does not know"
    assert layout.conservation_check(lay, lay)["ok"]
    if app_info is not None:
        inv = apps.inventory(app_info, raw)
        known = {r["id"] for r in inv}
        assert apps.home_screen_ids(raw) <= known, "Home Screen ids missing from the app list"
