# Raw icon state format

Reference for the raw Home Screen state that SpringBoard returns and accepts, as the helpers read and write it on iOS 27 through `pymobiledevice3` 11.70.0. `layout.py` converts it to the simplified layout described in [SPEC.md](SPEC.md). Examples use Apple bundle ids or placeholders such as `com.example.app`; the synthetic fixture (`tools/make_fixture.py`) follows the same shapes. Real dumps stay in `private/`.

Library calls: `SpringBoardServicesService.get_icon_state(format_version=...)`, `set_icon_state(...)`, `get_homescreen_icon_metrics()`, and `InstallationProxyService.browse(...)` for the app list.

## formatVersion 1 versus 2

`get_icon_state` takes a format version. The two give the same top-level shape (a list whose element 0 is the Dock and elements 1.. are pages) but differ inside.

**Format 2 (used).** Each Dock or page list is a flat list of item dicts in reading order. Folders and widgets are present with their full content.

**Format 1 (not used).** Each Dock or page list is a list of rows; each row is a list of `homeScreenIconColumns` cells. A cell is one list element, not one grid cell, so a page whose widgets cover most of the grid has few rows. Every folder, widget and widget stack is replaced by a single `False` cell in the position it holds in format 2. Apps and web clips are the same dicts as in format 2.

Format 1 loses folders and widgets entirely, and a write in format 1 would drop them. The code reads and writes format 2 only.

## Top-level structure (format 2)

```
[
  [item, item, item, item],          # 0: Dock
  [item, ...],                       # 1: first Home Screen page
  ...
  [item, ...]                        # last page
]
```

- Element 0 is always the Dock. Elements 1.. are Home Screen pages in order.
- A page list holds top-level items only, in reading order (left to right, top to bottom). There are no row lists and no empty-slot markers.
- A widget is one list element but covers its full footprint on the grid. For example, on a 4x6 grid a page of three small widgets, one medium widget and four apps has 8 elements and fills all 24 cells (3x4 + 8 + 4).
- Pages are bare lists: no key marks a page as hidden, the Today view or the App Library. See "Hidden pages" below.

## Item types and their keys

The classifier, in order: `listType == "folder"` is a folder; `iconType == "custom"` with `elements` is a widget stack, without it a widget; `webClipURL` present is a web clip; `bundleIdentifier` present is an app; exactly `{displayIdentifier, displayName}` is an offloaded app. Anything else is unknown and is carried opaquely.

### App

```
{"displayIdentifier": "com.apple.mobilesafari",
 "displayName": "Safari",
 "bundleIdentifier": "com.apple.mobilesafari",
 "bundleVersion": "<build string>",
 "iconModDate": <datetime>}
```

`displayIdentifier` equals `bundleIdentifier` for installed apps. `iconModDate` is a plist date; a round trip must keep it a `datetime`, not a string.

### Offloaded app

```
{"displayIdentifier": "com.example.app", "displayName": "Example"}
```

An app that has been offloaded (removed, data kept, icon stays with a cloud badge). It has no `bundleIdentifier`, `bundleVersion` or `iconModDate`. Its id is `displayIdentifier`, which is the bundle id. It sits on the Home Screen like any other app and may be in a folder.

Installation proxy does not list offloaded apps by default. Browsing with `{"ApplicationType": "Any", "ShowPlaceholders": True}` returns them with `IsDemotedApp: True` and `IsPlaceholder: True`. That browse result covers every app id in icon state.

### Folder

```
{"listType": "folder",
 "displayName": "Utilities",
 "iconLists": [[item, ...], [item, ...]]}
```

- `iconLists` is a list of folder pages, each a flat list of items. Folder page size is `homeScreenIconFolderColumns` x `homeScreenIconFolderRows`; the page limit is `homeScreenIconFolderMaxPages`.
- Folders hold apps and offloaded apps. A folder has no id key; the name is its only label and is not unique, so code never identifies a folder by its name.

### Widget

```
{"iconType": "custom",
 "elementType": "widget",
 "gridSize": "small",
 "widgetIdentifier": "<widget kind id>",
 "bundleIdentifier": "<widget extension bundle id>",
 "containerBundleIdentifier": "<host app bundle id>",
 "displayIdentifier": "<UUID>",
 "allowsSuggestions": true,
 "allowsExternalSuggestions": true,
 "iconLists": []}
```

- `bundleIdentifier` is the widget extension (for example `com.example.app.widgets`) and differs from `containerBundleIdentifier`, the app that ships it. The container gives the human label and icon.
- `displayIdentifier` is a per-instance UUID, not a bundle id.
- `iconLists` is always an empty list and must be kept.

### Widget stack

```
{"iconType": "custom",
 "gridSize": "small",
 "elements": [
   {"elementType": "widget", "widgetIdentifier": "...", "bundleIdentifier": "...",
    "containerBundleIdentifier": "...", "uniqueIdentifier": "<UUID>"},
   ...
 ],
 "userSelectedElementIdentifier": "<UUID of one element>",
 "displayIdentifier": "<UUID>",
 "allowsSuggestions": true,
 "allowsExternalSuggestions": false,
 "iconLists": []}
```

A stack has no top-level `elementType`, `widgetIdentifier` or `bundleIdentifier`. `userSelectedElementIdentifier` matches one element's `uniqueIdentifier`. Smart Stack suggestion flags are per stack.

### Web clip

```
{"displayIdentifier": "<32 hex chars>",
 "displayName": "Example",
 "iconModDate": <datetime>,
 "webClipURL": "https://example.com/"}
```

No bundle id. The URL is personal data: it never goes in a fixture, a log or the simplified layout.

### gridSize values

| `gridSize` | Footprint (cols x rows) | Notes |
| --- | --- | --- |
| `small` | 2 x 2 | |
| `medium` | 4 x 2 | |
| `large` | 4 x 4 | not seen on a phone; in the synthetic fixture |
| `extraLarge` | 4 x 6 | not seen; mapped by analogy, iPad-oriented |

A widget-like item with a `gridSize` not in this table fails the draft check rather than being placed.

## App Library-only apps

No service exposes the App Library: there is no list or key for it in icon state. An app that is installed but kept only in the App Library is simply absent from icon state.

Comparing the browse result with icon state finds them: user apps (installed or offloaded) that appear nowhere in icon state are App Library-only. System apps absent from icon state are mostly view services and other non-launchable bundles (for example `com.apple.AccessorySetupUI`), so this comparison does not tell which visible Apple apps are App Library-only.

App Library-only apps are reported by `apps list` (`app_library_only`) but are not layout items, and layout conservation covers only items present in icon state. iOS may place one of them in a Home Screen cell a write frees; see SPEC, "Known behaviour". Writing a state that leaves an installed app out makes it App Library-only: a restore did this to an app iOS had placed. A draft's `app_library` list uses the same mechanism.

## Hidden pages

Seen on the spare (iOS 27): icon state includes hidden pages, in place and unmarked. Hiding a page left the icon state byte-identical, so the hidden flag lives outside it and the helpers cannot tell which pages are hidden. Setting icon state (here, an apply that swapped two apps on another page) shows every hidden page again. The previews and write results of `layout apply` and `layout restore` carry `hidden_pages` saying so.

## Metrics

`get_homescreen_icon_metrics()` returns the keys below. The values shown are the synthetic fixture's.

| Key | Fixture value | Use |
| --- | --- | --- |
| `homeScreenIconColumns` | 4 | page grid width |
| `homeScreenIconRows` | 6 | page grid height |
| `homeScreenIconDockMaxCount` | 4 | Dock limit |
| `homeScreenIconFolderColumns` | 3 | folder page width |
| `homeScreenIconFolderRows` | 3 | folder page height |
| `homeScreenIconMaxPages` | 15 | page limit |
| `homeScreenIconFolderMaxPages` | 15 | folder page limit |
| `homeScreenIconWidth`, `homeScreenIconHeight` | 64.0 | icon points, preview only |
| `homeScreenWidth`, `homeScreenHeight` | 400.0, 860.0 | screen points, preview only |

Grid sizes always come from these values, never from constants.

## App categories

Categories come from installation proxy, not SpringBoard. `browse` with the `iTunesMetadata` attribute (via `ReturnAttributes`) returns a binary plist blob per app. Decoded, it has `genre`, `genreId`, `subgenres`, `itemName`, `artistName`, `kind` and purchase details. `device.py` keeps only the catalogue keys and drops purchase and account data. Most user apps carry a `genre`; system apps do not, so Apple apps need a fallback category.

## Not seen on a phone

- `large` and `extraLarge` widgets, web clips inside folders, folders in the Dock, and unknown item types. The classifier handles them, and the round-trip tests use synthetic cases.
