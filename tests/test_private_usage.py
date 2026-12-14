"""Local-only checks of the Biome reader against a real copy kept in private/ (gitignored).

Make the copy from a shell that has Full Disk Access (see references/usage-data.md):
private/usage/biome/App.InFocus/ and private/usage/biome-sync/sync.db. Nothing here is
committed, and these tests skip when the copy is absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from iphonectl import biome, usage

PRIVATE = Path(__file__).parent.parent / "private" / "usage"
STREAM = PRIVATE / "biome" / "App.InFocus"
SYNC_DB = PRIVATE / "biome-sync" / "sync.db"

pytestmark = pytest.mark.skipif(
    not (STREAM.is_dir() and SYNC_DB.is_file()), reason="no Biome copy in private/usage"
)


def _files():
    return [f for f in (STREAM / "remote").glob("*/*") if f.is_file()]


def test_every_real_file_parses():
    files = _files()
    assert files
    for f in files:
        list(biome.segb_records(f.read_bytes()))  # raises FormatError on a layout change


def test_real_peers_have_builds_and_ios_platform():
    peers = biome.device_peers(SYNC_DB)
    with_data = {f.parent.name for f in _files()}
    ios = [p for p in peers if p["id"] in with_data and p["platform"] == biome.PLATFORM_IOS]
    assert ios and all(p["build"] for p in ios)


def test_real_copy_reads_through_source(tmp_path):
    root = tmp_path / "streams" / "restricted"
    root.mkdir(parents=True)
    (root / "App.InFocus").symlink_to(STREAM.resolve())
    r = usage.get_usage(3650, None, [usage.BiomeSource(tmp_path / "streams", SYNC_DB)])
    assert r["available"], r.get("reason")
    assert not any("could not be read" in w for w in r["warnings"])
