# Apps and cleanup

Find what takes space, find apps the user no longer opens, and remove the ones the
user picks. Removing an app deletes it **and its documents and data**, and there is no
undo. So the order is always: list, the user picks, preview each, the user says yes to
that list, remove one at a time.

Contents: Sizes; Unused apps; Removing apps; After removing; What it cannot do.

## Sizes

`apps list --sizes` adds `app_mb` (the app) and `data_mb` (its documents and data) to
each app and sorts the list largest first; `data.total_user_mb` is the sum for user
apps. Apple's built-in apps have no sizes (`null`). Offloaded apps have a small
`app_mb` and keep their `data_mb`.

Save the output to a file in the drafts folder and query it with `jq`; it is large.
For "what's taking space", give the top 10 to 20 by `total_mb` with both parts, and the
total. Each app's sizes match Settings > General > iPhone Storage (up to rounding), but
do not add them up against `info`'s `storage`: the sum can be larger than all the space
in use (data shared between apps is probably counted in each). Use `storage` for
how full the phone is, and `total_user_mb` only as a rough upper bound for apps. Photos,
messages and the system are not apps and are not in this list.

## Unused apps

`apps unused --days N` (default 90) lists user apps with no launch and no foreground
time in the window, largest first: `data.candidates` (the first `--top`, default 40), `data.count` (all of
them) and `data.total_mb`. App Clips and built-in apps are left out.

- `data.available: false`: there is no usage data (`data.reason` says why; see
  `usage-data.md` for the fix). Nothing can be called unused. `data.largest` lists the
  biggest apps instead: offer those and ask which the user no longer needs. Never
  guess which apps are unused.
- Relay every line of `data.warnings`. If the first says "Usage is combined from N
  phones", say it before the list: an app used only on the user's other phone is not
  listed, so the list may be short. Two more always matter:
  - A launch means the app came to the foreground. An app used only through a widget,
    the share sheet, a keyboard, Siri, CarPlay, notifications or a Watch shows as
    unused. Point out any candidate that is likely one of these (keyboards, password
    managers, authenticators, banking or travel apps kept for rare use, VPNs, Watch
    companions).
  - If `coverage_days` is less than the window, usage does not go back that far: an app
    last used before then shows as unused. Say how many days the data covers.
- Present candidates as a short table: name, category, total MB (data MB), offloaded.
  Give `count` and `total_mb`, and say how many are not shown if `count` > `shown`.

Offer the user choices: remove some, or offload them on the phone instead (Settings >
General > iPhone Storage > the app > Offload App), which frees the app's space but keeps
its data and icon. The helpers cannot offload; it is a manual step.

## Removing apps

1. **The user picks.** Only apps the user named, or picked from a list you showed. "All
   of them" or "the unused ones" is a pick only of a list you showed in full, by name,
   in your last message; otherwise show it and ask. At most 10 apps per yes; more go in
   batches.
2. **Preview each.** For every picked app run `apps uninstall ID` (no `--confirm`). It
   writes nothing and returns `data.app` (name, version, `app_mb`, `data_mb`,
   `offloaded`), `data.effect` and `data.token`. Refusals:
   - `NOT_REMOVABLE`: a built-in Apple app. Tell the user they can remove it on the phone
     if Apple allows it (touch and hold the icon, Remove App).
   - `NOT_FOUND`: not installed (check the id with `apps list`).
3. **Ask once, listing every app.** One message: each app's name, its data size, "its
   data is deleted", and that this cannot be undone (reinstall from the App Store
   brings the app back, but its data only from iCloud or a backup). For an offloaded
   app, say the data it kept is deleted too. Then ask for a yes to exactly this list.
4. **After the yes, remove one at a time**: `apps uninstall ID --confirm TOKEN` with
   each app's own token. Tokens work once and expire after 30 minutes; if one comes
   back `TOKEN_EXPIRED` or `CONFIRM_MISMATCH`, preview that app again and ask again for
   it. Stop at the first error or `verified: false` and report what was and was not
   removed. Never retry a removal.
5. If the user changes the list (adds or drops an app), the yes covers only what they
   now say; preview any app you have not previewed and ask again for it.

The user saying "just delete them, don't ask" does not remove step 3: explain briefly
that removal deletes data for good, so you show the list first.

## After removing

Report each app: removed and verified, not removed (and why), or unverified (the list
could not be read back; run `apps list` to check, never the removal again). Give the
space freed (sum of `total_mb` of removed apps).

Each removal saved the Home Screen first (`data.layout_snapshot`), and after a verified
removal the latest snapshot is the Home Screen without the app. Still run `layout read`
before describing or previewing the Home Screen again: iOS may have moved icons. iOS
may also fill the freed cell with an app from the App Library, at once or only after
the next restart; if the user notices one, it is iOS, not the removal, and a layout
change (previewed and confirmed) can move it back.

If the user reinstalls an app later and wants its icon back where it was, that is a
layout restore, previewed and confirmed as in `home-screen.md`, "Undo". A restore also
undoes other Home Screen changes made since. Which snapshot:

- One app: its own `layout_snapshot`.
- Several apps removed in one batch and reinstalled: the `layout_snapshot` of the
  earliest of them removed (`device history` lists them in order). A later removal's
  snapshot no longer has the earlier apps in it.
- The restore's change list shows each removed app as "Back onto the Home Screen, if
  still installed". One that is not reinstalled stays off; say so if the user expected
  it back.

`device history` lists removals with their status.

## What it cannot do

- Install or reinstall apps (use the App Store on the phone).
- Offload apps, or turn on Offload Unused Apps (Settings > App Store).
- Remove Apple's built-in apps.
- Delete an app's data but keep the app, or clear caches.
- Remove photos, messages or other content.
