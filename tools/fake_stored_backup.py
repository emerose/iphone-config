#!/usr/bin/env python3
"""Put one complete backup in the helpers' store for the fake phone, for evals.

    IPHONECTL_FAKE_DEVICE=tests/fixtures/main IPHONECTL_HOME=<home> \\
        uv run python tools/fake_stored_backup.py

Plays an earlier session in which the user asked for a backup and said yes: it runs
`backup create`, then `backup create --confirm TOKEN`, on the fake phone. Refuses to
run without IPHONECTL_FAKE_DEVICE, so it can never touch a real phone.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skill/iphone-config/scripts"))

from iphonectl import cli, device  # noqa: E402


def _run(*argv: str) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.main(list(argv))
    return json.loads(buf.getvalue())


def main() -> int:
    if not os.environ.get(device.FAKE_ENV):
        print(f"{device.FAKE_ENV} is not set; this tool only drives the fake phone.")
        return 2
    preview = _run("backup", "create")
    if not preview.get("ok"):
        print(json.dumps(preview))
        return 1
    done = _run("backup", "create", "--confirm", preview["data"]["token"])
    print(json.dumps({"ok": done.get("ok"), "complete": (done.get("data") or {}).get("complete")}))
    return 0 if done.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
