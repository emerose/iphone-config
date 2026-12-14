"""``apps unused`` and ``apps uninstall``: find apps the user no longer opens, and remove
one after review.

``apps unused`` is read-only. It joins the app inventory, the apps' sizes and Screen
Time usage. A candidate is a visible user app (not an App Clip) with no launch and no
foreground time in the window. When usage is unavailable it says why and lists the
largest apps instead, so the agent can still help without guessing at usage.

``apps uninstall`` is one of the one-shot writes (see ``actions.py`` for the shared order).
It deletes the app and its documents and data; there is no undo. Only ``User`` apps
(App Store, TestFlight, enterprise) can be removed; Apple's built-in apps are refused
(the phone does not say which of them are removable). One app per call: a list the
user approved is removed one call at a time, each with its own token.

Before the write, the Home Screen is saved as a snapshot so that, after a reinstall,
``layout restore`` can put the icon back where it was.
"""

from __future__ import annotations

import contextlib
import shlex
from typing import Any

from iphonectl import actions, apps, confirm, errors, layout_cmds, store, usage
from iphonectl.errors import IphoneError

DEFAULT_TOP = 40

UNUSED_CAVEATS = [
    "A launch is the app coming to the foreground. Apps used only through widgets, "
    "share sheets, keyboards, Siri, CarPlay, notifications or a Watch count as unused.",
    "Screen Time sync from the phone can lag by hours; usage from today may be missing.",
]


# --------------------------------------------------------------------------- unused


def unused_report(
    inv: list[dict[str, Any]], sizes: dict[str, Any], result: dict[str, Any], days: int, top: int
) -> dict[str, Any]:
    user = [a for a in inv if a["type"] == "user" and not a["hidden"] and not a["app_clip"]]
    apps.add_sizes(user, sizes)
    if not result["available"]:
        return {
            "available": False,
            "reason": result["reason"],
            "largest": apps.by_size(user)[:top],
            "note": "No usage data, so nothing can be called unused. The largest apps are "
            "listed instead; ask the user which they no longer need.",
        }
    used = result["usage"]
    # Unused: no launch and no foreground time in the window. An app already open when
    # the window starts has minutes but no launch; it was used.
    candidates = [
        a
        for a in user
        if not used.get(a["id"], {}).get("launches", 0)
        and not used.get(a["id"], {}).get("minutes", 0)
    ]
    candidates = apps.by_size(candidates)
    warnings = list(result["warnings"]) + UNUSED_CAVEATS
    coverage = result.get("coverage_days")
    if coverage is None:
        warnings.append(
            "This usage source does not say how far back it goes; an app last used before "
            "its oldest record also counts as unused."
        )
    elif coverage < days - 0.5:
        warnings.append(
            f"Usage only covers the last {coverage:g} days, not {days}: an app last used "
            "before that counts as unused. Say so when listing them."
        )
    return {
        "available": True,
        "source": result["source"],
        "days": days,
        "coverage_days": coverage,
        "count": len(candidates),
        "total_mb": round(sum(a["total_mb"] or 0 for a in candidates), 1),
        "candidates": candidates[:top],
        "shown": min(top, len(candidates)),
        "user_apps": len(user),
        "warnings": warnings,
    }


def cmd_unused(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    icon_state = s.icon_state()
    inv = apps.inventory(s.apps(), icon_state)
    sizes = s.app_sizes()
    hint, warning = usage.device_hint(ctx)
    result = usage.get_usage(args.days, hint)
    if result["available"]:
        result["warnings"] = usage.warnings_with(result, warning)
    return unused_report(inv, sizes, result, args.days, args.top)


# --------------------------------------------------------------------------- uninstall


def _target(s, app_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The app's inventory record (with sizes) and its raw info; refuses what it must."""
    raw_apps = s.apps()
    info = raw_apps.get(app_id)
    if info is None:
        raise IphoneError(
            errors.NOT_FOUND,
            f"No app with bundle id {app_id!r} is installed on this phone.",
            "Run `apps list` and use the app's `id` exactly.",
        )
    rec = apps.inventory({app_id: info})[0]
    if info.get("ApplicationType") != "User" or rec["hidden"]:
        raise IphoneError(
            errors.NOT_REMOVABLE,
            f"{rec['name']} ({app_id}) is a built-in Apple app; the helpers only remove apps "
            "the user installed.",
            "If it is one of Apple's removable apps, the user can delete it on the phone: "
            "touch and hold its icon, then Remove App. Nothing was changed.",
        )
    apps.add_sizes([rec], s.app_sizes())
    rec["version"] = info.get("CFBundleShortVersionString") or ""
    # The bundle's container path changes on a reinstall, so a token for the old copy
    # does not match a reinstalled one.
    rec["install_path"] = info.get("Path") or ""
    return rec, info


def _fingerprint(rec: dict[str, Any]) -> str:
    return confirm.uninstall_fingerprint(
        rec["id"], rec["version"], rec["offloaded"], rec.get("install_path", "")
    )


def cmd_remove(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    udid = s.ref.udid
    preview_cmd = f"apps uninstall {shlex.quote(args.app)}"
    key = f"uninstall:{args.app}"
    with actions.refusals_discard(udid, key, args.confirm):
        rec, _ = _target(s, args.app)
    icon_state = s.icon_state()
    rec["on_home_screen"] = args.app in apps.home_screen_ids(icon_state)
    summary = {
        k: rec[k]
        for k in (
            "id",
            "name",
            "version",
            "category",
            "offloaded",
            "app_mb",
            "data_mb",
            "total_mb",
            "on_home_screen",
        )
    }
    if args.confirm is None:
        token, expires = actions.issue(udid, key, _fingerprint(rec))
        return {
            "written": False,
            "app": summary,
            "phone": s.ref.name,
            "effect": f"Deletes {rec['name']} and its documents and data"
            + (f" ({rec['data_mb']:g} MB)" if rec["data_mb"] else "")
            + " from the phone. This cannot be undone: the app can be reinstalled from the "
            "App Store, but its data comes back only from iCloud or a backup.",
            "token": token,
            "expires": expires,
            "next": f"Show the user this app and what is deleted. Only after they say yes, run "
            f"`{preview_cmd} --confirm {token}`.",
        }

    # Save the Home Screen first, so the icon's place can be restored after a reinstall.
    # This comes before the token is used: a phone or store error here leaves the token
    # valid, since nothing was changed.
    try:
        lay, _, _, _ = layout_cmds.snapshot_state(s, icon_state)
        snap_id = lay["snapshot"]
        store.load_snapshot(snap_id, udid)
    except OSError as e:
        raise IphoneError(
            errors.SNAPSHOT_FAILED,
            f"Could not save the Home Screen before removing the app: {e}",
            "Check that the store directory is writable (see `layout snapshots`). Nothing "
            "was changed; the confirm token is still valid.",
        ) from e
    actions.consume(udid, key, args.confirm, _fingerprint(rec), preview_cmd)
    entry = {
        "op": "uninstall",
        "transport": s.transport,
        "app": args.app,
        "name": rec["name"],
        "version": rec["version"],
        "data_mb": rec["data_mb"],
        "layout_snapshot": snap_id,
    }
    with actions.logged_write(udid, entry, f"Removing {rec['name']}", "apps list"):
        s.uninstall_app(args.app)
    try:
        still = args.app in s.apps()
    except IphoneError as e:
        unverified = {
            "written": True,
            "verified": None,
            "app": summary,
            "layout_snapshot": snap_id,
            "note": "The removal was sent, but the app list could not be read back to check "
            f"it. Do not run it again; run `apps list` to see whether {rec['name']} is gone.",
        }
        actions.try_log(udid, {**entry, "status": "unverified", "error": e.code}, unverified)
        return unverified
    status = "differs" if still else "verified"
    out: dict[str, Any] = {
        "written": True,
        "verified": not still,
        "app": summary,
        "layout_snapshot": snap_id,
    }
    actions.try_log(udid, {**entry, "status": status}, out)
    if still:
        out["note"] = (
            f"The phone accepted the request but still lists {rec['name']}. Do not retry; "
            "tell the user and suggest removing it on the phone."
        )
    else:
        # Snapshot the Home Screen as it is now, so the latest snapshot (and a draft-less
        # `layout preview`) no longer shows the removed app.
        with contextlib.suppress(IphoneError, OSError):
            layout_cmds.snapshot_state(s, s.icon_state())
        out["note"] = (
            f"{rec['name']} and its data were removed. If the user reinstalls it from the App "
            f"Store, `layout restore {snap_id}` (shown first, then confirmed) puts its icon "
            "back where it was."
        )
    return out
