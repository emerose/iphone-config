"""``device restart``: restart the phone after a preview and a yes.

Nothing about the phone changes between preview and yes, so the confirm token is a
one-time token like every one-shot token (``actions.issue``). The
restart cannot be read back: the result is ``sent``. After a restart the phone is locked; USB
access works again once the user unlocks it with the passcode.

Shut down and sleep are not offered: shutting down leaves the user without a way to
turn the phone back on from the Mac.
"""

from __future__ import annotations

from typing import Any

from iphonectl import actions, confirm

KEY = "restart"


def cmd_restart(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    udid = s.ref.udid
    if args.confirm is None:
        token, expires = actions.issue(udid, KEY, confirm.RESTART_FINGERPRINT)
        return {
            "written": False,
            "phone": s.ref.name,
            "effect": "Restarts the phone. It goes dark for about a minute and comes back "
            "locked: the user must enter the passcode (Face ID does not work until then), "
            "and the helpers cannot reach it before that. Unsaved work in open apps may be "
            "lost.",
            "token": token,
            "expires": expires,
            "next": "Tell the user this. Only after they say yes, run "
            f"`device restart --confirm {token}` (within 30 minutes).",
        }
    actions.consume(udid, KEY, args.confirm, confirm.RESTART_FINGERPRINT, "device restart")
    entry = {"op": "restart", "transport": s.transport}
    with actions.logged_write(udid, entry, "The restart request", "doctor"):
        s.restart()
    out = {
        "written": True,
        "verified": None,
        "status": "sent",
        "note": "The phone is restarting. Ask the user to unlock it with the passcode when it "
        "comes back, then run `doctor` before anything else.",
    }
    if s.transport == "Network":
        out["note"] += (
            " Over Wi-Fi it may not reappear until it is unlocked, and can take a minute or "
            "more; once the user says it is back, run `doctor` with the same --udid "
            "--allow-wifi, or connect the cable."
        )
    actions.try_log(udid, {**entry, "status": "sent"}, out)
    return out
