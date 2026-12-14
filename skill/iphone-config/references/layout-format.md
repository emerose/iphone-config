# Layout format

`layout read` turns the phone's raw icon state into a small JSON layout you can edit.
This file describes that layout, how to edit it (by hand or with `layout edit`), and
what `layout check` and `layout validate` enforce.
`layout read` returns it as `data.layout` (large; see SKILL.md) and `--out FILE` also
writes it to FILE, creating the folder. The untouched copy is at `data.layout_path`.
The raw state and the data needed to rebuild it stay in the snapshot; you never see or
edit them.

## Shape

```json
{
  "version": 1,
  "snapshot": "20261206T181447Z-1b6fc1d4",
  "device": {
    "udid": "...", "name": "...", "ios": "27.0", "build": "...",
    "grid": {"cols": 4, "rows": 6, "dock": 4,
             "folder_cols": 3, "folder_rows": 3, "max_pages": 15,
             "folder_max_pages": 15}
  },
  "dock": ["com.apple.mobilephone", "com.apple.mobilesafari"],
  "pages": [
    [
      {"opaque": "w1", "kind": "widget", "label": "Weather", "size": "2x2"},
      "com.apple.MobileSMS",
      {"folder": "Travel", "pages": [["com.example.app001", "com.example.app002"]]}
    ],
    ["com.apple.camera", {"opaque": "c1", "kind": "webclip", "label": "Clip 1"}]
  ]
}
```

| Key | Meaning |
| --- | --- |
| `version` | Layout format version, `1`. |
| `snapshot` | Id of the snapshot this layout came from. Keep it unchanged in drafts. |
| `device.grid` | Sizes from the phone's own metrics. Never change them; never assume 4x6. |
| `dock` | Dock items, left to right. |
| `pages` | Home Screen pages in order. Each page lists items in reading order: left to right, top to bottom. There are no empty-slot markers. |
| `app_library` | Optional. Apps to send to the App Library: off the Home Screen, still installed, found in the App Library and search. Only apps from the snapshot, and only ones the user asked to remove from the Home Screen. |
| `device.screen` | The Home Screen's size and icon size in points, for the preview. |

`grid` keys: `cols` x `rows` is a page; `dock` is the Dock limit; `folder_cols` x
`folder_rows` is a folder page; `max_pages` is the page limit; `folder_max_pages` the folder page limit.

## Items

An item is one of three things.

**App: a bare string.** The bundle id, for example `"com.apple.mobilesafari"`.
Offloaded apps (cloud badge) are apps like any other. A bare string is always an app
id, never anything else. Names come from `apps list` (`id` to `name`).

**Folder: `{"folder": name, "pages": [[item, ...], ...]}`.** `pages` is the folder's
own pages, each a list of apps in reading order. Folder names are not unique: two
folders can share a name. Identify a folder by its position (page and place), not by
its name alone.

**Opaque item: `{"opaque": id, "kind": ..., "label": ..., "size": ...}`.**

| `kind` | Id prefix | What it is | `size` |
| --- | --- | --- | --- |
| `widget` | `w` | A Home Screen widget | yes |
| `stack` | `s` | A widget stack (Smart Stack) | yes |
| `webclip` | `c` | A web clip (website bookmark icon) | no |
| `unknown` | `u` | Anything unrecognised, including a folder nested in a folder | no |

Ids are numbered per snapshot in reading order: Dock, then pages, descending into
folders (`w1`, `w2`, `s1`, `c1`). `label` is for humans only: the widget's host app,
`Stack: <apps>` for a stack, the web clip's title.

Widget sizes, as `cols x rows` cells:

| Raw size | `size` |
| --- | --- |
| small | `2x2` |
| medium | `4x2` |
| large | `4x4` |
| extra large | `4x6` |

## Editing rules

1. Start every draft from `layout read --out <draft file>`. Keep `version`, `snapshot`
   and `device` as they are.
2. Move items only. Do not add, remove, duplicate or rename apps or opaque items. Every
   app and opaque item in the snapshot must appear exactly once, or, for an app the
   user wants off the Home Screen, once in `app_library` (use `to-library`).
3. Move an opaque item as the whole object, unchanged. Never edit its fields, never
   create one, never write its id as a bare string (`"w1"` is read as an app id).
4. You may create a folder, rename a folder, empty a folder by moving its apps out and
   deleting the folder object, and reorder pages. A new folder needs a string name and
   at least one app. Two-app minimum is how iOS creates folders by hand; prefer it.
5. No folder inside a folder. No widget or stack inside a folder or in the Dock. Web
   clips may go in folders.
6. Empty pages: delete them rather than leaving `[]`.
7. Write the result as valid JSON. Edit with a short script over the JSON file when the
   change is large; never with device code.
8. Run `layout validate` after each round of edits.

Page capacity counts cells: an app, folder or web clip takes 1 cell; a widget or stack
takes its footprint (`2x2` is 4 cells). iOS places widgets on a grid, so a page that
fits by cell count can still leave gaps. Keep widgets at the top of a page, and wide
(`4x2`, `4x4`) widgets on whole rows. `layout preview` packs items the way the phone
does, roughly, and warns when a page does not fit.

## `layout edit`

`scripts/iphone layout edit DRAFT OP ARGS...` applies one op to the draft file in place.
It returns `data.changed` (what moved, and any pages or folders the clean-up removed)
and `data.check` (the `layout check` verdict for the new draft). On a bad op or
argument it returns `BAD_INPUT` and leaves the file unchanged.

| Op | Arguments |
| --- | --- |
| `move` | `ITEM TO [--index K]` |
| `swap` | `A B` (two items trade places) |
| `create-folder` | `NAME ITEM... [--at LOC] [--index K]` (default place: where the first item was; after its folder if it was in one) |
| `rename-folder` | `FOLDER NAME` |
| `dissolve-folder` | `FOLDER` (its apps take its place, in folder order) |
| `set-dock` | `ITEM...` (the new Dock, in order; displaced Dock items go to the front of page 1) |
| `sort` | `LOC [--by name\|id] [--desc]` (sorts the apps of the Dock, a page or a folder; folders, widgets and web clips stay in front, in their order) |
| `to-library` | `APP...` (send apps to the App Library: they leave the draft's pages and go in `app_library`; apps only) |
| `from-library` | `APP TO [--index K]` (bring an app from the draft's `app_library` back to a location) |

Locations, 1-based:

- `dock`; `page:N` (`page:<last+1>` makes a new page, up to `max_pages`).
- `folder:N.I`: the folder that is item I on page N; `folder:dock.I` for one in the
  Dock. A move target may add `/P` for folder page P. Folders are named by place
  because names repeat.

Items are bundle ids, opaque ids (`w1`, `s1`, `c1`, `u1`), or a `folder:N.I` location
for moving a whole folder. `--index K` is the final position in the target, from 1 to
one past the end; out of range is an error. After each op, empty folder pages, empty
folders and empty pages are removed. Ops refuse a widget in the Dock or a folder, a
folder in a folder and a Dock or page count over the limit, but do not check page
capacity: read `data.check`.

Positions shift after each op: an item's `folder:N.I` changes when something before it
moves. Re-read the draft, or the `changed` output, before naming a folder by place in
the next op.

## What `layout check` enforces

`layout check DRAFT` loads the snapshot named in the draft and compares. The envelope is
`ok: true` whenever the check ran; the verdict is in `data`:

```json
{"ok": false, "missing": [], "duplicated": [], "unknown": ["w1"],
 "violations": ["app w1 is not in the snapshot (opaque items are written as objects); items cannot be invented."],
 "snapshot": "...", "latest": "...", "warnings": []}
```

- **Conservation.** Every app and opaque item in the snapshot appears exactly once,
  inside folders included, or (apps only) once in `app_library`, never both. An
  `app_library` entry must be an app on the snapshot's Home Screen. `missing` lists items dropped, `duplicated` items placed
  twice, `unknown` items not in the snapshot (invented or mistyped). Apps and opaque
  items are separate: the string `"w1"` is not widget `w1`.
- **Folders.** The name is a string; `pages` is a list of lists; not nested in another
  folder; not empty; no empty folder page; at most `folder_max_pages` pages (from the
  phone's metrics; snapshots taken before this key existed skip the limit).
- **Opaque items unchanged.** An opaque item may be written in full or abbreviated to
  `{"opaque": "w1"}`; any field it carries must match the snapshot. Editing `kind`,
  `label` or `size` is a violation.
- **No empty pages.** A `[]` page is a violation; delete it.
- **Widgets and stacks.** Not in a folder or the Dock; not larger than the grid. The
  same applies to any unknown item with a `size`. A widget whose `size` is `unknown`
  (a grid size iphonectl does not recognise) fails the check: report it rather than
  working around it.
- **Capacity.** Each page fits `cols x rows` cells, counting widget footprints. Each
  folder page fits `folder_cols x folder_rows`. The Dock fits `dock`. The number of
  pages is at most `max_pages`.
- **Shape.** `dock` is a list, `pages` a list of lists, every item an app string, a
  folder object or an opaque object.
- **Freshness (warning only).** If a newer snapshot has been read than the one the draft
  names, `warnings` says so: redo the draft from the latest layout. This only compares
  stored snapshots; changes made on the phone since the last `layout read` show up at
  `apply` (`PHONE_CHANGED`) or after another `layout read`.

Errors instead of a verdict: `NOT_FOUND` for a missing draft file or snapshot,
`BAD_INPUT` for invalid JSON or a draft without a `snapshot` field.

`layout validate DRAFT` runs the same checks and also fails when the draft is not based
on the phone's latest snapshot (`data.stale: true`): `apply` refuses such a draft. Use
`validate` while preparing a write.

`layout check` does not check:

- folder names, which may repeat or match an existing folder;
- how widgets pack on the grid (use `layout preview`, which also draws opaque items as
  the snapshot has them and warns if the draft edited one).

## What is not in the layout

- **App Library-only apps.** Installed apps kept only in the App Library are absent from
  the layout. `apps list` shows them with `on_home_screen: false`; its
  `counts.app_library_only` counts them. Do not add them to a draft: the check rejects
  them as unknown. A write leaves them where they are, but iOS may move them onto the
  Home Screen to fill cells the write frees (on the spare, every user app in the App
  Library at once); the read-back reports them, and a second round can send them back
  with `app_library`.
- **Which pages are hidden.** Hidden Home Screen pages are in the layout like any other
  page; nothing marks them, so the read cannot tell which they are. Writing the layout
  (apply or restore) shows them again; `home-screen.md` step 6 says what to tell the
  user.
- **Today view, Lock Screen, App Library order.** Not exposed.
