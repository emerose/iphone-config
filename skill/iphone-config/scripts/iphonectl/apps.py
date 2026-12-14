"""``apps list``: the installed-app inventory with names, categories and placement.

Input is ``Session.apps()`` (bundle id -> slim attribute dict) and, optionally, the
raw ``icon_state`` list. Rules, chosen from a real iOS 27 dump:

- **type**: ``ApplicationType == "User"`` is ``user``; anything else is ``system``.
- **name**: ``CFBundleDisplayName``, else ``CFBundleName``, else the bundle id.
- **category**: the App Store genre in ``iTunesMetadata.genre``. Apple's built-in
  apps carry no metadata, so a short table maps the visible ``com.apple`` apps to
  the App Store genre they would have. Anything else is ``null``.
- **offloaded**: ``IsDemotedApp`` or ``IsPlaceholder``. Offloaded apps keep their
  Home Screen icon and App Library entry.
- **app_clip**: ``IsAppClip``.
- **tags**: ``SBAppTags``, SpringBoard's tags for the app, sorted; ``[]`` when it has none.
- **hidden**: not something the user can see or launch. True when ``SBAppTags``
  contains ``hidden`` (many system view services and daemons carry it), when
  ``ApplicationType`` is neither ``User`` nor ``System`` (for example ``Hidden`` or
  ``Internal``), or when the id is in ``NOT_LAUNCHABLE``: system entries with no
  ``hidden`` tag that still never appear on the Home Screen or in the App Library.
- **on_home_screen**: when ``icon_state`` is given, whether the app's id appears in
  the Dock, on a page or inside a folder. An item's id is ``bundleIdentifier``, else
  ``displayIdentifier`` (offloaded apps have only the latter). Widgets, stacks and
  web clips are not apps. ``null`` when no ``icon_state`` is given.

- **size** (``--sizes``): ``app_mb`` (the app itself) and ``data_mb`` (its documents
  and data) from installation_proxy, for user apps; ``null`` for system apps, which the
  phone does not size, and for any size it did not report.

``cmd_list`` omits hidden entries unless ``--all`` is passed. ``app_library_only``
counts visible apps, offloaded ones included, that are not on the Home Screen. With
``--sizes`` the list is sorted largest first (app plus data).
"""

from __future__ import annotations

from typing import Any

# Visible system entries that never show up on the Home Screen or in the App Library.
NOT_LAUNCHABLE = frozenset(
    {
        "com.apple.FTMInternal",  # Field Test, opened from a dialer code
        "com.apple.PreviewShell",  # Xcode Previews host, run from Xcode
        "com.apple.Posters.ImagePlaygroundPosterApp",  # wallpaper host, not the app
        "com.apple.appleseed.FeedbackAssistant",  # Feedback; not in search on release iOS
        "com.apple.sidecar",  # Continuity service
        "com.apple.webapp",  # host process for web clips
    }
)

# App Store genres for Apple's own apps, which ship without iTunesMetadata.
APPLE_CATEGORIES = {
    "com.apple.AppStore": "Utilities",
    "com.apple.Bridge": "Utilities",
    "com.apple.DocumentsApp": "Productivity",
    "com.apple.Fitness": "Health & Fitness",
    "com.apple.GenerativePlaygroundApp": "Graphics & Design",
    "com.apple.Health": "Health & Fitness",
    "com.apple.Home": "Lifestyle",
    "com.apple.Magnifier": "Utilities",
    "com.apple.Maps": "Navigation",
    "com.apple.MobileAddressBook": "Productivity",
    "com.apple.MobileSMS": "Social Networking",
    "com.apple.MobileStore": "Music",
    "com.apple.Music": "Music",
    "com.apple.Passbook": "Finance",
    "com.apple.Passwords": "Utilities",
    "com.apple.Posters.ImagePlaygroundPosterApp": "Graphics & Design",
    "com.apple.Preferences": "Utilities",
    "com.apple.Preview": "Productivity",
    "com.apple.PreviewShell": "Developer Tools",
    "com.apple.TVRemoteApp": "Utilities",
    "com.apple.Translate": "Reference",
    "com.apple.VoiceMemos": "Utilities",
    "com.apple.appleseed.FeedbackAssistant": "Developer Tools",
    "com.apple.calculator": "Utilities",
    "com.apple.camera": "Photo & Video",
    "com.apple.compass": "Navigation",
    "com.apple.facetime": "Social Networking",
    "com.apple.findmy": "Navigation",
    "com.apple.games": "Entertainment",
    "com.apple.iBooks": "Books",
    "com.apple.journal": "Lifestyle",
    "com.apple.measure": "Utilities",
    "com.apple.mobilecal": "Productivity",
    "com.apple.mobilemail": "Productivity",
    "com.apple.mobilenotes": "Productivity",
    "com.apple.mobilephone": "Social Networking",
    "com.apple.mobilesafari": "Utilities",
    "com.apple.mobileslideshow": "Photo & Video",
    "com.apple.mobiletimer": "Utilities",
    "com.apple.news": "News",
    "com.apple.podcasts": "Entertainment",
    "com.apple.reminders": "Productivity",
    "com.apple.shortcuts": "Productivity",
    "com.apple.stocks": "Finance",
    "com.apple.tips": "Utilities",
    "com.apple.tv": "Entertainment",
    "com.apple.weather": "Weather",
}


def home_screen_ids(icon_state: list[Any]) -> set[str]:
    """Ids of every app in the Dock, on a page or in a folder of a raw icon state."""
    ids: set[str] = set()

    def walk(items: list[Any]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("listType") == "folder":
                for page in item.get("iconLists") or []:
                    walk(page)
            elif "iconType" in item or "webClipURL" in item:
                continue  # widget, stack or web clip
            else:
                app_id = item.get("bundleIdentifier") or item.get("displayIdentifier")
                if app_id:
                    ids.add(app_id)

    for top in icon_state:
        if isinstance(top, list):
            walk(top)
    return ids


def _is_hidden(app_id: str, info: dict[str, Any]) -> bool:
    if info.get("ApplicationType") not in ("User", "System"):
        return True
    return "hidden" in (info.get("SBAppTags") or []) or app_id in NOT_LAUNCHABLE


def _category(app_id: str, info: dict[str, Any]) -> str | None:
    genre = (info.get("iTunesMetadata") or {}).get("genre")
    return genre or APPLE_CATEGORIES.get(app_id)


def mb(n: Any) -> float | None:
    return round(n / 1e6, 1) if isinstance(n, int) else None


def add_sizes(apps: list[dict[str, Any]], sizes: dict[str, dict[str, Any]]) -> None:
    """Set ``app_mb``, ``data_mb`` and ``total_mb`` on each record (in place)."""
    for a in apps:
        s = sizes.get(a["id"]) or {}
        a["app_mb"], a["data_mb"] = mb(s.get("app")), mb(s.get("data"))
        parts = [x for x in (a["app_mb"], a["data_mb"]) if x is not None]
        a["total_mb"] = round(sum(parts), 1) if parts else None


def by_size(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(apps, key=lambda a: (-(a.get("total_mb") or 0), a["name"].casefold(), a["id"]))


def display_name(info: dict[str, Any], app_id: str) -> str:
    """An app's name as the user sees it: display name, else bundle name, else its id."""
    return info.get("CFBundleDisplayName") or info.get("CFBundleName") or app_id


def inventory(
    session_apps: dict[str, dict[str, Any]], icon_state: list[Any] | None = None
) -> list[dict[str, Any]]:
    """One record per app, sorted by name (case-insensitive), then id."""
    on_home = home_screen_ids(icon_state) if icon_state is not None else None
    out = []
    for app_id, info in session_apps.items():
        out.append(
            {
                "id": app_id,
                "name": display_name(info, app_id),
                "type": "user" if info.get("ApplicationType") == "User" else "system",
                "category": _category(app_id, info),
                "offloaded": bool(info.get("IsDemotedApp") or info.get("IsPlaceholder")),
                "app_clip": bool(info.get("IsAppClip")),
                "hidden": _is_hidden(app_id, info),
                "tags": sorted(str(t) for t in (info.get("SBAppTags") or [])),
                "on_home_screen": None if on_home is None else app_id in on_home,
            }
        )
    out.sort(key=lambda a: (a["name"].casefold(), a["id"]))
    return out


def cmd_list(args, ctx) -> dict[str, Any]:
    session = ctx.session()
    # Read icon_state first: it opens the lockdown connection outside a coroutine,
    # which RealSession.apps() cannot do on its own (see device.py).
    icon_state = session.icon_state()
    apps = inventory(session.apps(), icon_state)
    visible = [a for a in apps if not a["hidden"]]
    shown = apps if getattr(args, "all", False) else visible
    sized = bool(getattr(args, "sizes", False))
    if sized:
        add_sizes(shown, session.app_sizes())
        shown = by_size(shown)
    return {
        "count": len(shown),
        "counts": {
            "user": sum(a["type"] == "user" for a in shown),
            "system": sum(a["type"] == "system" for a in shown),
            "offloaded": sum(a["offloaded"] for a in shown),
            "app_library_only": sum(a["on_home_screen"] is False for a in visible),
        },
        "apps": shown,
        **(
            {
                "total_user_mb": round(
                    sum(a["total_mb"] or 0 for a in shown if a["type"] == "user"), 1
                )
            }
            if sized
            else {}
        ),
    }
