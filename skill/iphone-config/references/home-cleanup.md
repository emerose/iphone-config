# Home Screen cleanup

Declutter a full Home Screen end to end: triage apps by real use, put the most-used apps
on page one, lay out themed pages with folders and room for widgets, show mockups, then
apply through the usual review (`home-screen.md`, steps 6-7). Deleting apps is a separate
round (`apps-cleanup.md`). Use this when the user asks to clean up, declutter, reorganise
or "fix" their apps or Home Screen, or wants to know what to delete.

Contents: Workflow; Triage; Plan file; Widgets; Mockups; Review and apply; Gotchas.

## Workflow

1. **Preflight** as in `home-screen.md` step 1. Before any write, confirm which phone is
   connected.
2. **Inventory.** `scripts/iphone layout inventory --out "<root>/<udid>/drafts/inventory.json"`.
   It reads the Home Screen (a snapshot, like `layout read`), the app list with sizes and
   30 days of usage, and writes one row per Home Screen app: `launches`, `minutes`, `name`,
   `category`, `type`, `offloaded`, `total_mb`, `data_mb` and `place` (`dock`, `p3` or
   `p3/<folder>`), most launched first. Stdout gives `counts`, `usage` (with
   `coverage_days`) and the top 20. Query the file with `jq`; it is large.
   If `usage.available` is false, say why once (`usage-data.md`) and ask the user for their
   most-used apps; without usage nothing can be called unused.
   Also note `apps list` `counts.app_library_only`: when the plan frees cells, iOS may
   move those apps onto the Home Screen (below, Gotchas). Tell the user before the apply.
3. **Triage** every app (below). Summarise: coverage, how many apps were used at all, the
   top ten, and the size of each bucket.
4. **Plan** themed pages and purpose-named folders in a plan file (below), in
   `<root>/<udid>/drafts/plan.json`.
5. **Build.** `scripts/iphone layout build "<drafts>/plan.json" --out "<drafts>/proposal.json"`.
   `data.ok: false` lists every `problem` (an undecided app, an unknown id, a page that
   would overflow) and writes nothing: fix the plan and build again. On success
   `data.check` is the `layout check` verdict and `data.pages`, `data.review` describe
   the result by name. Then `layout validate`, and `layout score --days 30`.
6. **Mockups** (below), then the review message. Iterate on the plan from the user's
   feedback; each round is build, validate, preview.
7. **Apply** only when the user asks for it, through `home-screen.md` steps 6-7: a fresh
   `layout read` (it must say `reused: true`, else build again), `layout diff`, the
   change list, a yes to that list, one `layout apply`. Then the widget steps, then offer
   the deletions as their own round.

## Triage

Decide every app; never guess what a person uses.

- **Daily:** launched in the window. The top ones go on page one and the themed pages,
  the rest in folders.
- **Keep, rarely used:** not launched, but needed on the day it matters. Keep even when
  offloaded: authenticators, password managers, VPNs and security tools; banks,
  brokerages, payments, equity and tax; airlines, hotels, car hire, rail, transit,
  parking and fines; medical, pharmacy, insurance and health-device companions;
  smart-home, network, camera, alarm, lighting and car apps; specialist tools the user
  clearly relies on; family and childcare apps; every system app. Apps installed and not
  offloaded were used in recent months if iOS offloads unused apps (many offloaded apps
  suggest it does), so keep them too.
- **Review (probably delete):** offloaded, not launched in the window, not in the list
  above. `layout build` puts these in `Delete? <group>` folders on the last page(s).
- **Defunct:** a service that has shut down, or an old duplicate of an app the user has a
  newer version of. Check with a web search when unsure; do not assert a shutdown from
  memory. An old password-manager version may hold a vault: say to export it first.

Tell the user: the coverage in days ("unused" means not opened in that time); apps used
only through widgets, share sheets, keyboards, Siri, CarPlay, notifications or a Watch
look unused; deleting an offloaded app also deletes the data iOS kept for it, with no
undo; when the candidates are offloaded the space freed is small, so compare with free
space from `info` and say plainly if space is not the reason. Name review items worth a
second look (messaging apps, readers with libraries, notes apps, a large `data_mb`).
Usage ids that are not apps (system services such as lock-screen or call UI) are ignored.

## Plan file

Bundle ids only, never names: names repeat (two apps can share a name) and some carry
invisible characters.

```json
{
  "dock": "keep",
  "page1": {"apps": "auto"},
  "folders": {
    "Talk": ["com.example.chat", "com.apple.mobilemail"],
    "Money": ["com.example.bank", "com.apple.Passbook"],
    "Utilities": ["com.apple.Preferences", "com.apple.calculator"]
  },
  "defunct": ["com.example.closedservice"],
  "pages": [
    {"title": "Talk & Work", "apps": ["com.example.chat"], "folders": ["Talk"],
     "widget_cells": 8},
    {"title": "Life admin", "apps": [], "folders": ["Money", "Utilities"],
     "widget_cells": 0, "webclips": true, "existing_widgets": true}
  ],
  "review": {"prefix": "Delete? ", "defunct_name": "Defunct",
             "groups": {"Games": ["Games"],
                        "Shop & Eat": ["Shopping", "Food & Drink", "Lifestyle"],
                        "Media & Social": ["Entertainment", "Music", "Photo & Video",
                                           "Books", "News", "Social Networking"],
                        "Other": "*"}},
  "min_folder": 2
}
```

| Key | Meaning |
| --- | --- |
| `dock` | `"keep"` (default), or a list of ids |
| `page1.apps` | `"auto"` (default): page one keeps its widgets and stacks in order and its free cells (`cols x rows` minus widget footprints) take the most-launched apps that are not in the Dock, not loose on another page and not defunct. Needs usage. Or an explicit list. |
| `folders` | Folder name to ids. Every kept app that is not loose somewhere is in exactly one folder. An app may also be loose on a page: the loose place wins and the folder skips it. Each folder is sorted by launches, then name, and paged by the folder grid; one left with fewer than `min_folder` apps is dissolved in place. |
| `defunct` | Ids for the `Delete? Defunct` folder, whatever their use. |
| `pages` | Pages 2 onwards, in order: `apps` (loose, in reading order), then `folders`. `widget_cells` is room left for widgets the user will add (2x2 = 4, 4x2 = 8); the build fails when a page would overflow. `webclips: true` puts web clips here, `existing_widgets: true` the widgets and stacks that were not on page one (both default to the last themed page). |
| `app_library` | Ids to send to the App Library: off the Home Screen, still installed. Only apps the user chose. Not also in a folder, on a page or defunct. Reported as `data.app_library` (count, MB, names). |
| `review` | Groups by App Store category for everything the plan leaves that is offloaded, unused and not a system app; `"*"` is the fallback. |

Good defaults: Dock and page-one widgets unchanged; 3-5 themed pages (for example talk
and work, home, out and about, media) of 6-10 loose apps plus that theme's folders, each
leaving room for one widget; a "life admin" page for the remaining folders; the review
page last. Aim for pages under two-thirds full: the goal is less clutter. More pages cost
more swipes in `layout score`; report it and let the user choose.

## Widgets

The helpers cannot add, remove, resize or replace widgets. Plan them, leave room, draw
them, and give the user steps after the apply.

- Cells: 2x2 = 4, 4x2 = 8, 4x4 = 16. Count what page one's widgets leave: three 2x2 and
  one 4x2 leave exactly 4 app cells.
- Widgets go at the top of a page, wide ones on whole rows. One per themed page is plenty.
- Something the user does not need to see all the time goes into a Smart Stack (drag it
  onto the stack) rather than away.
- Suggest a widget only from an app on the phone that you are confident offers one;
  otherwise hedge ("or the X widget, if the app offers one"). Typical: the user's calendar
  app's "Up Next" on page one; notes or mail on a work page; Home scenes or a camera app
  on a home page; maps traffic on an out-and-about page; the music app's recently played
  on a media page.

Steps to give after the apply: touch and hold an empty spot until icons jiggle; tap
**Edit**, then **Add Widget**; pick the app and the size from the plan; tap **Add Widget**
and drag it to the top; tap **Done**. Drag one widget onto another of the same size to
stack them. Add widgets after the apply, not before: a change on the phone makes `apply`
refuse with `PHONE_CHANGED`.

## Mockups

`scripts/iphone layout preview "<draft>" --widgets "<drafts>/widgets.json"` draws the draft
with page titles, planned widgets (dashed, "add by hand"), notes on existing widgets, and
a warning when a page would not fit once the widgets are added. Every page is drawn at
the connected phone's own screen size and grid (`Screen WxH pt` in the header), so pages
match each other and the phone; never resize or restyle them by hand:

```json
{"pages": {
  "1": {"title": "Home Screen",
        "replace": {"w1": {"app": "com.apple.mobilecal", "title": "Calendar",
                           "lines": ["Up Next", "replaces the old widget"]}},
        "notes": {"s1": ["moved in: the old widget"]}},
  "2": {"title": "Talk & Work",
        "add": [{"cols": 4, "rows": 2, "app": "com.apple.mobilenotes", "title": "Notes",
                 "lines": ["Pinned notes"]}]}}}
```

Page keys are 1-based pages of the draft; `w1`, `s1` are its opaque ids. `replace` draws
an existing widget or stack as a new one of the same size; `add` puts new widgets at the
top of the page. Keep `lines` general ("Up Next"); never invent personal content. The
widgets file only changes the picture, never the draft.

Showing it: the page is self-contained and large (`data.size_mb`, often over 10 MB with
icons inlined). The Claude app's browser pane may refuse it from disk; copy it into the
session's scratchpad and serve that folder on loopback in the background
(`python3 -m http.server <port> --bind 127.0.0.1 --directory <scratchpad>`), open
`http://127.0.0.1:<port>/<file>` in the pane, and stop the server afterwards. Send the
file to the user too where the client supports it. It lists the user's apps: never publish
it, and keep it out of git.

## Review and apply

The review message: what changes and why; a page-by-page table (title, suggested widget,
loose apps, folders); the review groups with counts and MB; the caveats from Triage; the
score; the mockup. A "looks good, implement it" given on the mockup starts step 7; it is
not a yes to the change list.

A cleanup moves hundreds of icons. `layout diff` gives at most 60 lines ("…and N more
changes"), so present it grouped: pages before and after; folders created, renamed,
removed and moved (`data.diff.folders`; the diff matches old folders by name and place,
so "Games" may show as *renamed* to "Delete? Games"); the number of moves
(`data.diff.moves`); then the first lines. Offer `data.diff.manual_steps` written to a
text file next to the draft. Ask for a yes to that list, then apply once.

After the apply: the widget steps; then the review folders as a deletion round
(`apps-cleanup.md`: the user picks, at most 10 per yes, no undo). With many candidates,
suggest deleting from the `Delete?` folders by hand on the phone.

## Gotchas

- App Library-only apps come back. A cleanup frees many cells, and on the spare iOS
  filled them at once with every app that was only in the App Library except Remote
  (system apps among them). Count them in step 2, warn before the apply, and offer the
  user a choice: leave room anyway and run a second round afterwards that triages the
  newcomers (keep in folders, `Delete?`, or back to the App Library with
  `app_library`), or skip the empty space. A folder is the round that sticks: on the
  spare, one new folder on the last page holding all the newcomers verified exactly. Sending them back with `app_library`
  did not stick on the spare: iOS put them all back into the free cells at once
  (`data.app_library.put_back`), although Newly Downloaded Apps was set to "App
  Library Only". Until SPEC's *to confirm* on it is settled, offer `app_library` only
  for a draft that leaves no free cell, expect `put_back` to name apps otherwise, and
  never retry.
- Sending review candidates to the App Library (`app_library`) instead of `Delete?`
  folders hides them without deleting anything; offer it to a user who wants the
  clutter gone but not the apps.
- `layout build` and `layout inventory` take a snapshot like `layout read`; a draft built
  before the phone changed is stale. Build again rather than editing an old draft.
- `jq`'s `//` treats `false` as missing: `.on_home_screen // "-"` hides App Library-only
  apps. Test for `null` explicitly.
- Two offloaded counts exist (`home-screen.md`, step 2); say which.
