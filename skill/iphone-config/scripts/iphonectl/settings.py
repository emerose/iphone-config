"""``device settings`` (read) and ``device rename``, ``device language``, ``device locale``,
``device clock`` and ``device assistive-touch`` (writes; shared order in ``actions.py``).

Each write changes one value and reads it back. The result carries the command that
sets the old value again, since these are reversible. Language and locale must be one
of the values the phone itself lists as supported (``SupportedLanguages``,
``SupportedLocales`` in lockdown's ``com.apple.international`` domain). The clock and
AssistiveTouch are switches (``device.SWITCHES``) set with ``12``/``24`` and
``on``/``off``.
"""

from __future__ import annotations

import difflib
import shlex
import unicodedata
from dataclasses import dataclass
from typing import Any

from iphonectl import actions, confirm, errors
from iphonectl.errors import IphoneError

MAX_NAME = 64


@dataclass(frozen=True)
class Setting:
    key: str  # lockdown key, or a device.SWITCHES name for a switch
    label: str
    field: str  # field in `device settings`
    supported: str | None = None  # field listing the values the phone supports
    switch: tuple[str, str] | None = None  # a switch's (off, on) values on the command line


SETTINGS = {
    "rename": Setting("DeviceName", "name", "name"),
    "language": Setting("Language", "language", "language", supported="supported_languages"),
    "locale": Setting("Locale", "region format (locale)", "locale", supported="supported_locales"),
    "clock": Setting(
        "Uses24HourClock", "time format (12 or 24-hour)", "clock", switch=("12", "24")
    ),
    "assistive-touch": Setting(
        "AssistiveTouch", "AssistiveTouch", "assistive_touch", switch=("off", "on")
    ),
}

# Checked on the spare for language, locale, the clock and AssistiveTouch: Settings and
# the screen follow at once, and both switches read back a change made by hand in Settings.
SHOWS_AT_ONCE_NOTE = (
    "The phone normally shows the new {label} straight away, without a restart. If the "
    "user still sees the old one somewhere, `device restart` (with its own preview and "
    "yes) may help."
)


def _effect(label: str, old: str | None, new: str) -> str:
    if old is None:
        # Nothing to put back: the helpers cannot restore a value the phone did not report.
        return (
            f'Sets the phone\'s {label} to "{new}". The phone did not report the current '
            "value, so there is no undo to the exact previous state."
        )
    return (
        f'Changes the phone\'s {label} from "{old}" to "{new}". It can be changed back '
        "the same way."
    )


def _switch_text(st: Setting, on: bool | None) -> str | None:
    assert st.switch is not None
    return None if on is None else st.switch[on]


def read_settings(s) -> dict[str, Any]:
    values = s.lockdown_values()
    intl = s.international()
    switches = s.switches()
    out: dict[str, Any] = {"name": values.get("DeviceName"), **intl}
    for st in SETTINGS.values():
        if st.switch:
            out[st.field] = _switch_text(st, switches.get(st.key))
    return out


def cmd_settings(args, ctx) -> dict[str, Any]:
    cur = read_settings(ctx.session())
    out = {
        "name": cur["name"],
        "language": cur["language"],
        "locale": cur["locale"],
        "clock": cur["clock"],
        "assistive_touch": cur["assistive_touch"],
        "supported_languages_count": len(cur["supported_languages"]),
        "supported_locales_count": len(cur["supported_locales"]),
    }
    if getattr(args, "list", None) == "languages":
        out["supported_languages"] = cur["supported_languages"]
    elif getattr(args, "list", None) == "locales":
        out["supported_locales"] = cur["supported_locales"]
    return out


def check_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise IphoneError(errors.BAD_INPUT, "The new name is empty.", "Give a name.")
    if len(name) > MAX_NAME:
        raise IphoneError(
            errors.BAD_INPUT,
            f"The name is {len(name)} characters; keep it to {MAX_NAME}.",
            "Use a shorter name.",
        )
    # Control, surrogate, private-use and invisible format characters, and line breaks.
    # The only format characters allowed are the ones emoji need: the zero-width joiner
    # (family and profession emoji) and tag characters (subdivision flags). Bidi
    # controls and zero-width spaces are refused: they make the name the user approves
    # look different from what is stored.
    if any(_bad_name_char(c) for c in name):
        raise IphoneError(
            errors.BAD_INPUT,
            "The name contains control or invisible characters, or a line break.",
            "Use a name on one line, with visible characters only.",
        )
    if all(unicodedata.category(c)[0] in "MZC" for c in name):
        raise IphoneError(errors.BAD_INPUT, "The new name has nothing visible.", "Give a name.")
    return name


def _bad_name_char(c: str) -> bool:
    cat = unicodedata.category(c)
    if cat == "Cf":
        return not (c == "\u200d" or 0xE0020 <= ord(c) <= 0xE007F)
    return cat in ("Cc", "Cs", "Co", "Zl", "Zp")


def check_supported(value: str, supported: list[str], what: str, cmd: str) -> None:
    if value in supported:
        return
    close = difflib.get_close_matches(value, supported, n=5, cutoff=0.5)
    hint = f" Close matches: {', '.join(close)}." if close else ""
    raise IphoneError(
        errors.UNSUPPORTED_VALUE,
        f"{value!r} is not a {what} this phone supports.{hint}",
        f"Pick one from `device settings --list {cmd}s`. Nothing was changed.",
    )


def _set(s, st: Setting, value: str) -> None:
    if st.switch:
        s.set_switch(st.key, value == st.switch[1])
    elif st.key == "DeviceName":
        s.set_device_name(value)
    else:
        s.set_international(st.key, value)


def change(args, ctx, command: str) -> dict[str, Any]:
    st = SETTINGS[command]
    key, label, field = st.key, st.label, st.field
    s = ctx.session()
    udid = s.ref.udid
    target = f"setting:{key}"
    with actions.refusals_discard(udid, target, args.confirm):
        cur = read_settings(s)
        old = cur[field]
        if command == "rename":
            new = check_name(args.value)
        elif st.switch:
            new = args.value  # argparse allows only the two values
        else:
            new = args.value.strip()
            assert st.supported is not None
            check_supported(new, cur[st.supported], label, command)
    preview_cmd = command_line(command, new)
    if new == old:
        actions.discard(udid, target, args.confirm)
        return {
            "written": False,
            "unchanged": True,
            "field": field,
            "value": old,
            "note": f'The {label} is already "{old}"; nothing to do.',
        }
    fingerprint = confirm.setting_fingerprint(key, old, new)
    if args.confirm is None:
        token, expires = actions.issue(udid, target, fingerprint)
        return {
            "written": False,
            "field": field,
            "from": old,
            "to": new,
            "phone": s.ref.name,
            "effect": _effect(label, old, new),
            "token": token,
            "expires": expires,
            "next": f"Show the user this change. Only after they say yes, run "
            f"`{command_line(command, new, token)}`.",
        }
    actions.consume(udid, target, args.confirm, fingerprint, preview_cmd)
    entry = {"op": command, "transport": s.transport, "field": field, "from": old, "to": new}
    with actions.logged_write(udid, entry, f"Changing the {label}", "device settings"):
        _set(s, st, new)
    undo = command_line(command, old) if old else None
    try:
        now = read_settings(s)[field]
    except IphoneError as e:
        out = {
            "written": True,
            "verified": None,
            "field": field,
            "from": old,
            "to": new,
            "undo": undo,
            "note": "The change was sent but could not be read back. Do "
            "not send it again; run `device settings` to check.",
        }
        actions.try_log(udid, {**entry, "status": "unverified", "error": e.code}, out)
        return out
    ok = now == new
    out: dict[str, Any] = {
        "written": True,
        "verified": ok,
        "field": field,
        "from": old,
        "to": new,
        "read_back": now,
        "undo": undo,
    }
    if not ok:
        out["note"] = (
            f'The phone reports "{now}" after the change. Do not retry; tell the '
            "user what it shows."
        )
    elif command != "rename":
        out["note"] = SHOWS_AT_ONCE_NOTE.format(label=f"{label} setting" if st.switch else label)
    status = "verified" if ok else "differs"
    actions.try_log(udid, {**entry, "status": status, "read_back": now}, out)
    return out


def command_line(command: str, value: Any, token: str | None = None) -> str:
    """The CLI command that sets ``value``; a value starting with '-' goes after ``--``
    so it is not read as an option."""
    confirm_part = f" --confirm {token}" if token else ""
    if str(value).startswith("-"):
        return f"device {command}{confirm_part} -- {shlex.quote(str(value))}"
    return f"device {command} {shlex.quote(str(value))}{confirm_part}"


def cmd_rename(args, ctx) -> dict[str, Any]:
    return change(args, ctx, "rename")


def cmd_language(args, ctx) -> dict[str, Any]:
    return change(args, ctx, "language")


def cmd_locale(args, ctx) -> dict[str, Any]:
    return change(args, ctx, "locale")


def cmd_clock(args, ctx) -> dict[str, Any]:
    return change(args, ctx, "clock")


def cmd_assistive_touch(args, ctx) -> dict[str, Any]:
    return change(args, ctx, "assistive-touch")
