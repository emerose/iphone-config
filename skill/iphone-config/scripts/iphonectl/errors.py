"""Error type carrying the JSON error contract: code, message, fix."""

from __future__ import annotations

import os

# The fix every INTERNAL error from an unexpected exception carries.
BUG_FIX = "This is a bug in iphonectl; report it."


class IphoneError(Exception):
    """An error the agent can relay: a stable ``code``, a ``message`` and a ``fix``.

    ``fix`` is required and must not be empty (``tests/test_core.py`` checks every
    call; ``cli.main`` fills in ``BUG_FIX`` if one slips through)."""

    def __init__(self, code: str, message: str, fix: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "fix": self.fix}


def internal(e: BaseException, show_text: bool = True) -> IphoneError:
    """INTERNAL for an exception nothing maps: its type, where it was raised (the
    innermost file:line) and, when ``show_text``, its text.

    Commands that handle a secret (``profiles wifi`` and the profile it sends) pass
    ``show_text=False``: an unexpected exception's text can carry data it was handed (a
    password's bytes in a UnicodeDecodeError, say)."""
    where = ""
    tb = e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is not None:
        code = tb.tb_frame.f_code
        where = f" at {os.path.basename(code.co_filename)}:{tb.tb_lineno} in {code.co_name}"
    text = str(e).strip().rstrip(".") if show_text else ""
    detail = f": {text[:300]}" if text else ""
    return IphoneError(INTERNAL, f"Unexpected {type(e).__name__}{where}{detail}.", BUG_FIX)


# Stable error codes. troubleshooting.md documents each one.
NOT_MACOS = "NOT_MACOS"
LIBRARY_MISSING = "LIBRARY_MISSING"
USBMUXD_UNAVAILABLE = "USBMUXD_UNAVAILABLE"
NO_DEVICE = "NO_DEVICE"
MULTIPLE_DEVICES = "MULTIPLE_DEVICES"
DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
NOT_TRUSTED = "NOT_TRUSTED"
PAIRING_PENDING = "PAIRING_PENDING"
PAIRING_DENIED = "PAIRING_DENIED"
LOCKED = "LOCKED"
NOT_IPHONE = "NOT_IPHONE"
CONNECTION_FAILED = "CONNECTION_FAILED"
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
BAD_INPUT = "BAD_INPUT"
NOT_FOUND = "NOT_FOUND"
# Home Screen writes.
INVALID_DRAFT = "INVALID_DRAFT"
STALE_DRAFT = "STALE_DRAFT"
PHONE_CHANGED = "PHONE_CHANGED"
WRONG_DEVICE = "WRONG_DEVICE"
CONFIRM_REQUIRED = "CONFIRM_REQUIRED"
CONFIRM_MISMATCH = "CONFIRM_MISMATCH"
SNAPSHOT_FAILED = "SNAPSHOT_FAILED"
WRITE_FAILED = "WRITE_FAILED"
# Apps and device settings.
NOT_REMOVABLE = "NOT_REMOVABLE"
UNSUPPORTED_VALUE = "UNSUPPORTED_VALUE"
TOKEN_EXPIRED = "TOKEN_EXPIRED"
STORE_UNWRITABLE = "STORE_UNWRITABLE"
# Profiles, backup, files and logs.
PASSWORD_REQUIRED = "PASSWORD_REQUIRED"  # Wi-Fi confirm with no terminal and no keychain option
USB_REQUIRED = "USB_REQUIRED"  # a command that needs the cable was run over Wi-Fi
NO_SPACE = "NO_SPACE"  # the Mac has too little free space for a backup
TOO_LARGE = "TOO_LARGE"  # a pull is over --max-mb
PHONE_REFUSED = "PHONE_REFUSED"  # the phone refused a request (a profile, a restriction)
INTERNAL = "INTERNAL"  # an unexpected exception: a bug
INTERRUPTED = "INTERRUPTED"  # Ctrl-C (KeyboardInterrupt) stopped the command
