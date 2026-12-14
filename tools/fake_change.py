#!/usr/bin/env python3
"""Simulate the user rearranging icons on the fake phone, for evals and tests.

    IPHONECTL_FAKE_DEVICE=tests/fixtures/main IPHONECTL_HOME=<home> \\
        uv run python tools/fake_change.py

Swaps the last two items of the last Home Screen page in the fake phone's current
state, as if the user had dragged one icon on the phone. It is not a write through
iphonectl: nothing is logged in ``writes.jsonl``. Refuses to run without
IPHONECTL_FAKE_DEVICE, so it can never touch a real phone.
"""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skill/iphone-config/scripts"))

from iphonectl import device  # noqa: E402


def main() -> int:
    if not os.environ.get(device.FAKE_ENV):
        print(f"{device.FAKE_ENV} is not set; this tool only changes the fake phone.")
        return 2
    s = device.open_session(None)
    state = s.icon_state()
    page = state[-1]
    if len(page) < 2:
        print("The last page has fewer than two items; nothing to swap.")
        return 1
    page[-1], page[-2] = page[-2], page[-1]
    path = s._state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(state, fmt=plistlib.FMT_BINARY))
    print(f"Swapped the last two items of page {len(state) - 1} on the fake phone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
