"""The command line, for every subcommand of ``cli.build_parser()``: it routes to a
handler that exists, prints exactly one JSON object on the fake phone, and refuses a
password on the command line without echoing it. The option defaults that matter are
pinned in ``test_parser_defaults``.

The commands are found by walking the parser, so a new subcommand is covered as soon
as it is added; one whose positional argument has neither fixed choices nor an entry
in ``SAMPLE`` fails here until it gets one.
"""

from __future__ import annotations

import argparse
import importlib
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import MAIN, assert_envelope, run_cli
from iphonectl import cli, errors

SECRET = "correct-horse-battery-staple"


def _commands(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = ()
) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    """Every command line prefix that reaches a handler, with its parser."""
    if parser.get_default("handler") is not None:
        yield " ".join(path), parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _commands(sub, (*path, name))


COMMANDS = dict(_commands(cli.build_parser()))

# A value for each required positional argument, by its name, so every command can be
# parsed and run on the fake phone. DEST is replaced by a folder under tmp_path.
SAMPLE = {
    "app": "com.example.app004",
    "path": "notes.txt",
    "value": "Spare phone",
    "draft": "DEST/draft.json",
    "snapshot": "20261206T130401Z-deadbeef",
    "identifier": "com.example.guest-wifi",
    "ssid": "Home",
    "op": "move",
    "plan": "DEST/plan.json",
}
SAMPLE_FOR = {"files media pull": {"path": "DCIM/100APPLE"}}
# Options that keep a run short and its files under tmp_path.
OPTIONS = {
    "logs syslog": ["--seconds", "1"],
    "probe dump": ["--out", "DEST/dump"],
    "layout build": ["--out", "DEST/draft.json"],
}

# Lines with options, routed to the handler named.
WIRING = {
    "profiles list": ("profiles", "cmd_list"),
    "profiles wifi Home --security wpa3 --hidden --password-from keychain": (
        "profiles",
        "cmd_wifi",
    ),
    "profiles wifi Home --confirm abc": ("profiles", "cmd_wifi"),
    "profiles remove com.example.guest-wifi --confirm abc": ("profiles", "cmd_remove"),
    "backup info": ("backup", "cmd_info"),
    "backup create --full --confirm abc": ("backup", "cmd_create"),
    "backup status": ("backup", "cmd_status"),
    "files apps": ("files", "cmd_apps"),
    "files ls com.example.app004": ("files", "cmd_ls"),
    "files ls com.example.app004 Exports": ("files", "cmd_ls"),
    "files pull com.example.app004 notes.txt --to DEST --max-mb 5": ("files", "cmd_pull"),
    "files media ls": ("files", "cmd_media_ls"),
    "files media ls DCIM": ("files", "cmd_media_ls"),
    "files media pull DCIM/100APPLE --to DEST": ("files", "cmd_media_pull"),
    "logs crashes": ("logs", "cmd_crashes"),
    "logs crashes --app App007 --days 30": ("logs", "cmd_crashes"),
    "logs crashes pull --app App007 --to DEST": ("logs", "cmd_crashes_pull"),
    "logs crashes --app App007 --days 9 pull": ("logs", "cmd_crashes_pull"),
    "logs syslog --seconds 1 --process App007 --match cache": ("logs", "cmd_syslog"),
}


def positionals(command: str) -> list[str]:
    """Sample values for the command's required positional arguments, in order."""
    out = []
    for action in COMMANDS[command]._actions:
        if action.option_strings or isinstance(action, argparse._SubParsersAction):
            continue
        if action.nargs in ("?", "*", argparse.REMAINDER):
            continue
        if action.choices:  # a fixed set of values: the first is as good as any
            out.append(next(iter(action.choices)))
            continue
        values = {**SAMPLE, **SAMPLE_FOR.get(command, {})}
        assert action.dest in values, f"add a SAMPLE value for {command!r} {action.dest!r}"
        out.append(values[action.dest])
    return out


def sample(command: str, dest: Path) -> list[str]:
    words = [*command.split(), *positionals(command), *OPTIONS.get(command, [])]
    return [w.replace("DEST", str(dest)) for w in words]


def target(command: str) -> tuple[str, str]:
    return COMMANDS[command].get_default("handler").target


@pytest.fixture
def home(fake_phone):
    return fake_phone(MAIN)


# --------------------------------------------------------------------------- routing


def test_the_walk_finds_every_command():
    assert len(COMMANDS) >= 40
    for command in ("doctor", "layout apply", "logs crashes", "logs crashes pull", "probe dump"):
        assert command in COMMANDS
    targets = {target(c) for c in COMMANDS}
    assert set(WIRING.values()) <= targets
    assert len(targets) == len(COMMANDS), "two commands share a handler"


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_parser_routes_every_command(command, tmp_path):
    args = cli.build_parser().parse_args(sample(command, tmp_path))
    assert args.handler.target == target(command)
    module, func = target(command)
    assert callable(getattr(importlib.import_module(f"iphonectl.{module}"), func))


@pytest.mark.parametrize("line", list(WIRING))
def test_parser_routes_lines_with_options(line, tmp_path):
    args = cli.build_parser().parse_args(line.replace("DEST", str(tmp_path)).split())
    assert args.handler.target == WIRING[line]


def test_parser_defaults():
    p = cli.build_parser()
    a = p.parse_args(["profiles", "wifi", "Home"])
    assert (a.security, a.hidden, a.password_from, a.confirm) == ("wpa", False, "prompt", None)
    a = p.parse_args(["files", "pull", "com.example.app004", "notes.txt"])
    assert (a.to, a.max_mb) == (None, 2048)
    a = p.parse_args(["files", "media", "pull", "DCIM"])
    assert (a.to, a.max_mb) == (None, 2048)
    a = p.parse_args(["logs", "crashes", "--app", "X", "--days", "3", "pull"])
    assert (a.app, a.days, a.to) == ("X", 3, None)
    a = p.parse_args(["logs", "crashes"])
    assert (a.app, a.days, a.to) == (None, None, None)
    a = p.parse_args(["logs", "syslog"])
    assert (a.seconds, a.process, a.match) == (30, None, None)
    a = p.parse_args(["backup", "create"])
    assert (a.full, a.confirm) == (False, None)


# --------------------------------------------------------------------------- one JSON object


def runs_its_handler(capsys, argv: list[str]) -> dict:
    """Run one line on the fake phone: one JSON object, and parsed and dispatched (an
    argparse error never mentions a handler)."""
    code, obj = run_cli(capsys, *argv)
    if not obj["ok"]:
        message = obj["error"]["message"]
        assert ": error: " not in message, message
        assert "usage" not in message
        assert "unrecognized arguments" not in message
    return obj


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_every_command_prints_one_json_object(home, capsys, command, tmp_path):
    """With a real draft at DEST/draft.json, so the layout commands get past loading it.
    Nothing confirms, so nothing is written to the phone."""
    dest = tmp_path / "dest"
    assert run_cli(capsys, "layout", "read", "--out", dest / "draft.json")[0] == 0
    runs_its_handler(capsys, sample(command, dest))
    assert not (home / ".fake-device").exists() or not any(
        (home / ".fake-device").glob("*/writes.jsonl")
    )


@pytest.mark.parametrize("line", list(WIRING))
def test_lines_with_options_print_one_json_object(home, capsys, line, tmp_path):
    runs_its_handler(capsys, line.replace("DEST", str(tmp_path / "dest")).split())


# --------------------------------------------------------------------------- passwords


def refused_unseen(capsys, argv: list[str]) -> None:
    code = cli.main(argv)
    captured = capsys.readouterr()
    obj = assert_envelope(code, captured.out)
    assert code == 1 and obj["error"]["code"] == errors.BAD_INPUT
    assert SECRET not in captured.out and SECRET not in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        ["profiles", "wifi", "Home", "--password", SECRET],
        ["profiles", "wifi", "Home", f"--password={SECRET}"],
        ["profiles", "wifi", "Home", "--pass", SECRET],
        ["profiles", "wifi", "Home", "--password-from", SECRET],
        ["profiles", "wifi", "Home", SECRET],
    ],
)
def test_a_password_on_the_wifi_command_line_is_refused_and_not_echoed(home, capsys, argv):
    refused_unseen(capsys, argv)


@pytest.mark.parametrize("form", ["--password {}", "--password={}"])
@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_a_password_on_any_command_line_is_refused_and_not_echoed(
    home, capsys, command, form, tmp_path
):
    password = form.format(SECRET).split()
    refused_unseen(
        capsys, [*command.split(), *password, *sample(command, tmp_path)[len(command.split()) :]]
    )


def test_no_password_option_or_environment_anywhere():
    """Safety rule 9: a password is never an argument or an environment variable."""
    pkg = Path(cli.__file__).parent
    env = re.compile(r"(environ|getenv)[^\n]*PASS", re.IGNORECASE)
    for p in pkg.rglob("*.py"):
        text = p.read_text()
        assert not re.search(r"add_argument\(\s*['\"]--pass(?!word-from)", text), p.name
        assert not env.search(text), p.name
