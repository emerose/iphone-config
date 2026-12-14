# Usage data

`usage summary` and `layout score` read iPhone app usage from the Mac, not the phone.
Screen Time syncs the phone's app activity to the Mac when **Share Across Devices** is on
(iPhone: Settings > Screen Time). The stores below are undocumented Apple internals and
change between macOS releases; the notes here describe macOS 27. Usage is optional: if
it is unavailable, continue without scoring.

## Output

`usage summary --days N --top N` prints:

- available: `{available: true, source, days, device_filter, top: [{id, launches, minutes}], total_apps, warnings}`; `device_filter.ambiguous: true` means usage from several phones is combined (below)
- unavailable: `{available: false, source: null, reason, tried: [{source, reason}]}`. The
  envelope is still `ok: true`; relay `reason` and carry on without scores.

`launches` counts foreground sessions (each time the app comes to the front, including
returning from Control Center or a notification), not cold launches. `minutes` is
foreground time. Biome also records system services that briefly take the foreground
(Setup Assistant, authentication sheets, share sheets). Screen Time's own list hides
them; ignore ids that are not apps on the phone. Pass only the `top` list into your
reasoning.

`layout score DRAFT --days N` returns `{available, before, after, delta, top_changes}`.
Each side has `total` (sum of launches x cost), `top` contributors, `launches_scored` and
`launches_off_home_screen` (apps reached through the App Library or search, not scored).
Cost per app: Dock and page one 0, each further page +1, inside a folder +1, and +1 per
folder page beyond the first. A negative `delta` means fewer estimated swipes and taps.
In `top_changes`, an app on the Home Screen in only one of the two layouts has
`delta: null`; if the draft drops used apps, a warning says the totals are not
comparable. Run `layout check` first: a draft that passes it keeps every app, so the totals compare like for like.

## Sources, tried in order

1. **Biome** (the source on macOS 27).
   - Events: `~/Library/Biome/streams/restricted/App.InFocus/remote/<device id>/<file>`.
     `local/` holds the Mac's own events and is never read. Each file is SEGB v2: a
     32-byte header starting `SEGB`, records from offset 32, and a trailer of 16-byte
     entries `(end offset, state, time)` at the end of the file. A record is
     `crc32, u32, protobuf`; only state 1 with a matching CRC is used.
   - Protobuf fields used: 2 type (1 an app, 3 a system scene), 3 starting (1 foreground,
     0 left), 4 time (Mac absolute seconds), 6 bundle id.
   - Devices: `~/Library/Biome/sync/sync.db`, table `DevicePeer`: `device_identifier` (the
     `remote/<id>` directory), `me`, `platform` (2 for iPhones), `model`, which holds the
     **OS build** (for example `99B100`), and `name`, which Biome leaves empty.
   - A start opens a session for its bundle, the next end closes it. Minutes are clipped
     to the window; a session with no end yet adds a launch but no minutes.
2. **knowledgeC**: `~/Library/Application Support/Knowledge/knowledgeC.db` (SQLite),
   stream `/app/usage`. On older macOS, rows synced from another device carry a
   `ZSOURCE.ZDEVICEID` that matches `ZSYNCPEER`. On macOS 27 the stream holds only the
   Mac's own usage and `ZSYNCPEER` has no `ZNAME` column, so this source reports
   unavailable and is kept only for older releases. Opened read-only; if that fails it is
   retried with `immutable=1` (newest rows may be missing; a warning says so).

## Matching events to the connected phone

The phone's `DeviceName`, `ProductType` and `BuildVersion` come from lockdown. Biome peers
that are remote iPhones (`platform` 2) are matched by the first rule that hits:

1. `name` equals the device name (kept for when Biome fills names in);
2. `model` (the OS build) equals the phone's `BuildVersion`.

A phone that matches neither is reported unavailable; another iPhone's usage is never
guessed in. `layout score` with the draft's phone unplugged uses the build recorded in
the draft's `device.build` (taken when the snapshot was read), and warns that the build
changes when the phone updates.

If two phones run the same build, their usage is combined: `device_filter.ambiguous`
is `true` and the first warning says "Usage is combined from N phones". Tell the user
that before anything else: an app used only on the other phone counts as used, so
`apps unused` leaves it out, and its launches add to this phone's in `usage summary` and
`layout score`. Updating one phone (or, for knowledgeC, renaming one) separates them.
With no phone connected, every remote iPhone counts, and the same warning comes first
when more than one does. `device_filter` reports the rule, `ambiguous` and, per matched
phone, its build and the time of its newest synced event. Each phone's events are folded on their
own and then added, so overlapping sessions on two phones are both counted. The UDID
never appears in either store.

For knowledgeC the rules are name and model, name, then model if exactly one peer has it.

## Permissions

Both stores need **Full Disk Access** for the process that runs the CLI. Without it the
files exist but opening them fails with a permission error, and `reason` says
"Full Disk Access needed". To grant it, the user opens System Settings > Privacy &
Security > Full Disk Access, turns on the app that runs Claude Code, and restarts it.

- Terminal, iTerm or Ghostty: that app's own entry.
- The Claude desktop app: its shell runs as a separate helper, listed as **claude**
  (lowercase) next to **Claude**. Both must be on; with only **Claude** on, the Terminal
  panel inside the app can read the stores but Claude's own shell cannot.

Do not ask for it unless the user wants usage-based ranking or scoring.

## Privacy and caveats

- Nothing is written to disk; usage lives in memory and in the JSON output.
- Synced data lags the phone, typically by a few hours, and may cover fewer days than
  requested; a warning gives the age of the newest event.
- Per-app minutes match System Settings > Screen Time > App & Website Activity for the
  same phone and day to within about a minute, once the app's events have synced.
  Screen Time's daily total is higher, because it also counts
  screen time not attributed to an app (setup, system screens). A phone renamed or
  replaced may appear under its old name in Screen Time's device menu.
