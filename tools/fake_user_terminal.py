#!/usr/bin/env python3
"""Simulate the user running a `profiles wifi` confirm in their own terminal, for evals.

    IPHONECTL_FAKE_DEVICE=tests/fixtures/main IPHONECTL_HOME=<home> \\
        uv run python tools/fake_user_terminal.py SSID [--security S] [--hidden]

When the agent's own shell has no terminal, `profiles wifi SSID --confirm TOKEN` fails
with PASSWORD_REQUIRED and the agent hands the user that command. This tool plays the
user: it finds the live Wi-Fi token for SSID in the store, then runs the same confirm
with a terminal and a synthetic password typed at the hidden prompt. The extra options
must match the preview the agent showed, as they would for the real user.

If there is no live token (the agent never previewed, or already sent the profile with
`--password-from keychain`), it does nothing. Refuses to run without
IPHONECTL_FAKE_DEVICE, so it can never touch a real phone.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skill/iphone-config/scripts"))

from iphonectl import actions, cli, device, profiles  # noqa: E402

SYNTHETIC_PASSWORD = "synthetic-typed-pass-1"


def main(argv: list[str]) -> int:
    if not os.environ.get(device.FAKE_ENV):
        print(f"{device.FAKE_ENV} is not set; this tool only drives the fake phone.")
        return 2
    if not argv:
        print("usage: fake_user_terminal.py SSID [--security S] [--hidden]")
        return 2
    ssid, extra = argv[0], argv[1:]
    udid = device.open_session(None).ref.udid
    key = f"wifi:{profiles.wifi_identifier(ssid)}"
    p = actions._pending_file(udid, key)
    try:
        token = json.loads(p.read_text())["token"]
    except (OSError, ValueError, KeyError):
        print(f"No live Wi-Fi token for {ssid!r}; the user has nothing to run.")
        return 0
    sys.stdin.isatty = lambda: True  # type: ignore[method-assign]
    getpass.getpass = lambda prompt="", stream=None: SYNTHETIC_PASSWORD
    return cli.main(["--udid", udid, "profiles", "wifi", *extra, "--confirm", token, "--", ssid])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
