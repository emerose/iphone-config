# Device settings, battery, restart

The phone's name, language, region format, 12 or 24-hour time and AssistiveTouch can
be changed over USB, and the phone can be restarted. Each change is shown first and written only after the user says yes.
Nothing else in Settings is reachable; see `capabilities.md`.

Contents: Reading settings; Changing a setting; Language and region codes; Battery;
Restart; History.

## Reading settings

`device settings` gives `name`, `language` (for example `en-US`), `locale` (the region
format, for example `en_US`), `clock` (`12` or `24`), `assistive_touch` (`on` or `off`;
either is `null` if the phone does not report it), and `supported_languages_count` and
`supported_locales_count`, how many of each the phone supports. `--list languages` adds
the full list as `supported_languages`; `--list locales` adds `supported_locales`.

`clock` and `assistive_touch` follow Settings: a change the user makes there by hand
shows in the next read.

## Changing a setting

The five commands work the same way:

| User wants | Command |
| --- | --- |
| A new name for the phone (what Finder, AirDrop and Bluetooth show) | `device rename NAME` |
| The phone's language | `device language CODE` |
| The region format: dates, numbers, currency, first day of week | `device locale CODE` |
| 12 or 24-hour time (Settings > General > Date & Time) | `device clock 12` or `device clock 24` |
| The AssistiveTouch on-screen button (Settings > Accessibility > Touch) | `device assistive-touch on` or `off` |

1. Run the command without `--confirm`. A value starting with `-` goes after `--`
   (`device rename -- -Kitchen-`), or it is read as an option. Nothing is written. It returns `from`, `to`,
   `effect` and `token`, or `unchanged: true` if the value is already that (tell the
   user; nothing to do). Refusals: `BAD_INPUT` (empty name, over 64 characters, control
   characters) and `UNSUPPORTED_VALUE` (a code the phone does not list; the message
   gives close matches).
2. Tell the user the change (from, to) and ask for a yes.
3. After the yes, run the command given in `next` exactly (it has `--confirm TOKEN` in
   the right place; a name starting with `-` goes after `--`). One write, then a
   read-back: `verified: true` with `read_back`, and `undo`, the command that sets the
   old value again (it too needs a preview and a yes).
4. `verified: false` or `null`: do not run it again; relay `note` and let the user check
   on the phone.

The token works once and expires after 30 minutes. If the user asks for a different
value, preview again.

A language, region, clock or AssistiveTouch change shows on the phone straight away,
without a restart: in Settings, on the Home Screen, in the status bar and in date
formats. If the
user still sees the old one somewhere, offer a restart as its own step (below); never
run it as part of the change.

## Language and region codes

Turn the user's words into a code from the phone's own list (`device settings --list
languages` or `--list locales`); never invent one.

- Language codes look like `en`, `en-GB`, `fr`, `fr-CA`, `ja`, `zh-Hans`.
- Locale codes look like `en_GB`, `fr_FR`, `de_CH`: language, underscore, region.
- "British English" is `en-GB`; "UK date and number formats" is the locale `en_GB`.
  Changing the language does not change the region format, and the reverse; if the
  user asks for "the UK", ask whether they mean the language, the region format or both
  (two changes, each previewed).
- If several codes fit, list them and ask.

## Battery

`device battery` (also in `info`):

| Field | Meaning |
| --- | --- |
| `percent`, `charging`, `external_power`, `fully_charged` | Charge state now |
| `cycle_count` | Full charge cycles so far |
| `design_mah`, `full_charge_mah` | Capacity when new, and what a full charge holds now |
| `health_percent_estimate` | `full_charge_mah` over `design_mah` |
| `temperature_c` | Battery temperature |

Call `health_percent_estimate` an estimate from the battery's own counters. Settings >
Battery > Battery Health & Charging shows Apple's Maximum Capacity, which can differ by
a few points; suggest the user compare. Around 80% or below, Apple considers the
battery worn and offers replacement. Missing fields mean the phone did not report them.

## Restart

1. `device restart` (no `--confirm`) writes nothing and returns `effect` and `token`.
2. Tell the user: the phone restarts and comes back locked; they must enter the
   passcode before Face ID or these helpers work again; unsaved work in open apps may be
   lost. Ask for a yes.
3. After the yes: `device restart --confirm TOKEN`. The result is `status: sent`; there is
   nothing to read back.
4. Ask the user to unlock the phone when it is back, then run `doctor` before anything
   else. Until then, commands fail with `CONNECTION_FAILED`, `DEVICE_NOT_FOUND`,
   `NO_DEVICE` or `LOCKED`; that is expected. Do not run the restart again. Over Wi-Fi,
   the phone can take a minute or more to reappear: keep the same `--udid <UDID>
   --allow-wifi` on `doctor`.

After a Home Screen write (`layout apply` or `layout restore`), suggest waiting a few
minutes before a restart, in case SpringBoard saves the new layout lazily and a restart
too soon brings back the old one. This is not yet checked.

Shutting down and sleep are not offered.

## History

`device history` lists the last 20 app removals, settings changes, restarts, profile
sends and removals, and backups made by these commands, newest last, with their status
(`writing`, then `verified`, `differs`, `unverified`, `sent` or `failed`). Home Screen
writes are in `layout snapshots`.

A result with `log_error` means the change happened (or failed) as reported but could
not be recorded in this history, usually because the Mac's disk is full. Do not retry
because of it; relay it to the user with the result.
