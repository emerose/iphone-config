# Troubleshooting

Every failing command returns `error.code`, `error.message` and `error.fix`. Relay the
message and the fix in plain words and wait for the user. Do not run other commands to
see whether they work anyway, and do not retry in a loop. When the user says it is
fixed, run `scripts/iphone doctor` once before carrying on. Never work around an error
with your own device code. Failing commands return `data: null`, so the error does not
name the phone; use the name from an earlier `doctor` if you have one.

## Error codes

| Code | Meaning | Tell the user |
| --- | --- | --- |
| `NOT_MACOS` | Not running on macOS, so no USB access. Usually the Claude app's device shell, a Linux VM. | Use Claude Code on the Mac the iPhone is plugged into. |
| `LIBRARY_MISSING` | The helper environment (Python or `pymobiledevice3`) is missing or failed to build, or the only Python found is older than 3.11. | Install Python 3.11+ or `uv`, check network access, and run again; the launcher rebuilds its venv with the newer Python. Always go through `scripts/iphone`, which builds the pinned environment. |
| `USBMUXD_UNAVAILABLE` | macOS's USB device service cannot be reached. | Run on the Mac the phone is plugged into, not in a VM or cloud sandbox. |
| `NO_DEVICE` | No iPhone connected by USB, or only visible over Wi-Fi (the message lists those UDIDs); or, with `--allow-wifi`, the phone dropped off the network. | Connect the iPhone with a USB data cable (not a charge-only cable) and unlock it. Only if the user asks for Wi-Fi: ask which phone, then pass `--udid <UDID> --allow-wifi` on every call. Over Wi-Fi: ask the user to wake and unlock the phone and keep it on the same network. |
| `MULTIPLE_DEVICES` | More than one iPhone is connected. The message lists names and UDIDs. | Ask which phone to use, then pass `--udid <UDID>` on every call. |
| `DEVICE_NOT_FOUND` | No connected device has the `--udid` given. With `--allow-wifi`: the phone is not visible over USB or Wi-Fi (asleep, or off the network); keep both flags, ask the user to wake and unlock it, and run `doctor` with them again, or connect the cable. | Check the UDID. Run `doctor` without `--udid`: with one phone it shows `device`; with several, the `MULTIPLE_DEVICES` message lists them. |
| `NOT_TRUSTED` | The phone does not trust this Mac. Trust can only be set up over the cable. | Unlock the iPhone, open Finder with the phone connected so "Trust This Computer?" appears, tap Trust and enter the passcode. |
| `PAIRING_PENDING` | The "Trust This Computer?" prompt is waiting on the phone. | Unlock the iPhone, tap Trust and enter the passcode. |
| `PAIRING_DENIED` | Trust was declined on the phone. | Unplug and replug the cable, then tap Trust. |
| `LOCKED` | The phone is locked, or the phone asked for its passcode for this request (or it locked during a backup's preparation and stopped it). | Unlock the iPhone with its passcode and keep it unlocked while the commands run; for a backup, until `backup status` shows progress (Auto-Lock set to Never helps). Never ask for the passcode. A stopped backup needs a new preview and yes. |
| `NOT_IPHONE` | The connected device is not an iPhone (for example an iPad). | Connect an iPhone. The helpers do not support iPad. |
| `CONNECTION_FAILED` | The connection dropped mid-command (over Wi-Fi: the link dropped, or the phone did not answer within 15 s of connecting; if a change was being written, read the phone back before anything else), or (the message says so) the phone is in recovery or DFU mode. (A `logs syslog` capture that drops after it started is not an error: it returns what it captured with `ended: disconnected`. A `layout preview` that loses the phone while fetching icons stops with this error.) | Check the cable, unlock the phone, try again. For recovery or DFU mode: ask the user to restart the iPhone normally and unlock it. The helpers never act on recovery mode; do not reach for other tools. |
| `SERVICE_UNAVAILABLE` | The phone refused a service or returned incomplete data, for example icon metrics. For `files`, the app does not share files over USB or the phone refused access. | Reconnect and unlock the phone, then run the command again. If it persists, that capability is not available on this iOS version. For `files`, pick an app from `files apps`. |
| `BAD_INPUT` | A bad argument or file: unknown command, a `--days`, `--top`, `--seconds` or `--max-mb` that is not a whole number of 1 or more, invalid JSON, a draft without its `snapshot` field, an invalid UDID or snapshot id, an unwritable `--out` path, a device name that is empty, too long or has control characters, a phone path with `..` or NUL, reading a folder where a file is needed, `--seconds` over 3600, a Wi-Fi name or password of the wrong form (lengths count bytes, so accented letters count double; the password is never echoed), "a backup is already running", or a pull target that already exists locally, or `--allow-wifi` without `--udid`. A destination inside this iphone-config repo (other than `private/`, also through a symlink or `..`) is refused before anything is written: a `--to` for `files pull` or `logs crashes pull`, a `--out` for `layout read`, `layout preview` or `probe dump`, a draft file in the repo for `layout edit`, and a store (`IPHONECTL_HOME`) in the repo for every command that writes to the store (snapshots, previews, icons, tokens, logs, backups, pulls, captures). An empty `--to` or `--out`, or one with NUL, is refused. Several installed apps share the name given as APP (`files`): the message lists their ids. With `profiles wifi --confirm --password-from keychain`: the saved password does not fit the chosen security type. | Fix the input as `fix` says. For drafts, start again from `layout read --out`. For a `--to` or `--out` in the repo: pass a path outside the repo or under its `private/`, or leave the option out to use the store (for `layout read`, drafts go in `<root>/<udid>/drafts/`). For a store in the repo: point `IPHONECTL_HOME` outside the repo or under its `private/`, or unset it. For several apps: ask the user which id. For a keychain password that does not fit: re-running fails the same way; check the security type with the user, run a new preview with the right `--security` (`wpa` covers WPA/WPA2 Personal) and ask again. A typed Wi-Fi password that does not fit or is not UTF-8: run the same command again. |
| `NOT_FOUND` | A draft file or snapshot does not exist, a snapshot is damaged, there is no snapshot yet for `layout preview`, `apps uninstall` names an app that is not installed, or a profile, app, file or folder is not on the phone; for `files`, no installed app has that bundle id or name. | Check the path or app id; run `layout snapshots` to list snapshots, `layout read` for a fresh one, or `apps list` for app ids. For `files`, pass an `id` or name from `files apps`. |
| `INVALID_DRAFT` | `layout apply` was given a draft that fails validation. Nothing was written. | Run `layout validate` and fix each violation, then diff and review again. |
| `STALE_DRAFT` | The draft is based on an older snapshot than the latest. Nothing was written. | Run `layout read`, redo the draft from the new layout, diff and review again. |
| `PHONE_CHANGED` | The Home Screen changed on the phone since the draft's snapshot. Nothing was written. | Same as `STALE_DRAFT`: applying now would undo the user's own changes. |
| `WRONG_DEVICE` | The connected phone is not the one the draft or snapshot came from. Nothing was written. | Connect that phone, or pass its `--udid`. |
| `CONFIRM_REQUIRED` | A writing command ran without a token (`layout apply` without `--confirm`, or `--confirm` empty). Nothing was written. | Run the preview (`layout diff`, or the same command without `--confirm`), show the user, and only after a yes pass its token. |
| `CONFIRM_MISMATCH` | The token is not for this change: the draft changed after the diff; for restore, the phone changed since the change list was shown; for restore and the app and settings commands, the token was already used, replaced by a newer preview, is for another command, or the app or value changed. Nothing was written. | Run the preview again and show the user what it says now. |
| `TOKEN_EXPIRED` | A restore, app or settings token is older than 30 minutes. It is now used up. Nothing was written. | Run the preview again and check the user still wants the change. |
| `NOT_FOUND`, `NOT_REMOVABLE`, `UNSUPPORTED_VALUE`, `BAD_INPUT` or `unchanged: true` on a run with `--confirm` | The app or value changed since the preview. The token is now used up. Nothing was written. | Tell the user what changed; if they still want something, preview it again and ask again. |
| A connection or service error on a run with `--confirm`, before anything was written | The phone could not be read. The token is still valid for its 30 minutes. | Fix the connection (see the code's row), then run the same command once more. If the result says the write was sent, never run it again. |
| `NOT_REMOVABLE` | `apps uninstall` was given a built-in Apple app, or `profiles remove` a profile that disallows removal, manages the device, or whose contents the phone did not report (it may be device management; `not_removable_reason` in `profiles list` says which). Nothing was changed. | The helpers remove only apps the user installed. If Apple allows it, remove it on the phone (touch and hold, Remove App). A managed profile is removed by its organisation. For a profile, the user can remove it in Settings > General > VPN & Device Management if the phone allows it. |
| `UNSUPPORTED_VALUE` | `device language` or `device locale` was given a code the phone does not list. Nothing was changed. | Pick a code from `device settings --list languages` (or `locales`); the message lists close matches. |
| `STORE_UNWRITABLE` | Something on the Mac could not be created or written: the helpers' own store (tokens, logs), a `--to` folder, the store's previews folder for `layout preview`, or a store folder for pulls, crash reports, syslog captures or backups (permission denied, read-only volume, a full disk during `files pull`, `files media pull` or `logs crashes pull`, or too little free space found before a `files pull`). The message says "Nothing was copied." or "The copy stopped part way: N files (or reports) are in <path>."; files under their final names are complete. For `backup create --confirm`: "Nothing was backed up" (the folder could not be marked) or the backup folder could not be written during the run. For `logs syslog`, "Too many captures were saved in the same second". On a confirmed write (app removal, setting, restart, profile, backup), the store could not record the write, so it was not sent; the token is used up. Nothing was changed on the phone. A store that fills up after a one-shot write (app removal, setting, restart, profile, backup) is not this error: the result comes back as usual with `log_error`, meaning only that `device history` missed the outcome. | Pass another writable `--to` folder (or leave it out), check the Mac has free space, and pull again into a new folder. For the store, check its directory is writable (`layout snapshots` shows its root) or set `IPHONECTL_HOME` to a writable place, then preview again. For a backup: do not retry; once the folder is writable, a new backup needs a new preview and yes. For too many captures: run it again in a moment. For a confirmed write the store could not record: once the store is writable, run the preview again and ask the user again. |
| `SNAPSHOT_FAILED` | The current state could not be saved before writing. Nothing was written. For `apps uninstall` and `layout restore` the confirm token is still valid. | Check the store directory is writable (`layout snapshots` shows its root). |
| `WRITE_FAILED` | The write call failed. The phone may or may not have changed. For `backup create`: the backup stopped, and the backup folder (including the earlier backup in it) is now incomplete. | Do not retry; a new backup needs a new preview and yes. Run the command named in `fix` (`layout read`, `apps list`, `device settings` or `doctor`) to see the phone's state. For a layout, offer `layout restore` of the snapshot named in `fix`, with review. |
| `PASSWORD_REQUIRED` | `profiles wifi --confirm` needs the Wi-Fi password and the helper cannot read it: the agent's shell is not the user's terminal, or the keychain has no saved password for that network, the user did not allow access, or the saved password is not valid UTF-8. Nothing was sent; the token stays valid for 30 minutes. | Give the user the exact command from `fix` to run in their own Terminal window; it asks for the password, hidden. If the fix offers it (only when the failed attempt did not already use the keychain), you may instead retry once with `--password-from keychain`. macOS then shows a dialog naming the `security` tool: the user clicks Allow, never Always Allow, and denies any keychain dialog that does not come right after a `profiles wifi --confirm` they approved. Never ask for the password in chat, and never run `security` yourself. |
| `PHONE_REFUSED` | The phone rejected a profile request (install or remove), or refused to read or change a value because a configuration profile or Screen Time restriction blocks it (for example `device rename` on a restricted phone). The message gives only the phone's own reason. | Relay the reason. For a restriction: the user can check Settings > General > VPN & Device Management and Screen Time; a managed phone's restrictions belong to its organisation. Do not retry without the user's go-ahead; `profiles list` shows the current state. |
| `USB_REQUIRED` | `backup create` was run over Wi-Fi. Backups need the cable: a dropped link mid-backup leaves an incomplete backup. Nothing was written. | Ask the user to connect the cable, then run the backup again without `--allow-wifi`. |
| `NO_SPACE` | The Mac has less free space than a backup may need (preview), or the Mac's disk filled during `backup create --confirm` or a copy. After a backup run, the message says the backup in the store, including the earlier one in the same folder, is incomplete. | Do not retry. Tell the user the estimate and the free space; once they have freed space on the Mac, a new backup needs a new preview and yes. |
| `TOO_LARGE` | A `files pull` is over `--max-mb` (default 2048). Nothing was copied (or the copy stopped as soon as it grew past the limit). | Pull a smaller folder, or a larger `--max-mb` only if the user agrees and the Mac has room. |
| `INTERNAL` | A bug or an unexpected device response. The message names the exception type and where it was raised, and for most device errors its text; for `profiles wifi` the text is left out, since it could hold the password. | Report it with the command and iOS version. Do not retry with other tools. |
| `INTERRUPTED` | Ctrl-C stopped the command (exit status 130). For `logs syslog`, the message names the partial capture file, which is kept. | Ask the user whether to run it again. If it was a confirmed write, run `device history` and read the phone back (`layout read`, `apps list`, `device settings`, `profiles list` or `backup status`) before anything else: the write may or may not have happened. |

A `layout check` that finds problems is not an error: the envelope is `ok: true` and the
problems are in `data.violations`. See `layout-format.md`.

## Full Disk Access

`usage summary` and `layout score` read Screen Time data from the Mac. Without Full Disk
Access they return `ok: true` with `data.available: false` and a `reason`; `doctor`
reports `full_disk_access: false` and a warning. `null` means it could not be checked
(always so on the fake test phone). Usage can also be unavailable with access granted,
when no synced data matches the phone. Everything else works without it.

Only if the user wants usage-based ranking or scoring:

1. Open System Settings > Privacy & Security > Full Disk Access.
2. Add the app that runs Claude Code (Terminal, iTerm, or the Claude app) and turn it on.
   In the Claude desktop app, turn on both **Claude** and **claude** (lowercase, the
   helper that runs its shell).
3. Quit and reopen that app.
4. On the iPhone, Settings > Screen Time > Share Across Devices must be on.

Synced usage lags the phone and may cover fewer days than asked. See `usage-data.md`.

## The Claude app's device shell

The Claude app runs commands in a Linux VM. It has no `usbmuxd` socket and no USB
access, so `doctor` fails with `NOT_MACOS` (or `USBMUXD_UNAVAILABLE`). There is no
workaround. Tell the user to open Claude Code in a terminal on the Mac the
iPhone is plugged into and ask again there.

## Other problems

- **Phone appears, then vanishes.** Try another cable or port; some cables only charge.
  Avoid hubs.
- **Trust prompt never appears.** Unlock the phone first, then replug. If the Mac was
  trusted before and the prompt does not come back, reset on the phone: Settings >
  General > Transfer or Reset iPhone > Reset > Reset Location & Privacy, then replug and
  trust.
- **Locks mid-task.** Ask the user to keep the phone unlocked, or raise Auto-Lock while
  working (Settings > Display & Brightness > Auto-Lock).
- **First preview is slow.** It fetches every icon, often several hundred, which can take up to a minute.
  Later previews use the cache.
- **Layout changed since the draft.** `layout check` warns that the snapshot is stale.
  Run `layout read` and redo the draft from the new layout.
- **`doctor` warns about iOS version or library version.** The helpers were not checked
  against that version, so results may differ. Carry on, and mention the warning.
- **Wi-Fi.** The helpers use USB unless the user asks for Wi-Fi. Setup: trust the Mac
  over the cable once; in Finder, select the iPhone and turn on "Show this iPhone when on
  Wi-Fi"; keep the phone on the same network, awake, unlocked and on a charger (on
  battery it may not show on the network at all; after its Wi-Fi was off, plugging it
  into the Mac once may bring it back). Then pass
  `--udid <UDID> --allow-wifi` on every call. Commands are slower over Wi-Fi, and
  `backup create` needs the cable (`USB_REQUIRED`).
- **A backup that seems stuck.** `backup status` may sit on one percentage for a long
  time on large photo libraries. `interrupted` means the process stopped (Mac slept,
  terminal closed); a new backup needs a new preview and yes.
- **Right after `device restart`.** Commands fail with `CONNECTION_FAILED`,
  `DEVICE_NOT_FOUND`, `NO_DEVICE` or `LOCKED` until the phone is back and the user has
  unlocked it with the passcode. Wait for them, then run `doctor`. Never send the
  restart again.
