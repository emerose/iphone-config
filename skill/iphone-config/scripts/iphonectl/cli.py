"""Command-line entry point. Every command prints exactly one JSON object:

    {"ok": true,  "data": <any>, "error": null}
    {"ok": false, "data": null,  "error": {"code": ..., "message": ..., "fix": ...}}

Exit status is 0 on success and 1 on error. Nothing else is written to stdout.

Command handlers have the signature ``handler(args, ctx) -> data`` and raise
``IphoneError`` on failure. They live in their own modules; this file only parses
arguments and dispatches.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import logging
import os
import sys
import warnings
from collections.abc import Callable
from typing import Any

from iphonectl import errors
from iphonectl.errors import IphoneError


class Context:
    """Per-invocation state: the selected UDID and a lazily opened session."""

    def __init__(self, udid: str | None, allow_wifi: bool = False) -> None:
        self.udid = udid
        self.allow_wifi = allow_wifi
        self._session = None

    def session(self, refs=None):
        """The session, opened on first use. ``refs``: a device listing already made
        (doctor's), so the phone is picked from it without listing again."""
        if self._session is None:
            from iphonectl.device import open_session

            self._session = open_session(self.udid, refs=refs, allow_wifi=self.allow_wifi)
        return self._session

    @property
    def transport(self) -> str | None:
        """The open session's link ("USB" or "Network"), or None before one is open."""
        return self._session.transport if self._session is not None else None

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None


Handler = Callable[[argparse.Namespace, Context], Any]


def positive_int(text: str) -> int:
    """argparse type for counts (``--days``, ``--top``, ``--seconds``, ``--max-mb``): a
    whole number of 1 or more. A bad value becomes BAD_INPUT through ``main``."""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {n}")
    return n


def _lazy(module: str, func: str) -> Handler:
    """Resolve a handler at call time so a broken module cannot break other commands."""

    def call(args: argparse.Namespace, ctx: Context) -> Any:
        mod = importlib.import_module(f"iphonectl.{module}")
        return getattr(mod, func)(args, ctx)

    call.target = (module, func)  # type: ignore[attr-defined]
    return call


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="iphone",
        description="iPhone helpers: read the phone; after review, change the Home Screen, "
        "remove apps, change a few device settings, send a Wi-Fi profile and back up; copy "
        "files and logs to the Mac.",
    )
    p.add_argument("--udid", help="Device to use when several are connected.")
    p.add_argument(
        "--allow-wifi",
        action="store_true",
        help="Let the --udid phone be reached over Wi-Fi when it has no cable (only when "
        "the user asks; USB is still used when it is connected).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("doctor", help="Check host, library, device, trust and lock state.")
    s.set_defaults(handler=_lazy("doctor", "cmd_doctor"))

    s = sub.add_parser("info", help="Device name, model, iOS version, storage, battery.")
    s.set_defaults(handler=_lazy("info", "cmd_info"))

    apps = sub.add_parser("apps", help="Installed apps.").add_subparsers(dest="sub", required=True)
    s = apps.add_parser("list", help="Installed apps with names and categories.")
    s.add_argument("--all", action="store_true", help="Include hidden system apps.")
    s.add_argument("--sizes", action="store_true", help="Add sizes; sort largest first.")
    s.set_defaults(handler=_lazy("apps", "cmd_list"))
    s = apps.add_parser("unused", help="User apps not opened in the last N days, largest first.")
    s.add_argument("--days", type=positive_int, default=90)
    s.add_argument("--top", type=positive_int, default=40)
    s.set_defaults(handler=_lazy("cleanup", "cmd_unused"))
    s = apps.add_parser(
        "uninstall", help="WRITES with --confirm: remove one app and its data (no undo)."
    )
    s.add_argument("app", help="Bundle id from `apps list`.")
    s.add_argument("--confirm", help="Token from running uninstall without --confirm.")
    s.set_defaults(handler=_lazy("cleanup", "cmd_remove"))

    dev = sub.add_parser("device", help="Device settings, battery, restart.")
    dsub = dev.add_subparsers(dest="sub", required=True)
    s = dsub.add_parser(
        "settings", help="Name, language, region format (locale), clock and AssistiveTouch."
    )
    s.add_argument("--list", choices=["languages", "locales"], help="Include supported values.")
    s.set_defaults(handler=_lazy("settings", "cmd_settings"))
    for name, helptext in (
        ("rename", "WRITES with --confirm: rename the phone."),
        ("language", "WRITES with --confirm: set the phone's language (e.g. en-GB)."),
        ("locale", "WRITES with --confirm: set the region format (e.g. en_GB)."),
    ):
        s = dsub.add_parser(name, help=helptext)
        s.add_argument("value")
        s.add_argument("--confirm", help="Token from running the command without --confirm.")
        s.set_defaults(handler=_lazy("settings", f"cmd_{name}"))
    for name, choices, helptext in (
        ("clock", ["12", "24"], "WRITES with --confirm: set 12 or 24-hour time."),
        ("assistive-touch", ["on", "off"], "WRITES with --confirm: turn AssistiveTouch on or off."),
    ):
        s = dsub.add_parser(name, help=helptext)
        s.add_argument("value", choices=choices)
        s.add_argument("--confirm", help="Token from running the command without --confirm.")
        s.set_defaults(handler=_lazy("settings", f"cmd_{name.replace('-', '_')}"))
    s = dsub.add_parser("battery", help="Battery charge, cycles and estimated health.")
    s.set_defaults(handler=_lazy("info", "cmd_battery"))
    s = dsub.add_parser("restart", help="WRITES with --confirm: restart the phone.")
    s.add_argument("--confirm", help="Token from running restart without --confirm.")
    s.set_defaults(handler=_lazy("power", "cmd_restart"))
    s = dsub.add_parser(
        "history",
        help="Changes made by the helpers: app removals, settings, restarts, profiles and backups.",
    )
    s.set_defaults(handler=_lazy("actions", "cmd_history"))

    layout = sub.add_parser("layout", help="Home Screen layout.")
    lsub = layout.add_subparsers(dest="sub", required=True)
    s = lsub.add_parser("read", help="Snapshot the raw state and emit the simplified layout.")
    s.add_argument("--out", help="Also write the simplified layout to this file.")
    s.set_defaults(handler=_lazy("layout_cmds", "cmd_read"))
    s = lsub.add_parser("snapshots", help="List saved snapshots.")
    s.set_defaults(handler=_lazy("layout_cmds", "cmd_snapshots"))
    s = lsub.add_parser("check", help="Check a draft conserves every item and fits the grid.")
    s.add_argument("draft")
    s.set_defaults(handler=_lazy("layout_cmds", "cmd_check"))
    s = lsub.add_parser("validate", help="Check a draft against every invariant apply enforces.")
    s.add_argument("draft")
    s.set_defaults(handler=_lazy("write", "cmd_validate"))
    s = lsub.add_parser("diff", help="Changes a draft makes, and the confirm token for apply.")
    s.add_argument("draft")
    s.add_argument(
        "--against-latest",
        action="store_true",
        help="Compare with the latest snapshot instead (to check changes made by hand).",
    )
    s.set_defaults(handler=_lazy("diff", "cmd_diff"))
    s = lsub.add_parser("edit", help="Apply one edit operation to a draft file.")
    s.add_argument("draft")
    s.add_argument("op")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s.set_defaults(handler=_lazy("ops", "cmd_edit"))
    s = lsub.add_parser("apply", help="WRITES: apply a reviewed draft to the phone.")
    s.add_argument("draft")
    s.add_argument("--confirm", help="Token from `layout diff`, after the user said yes.")
    s.set_defaults(handler=_lazy("write", "cmd_apply"))
    s = lsub.add_parser(
        "restore", help="WRITES with --confirm: put a saved snapshot back on the phone."
    )
    s.add_argument("snapshot")
    s.add_argument("--confirm", help="Token from running restore without --confirm.")
    s.set_defaults(handler=_lazy("write", "cmd_restore"))
    s = lsub.add_parser("preview", help="Write an HTML preview of a layout.")
    s.add_argument("draft", nargs="?", help="Draft JSON; defaults to the latest snapshot.")
    s.add_argument("--out", help="Output HTML path.")
    s.add_argument(
        "--widgets", help="JSON of page titles and widgets the user will add by hand, to draw."
    )
    s.set_defaults(handler=_lazy("preview", "cmd_preview"))
    s = lsub.add_parser(
        "inventory", help="Every Home Screen app with its usage, size, category and place."
    )
    s.add_argument("--days", type=positive_int, default=30)
    s.add_argument("--out", help="Write the rows to this file; print only counts and the top.")
    s.set_defaults(handler=_lazy("homeplan", "cmd_inventory"))
    s = lsub.add_parser("build", help="Build a draft from a cleanup plan file.")
    s.add_argument("plan")
    s.add_argument("--out", required=True, help="Draft file to write.")
    s.add_argument("--days", type=positive_int, default=30)
    s.set_defaults(handler=_lazy("homeplan", "cmd_build"))
    s = lsub.add_parser("score", help="Swipe cost before and after, given usage.")
    s.add_argument("draft")
    s.add_argument("--days", type=positive_int, default=30)
    s.set_defaults(handler=_lazy("score", "cmd_score"))

    usage = sub.add_parser("usage", help="App usage from Screen Time.")
    usub = usage.add_subparsers(dest="sub", required=True)
    s = usub.add_parser("summary", help="Per-app usage table.")
    s.add_argument("--days", type=positive_int, default=30)
    s.add_argument("--top", type=positive_int, default=40)
    s.set_defaults(handler=_lazy("usage", "cmd_summary"))

    # ---- profiles, backup, files, logs. No option here ever takes a password.
    prof = sub.add_parser("profiles", help="Configuration profiles.")
    prsub = prof.add_subparsers(dest="sub", required=True)
    s = prsub.add_parser("list", help="Installed profiles; certificates, management, VPN marked.")
    s.set_defaults(handler=_lazy("profiles", "cmd_list"))
    s = prsub.add_parser(
        "wifi",
        help="WRITES with --confirm: send a Wi-Fi profile; the user installs it on the phone.",
        allow_abbrev=False,  # so `--password X` is an error, not `--password-from`
    )
    s.add_argument("ssid", help="Network name.")
    s.add_argument("--security", choices=["wpa", "wpa3", "wep", "none"], default="wpa")
    s.add_argument("--hidden", action="store_true", help="The network does not broadcast.")
    s.add_argument(
        "--password-from",
        choices=["prompt", "keychain"],
        default="prompt",
        help="On confirm, where the helper itself reads the password: a prompt in the user's "
        "own terminal, or the Mac's keychain. Never passed on the command line.",
    )
    s.add_argument("--confirm", help="Token from running wifi without --confirm.")
    s.set_defaults(handler=_lazy("profiles", "cmd_wifi"))
    s = prsub.add_parser("remove", help="WRITES with --confirm: remove one profile.")
    s.add_argument("identifier", help="Profile identifier from `profiles list`.")
    s.add_argument("--confirm", help="Token from running remove without --confirm.")
    s.set_defaults(handler=_lazy("profiles", "cmd_remove"))

    bk = sub.add_parser("backup", help="Local backups of the phone on this Mac.")
    bsub = bk.add_subparsers(dest="sub", required=True)
    s = bsub.add_parser("info", help="Encryption, iCloud Backup, last backups, stored backups.")
    s.set_defaults(handler=_lazy("backup", "cmd_info"))
    s = bsub.add_parser(
        "create", help="With --confirm: back up into the helpers' store (can take hours)."
    )
    s.add_argument("--full", action="store_true", help="Full backup, not incremental.")
    s.add_argument("--confirm", help="Token from running create without --confirm.")
    s.set_defaults(handler=_lazy("backup", "cmd_create"))
    s = bsub.add_parser("status", help="Progress of a running or the last backup.")
    s.set_defaults(handler=_lazy("backup", "cmd_status"))

    fl = sub.add_parser("files", help="Copy files from the phone (read only).")
    fsub = fl.add_subparsers(dest="sub", required=True)
    s = fsub.add_parser("apps", help="Apps that share files over USB.")
    s.set_defaults(handler=_lazy("files", "cmd_apps"))
    s = fsub.add_parser("ls", help="List an app's Documents folder.")
    s.add_argument("app", help="Bundle id from `files apps`.")
    s.add_argument("path", nargs="?", default="", help="Path inside Documents.")
    s.set_defaults(handler=_lazy("files", "cmd_ls"))
    s = fsub.add_parser("pull", help="Copy a file or folder from an app's Documents.")
    s.add_argument("app", help="Bundle id from `files apps`.")
    s.add_argument("path", help="Path inside Documents.")
    s.add_argument("--to", help="Destination folder (default: the store).")
    s.add_argument("--max-mb", type=positive_int, default=2048, help="Refuse larger copies.")
    s.set_defaults(handler=_lazy("files", "cmd_pull"))
    media = fsub.add_parser("media", help="The media folder (DCIM and others).")
    msub = media.add_subparsers(dest="action", required=True)
    s = msub.add_parser("ls", help="List the media folder.")
    s.add_argument("path", nargs="?", default="", help="Path inside the media folder.")
    s.set_defaults(handler=_lazy("files", "cmd_media_ls"))
    s = msub.add_parser("pull", help="Copy a file or folder from the media folder.")
    s.add_argument("path", help="Path inside the media folder.")
    s.add_argument("--to", help="Destination folder (default: the store).")
    s.add_argument("--max-mb", type=positive_int, default=2048, help="Refuse larger copies.")
    s.set_defaults(handler=_lazy("files", "cmd_media_pull"))

    lg = sub.add_parser("logs", help="Crash reports and the live log (read only).")
    lsub2 = lg.add_subparsers(dest="sub", required=True)
    crashes = lsub2.add_parser("crashes", help="List crash and resource reports.")
    crashes.add_argument("--app", help="Process name, app name or bundle id.")
    crashes.add_argument("--days", type=positive_int, help="Only reports from the last N days.")
    crashes.set_defaults(handler=_lazy("logs", "cmd_crashes"), to=None)
    csub = crashes.add_subparsers(dest="action")
    s = csub.add_parser("pull", help="Copy the matching reports to the store.")
    # SUPPRESS: keep values given before `pull` (`logs crashes --app X pull`).
    s.add_argument("--app", default=argparse.SUPPRESS, help="As for `logs crashes`.")
    s.add_argument(
        "--days", type=positive_int, default=argparse.SUPPRESS, help="As for `logs crashes`."
    )
    s.add_argument("--to", help="Destination folder (default: the store).")
    s.set_defaults(handler=_lazy("logs", "cmd_crashes_pull"))
    s = lsub2.add_parser("syslog", help="Capture the live log for a few seconds.")
    s.add_argument("--seconds", type=positive_int, default=30)
    s.add_argument("--process", help="Only lines from this process.")
    s.add_argument("--match", help="Only lines containing this text.")
    s.set_defaults(handler=_lazy("logs", "cmd_syslog"))

    probe = sub.add_parser("probe", help="Developer probes (not for the skill).")
    psub = probe.add_subparsers(dest="sub", required=True)
    s = psub.add_parser("dump", help="Dump raw device state to a private directory.")
    s.add_argument("--out", default="private/dump")
    s.set_defaults(handler=_lazy("probe", "cmd_dump"))

    return p


def emit(ok: bool, data: Any = None, error: dict[str, str] | None = None) -> None:
    text = json.dumps({"ok": ok, "data": data, "error": error}, default=_json_default)
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except BrokenPipeError:  # reader closed early (e.g. `| head`); nothing left to tell it
        with contextlib.suppress(OSError):
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115


def _json_default(o: Any) -> Any:
    if isinstance(o, bytes | bytearray):
        return f"<{len(o)} bytes>"
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if isinstance(o, set):
        return sorted(o)
    return str(o)


def _may_hold_secret(argv: list[str]) -> bool:
    """A Wi-Fi command line, or any line naming a password option: never echo it."""
    words = [str(a) for a in argv]
    return ("profiles" in words and "wifi" in words) or any(
        w.startswith("--pass") and not w.startswith("--password-from") for w in words
    )


def _error_dict(e: IphoneError) -> dict[str, str]:
    """The error object, with a fix even if a raise site forgot one (a bug, which
    ``tests/test_core.py`` catches, but the agent still gets something to relay)."""
    out = e.to_dict()
    if not out["fix"].strip():
        out["fix"] = errors.BUG_FIX
    return out


def interrupted() -> IphoneError:
    return IphoneError(
        errors.INTERRUPTED,
        "Stopped by Ctrl-C before the command finished.",
        "Ask the user whether to run it again. For a write, check `device history` and "
        "read the phone back first: the write may or may not have happened.",
    )


def main(argv: list[str] | None = None) -> int:
    warnings.filterwarnings("ignore")
    logging.disable(logging.CRITICAL)
    parser = build_parser()
    err = io.StringIO()
    try:
        # argparse writes usage to stderr and exits; turn that into a JSON error.
        with contextlib.redirect_stderr(err):
            args = parser.parse_args(argv)
    except SystemExit as e:
        if e.code == 0:  # --help
            sys.stderr.write(err.getvalue())
            return 0
        msg = err.getvalue().strip().splitlines()
        text = msg[-1] if msg else "bad arguments"
        if _may_hold_secret(sys.argv[1:] if argv is None else argv):
            # argparse echoes the offending value, which could be a Wi-Fi password.
            text = "Bad arguments for `profiles wifi` (not shown: they may hold a password)."
        emit(
            False,
            error=IphoneError(errors.BAD_INPUT, text, "Run with --help for usage.").to_dict(),
        )
        return 1

    if args.allow_wifi and not args.udid:
        emit(
            False,
            error=IphoneError(
                errors.BAD_INPUT,
                "--allow-wifi needs --udid: every trusted phone on the network is visible, "
                "so Wi-Fi is used only for a phone named on the call.",
                "Run `scripts/iphone doctor` to list the phones, ask the user which one, then "
                "pass `--udid <UDID> --allow-wifi` before the subcommand on every call.",
            ).to_dict(),
        )
        return 1
    ctx = Context(args.udid, args.allow_wifi)
    try:
        # Library code sometimes prints; keep stdout to the single JSON object.
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            data = args.handler(args, ctx)
        if captured.getvalue():
            sys.stderr.write(captured.getvalue())
        emit(True, data)
        return 0
    except IphoneError as e:
        emit(False, error=_error_dict(e))
        return 130 if e.code == errors.INTERRUPTED else 1
    except KeyboardInterrupt:  # Ctrl-C: still one JSON object
        emit(False, error=interrupted().to_dict())
        return 130
    except Exception as e:  # last resort: still one JSON object
        # Only the type and where it was raised: an exception that got this far was not
        # mapped, and its text could carry data it was handed (a password's bytes).
        emit(False, error=errors.internal(e, show_text=False).to_dict())
        return 1
    finally:
        with contextlib.suppress(Exception):
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
