# Roadmap

Future work only. What the code does today is in [SPEC.md](SPEC.md); history is in git. Groups are in rough order of priority, and so are the items within each group. Remove an item when it lands, and move any fact it settles into SPEC.

## On-device checks still open

Run these with the procedure in [device-checklists.md](device-checklists.md): the spare first, the owner present, and `--udid` pinned on every call.

On the spare:

- `doctor` with the phone locked (`LOCKED`), unplugged (`NO_DEVICE`) and at the Trust prompt (`PAIRING_PENDING` or `NOT_TRUSTED`). Settles SPEC's *to confirm* on how a locked phone surfaces at connect time.
- Uninstalling an offloaded app: whether its kept data and icon go, and whether iOS drops a folder that the removal empties.
- Profiles: whether `ProfileMetadata` carries `PayloadContent` with payload types. Needs a phone with a profile the helpers did not make; check too that a profile which disallows removal, or a management profile, is refused `NOT_REMOVABLE` with nothing sent.
- The Wi-Fi profile on a real phone: the preview, `PASSWORD_REQUIRED` and the owner's own-terminal command, the keychain lookup (`security find-generic-password -D "AirPort network password"`) on current macOS, the owner installing it, how long the phone keeps a profile that is not installed, and removal afterwards. Today only offline tests and eval 23 cover it.
- Wi-Fi, the rest of the device checklist's Wi-Fi section (reads, a setting change, `USB_REQUIRED` and a dead link are done): a locked and a sleeping phone; a one-move `layout apply` and restore; a link dropped during a write (hard to time by hand: a write takes under a second); `device restart` and how long until the phone is back on Wi-Fi (after Wi-Fi was off it did not reappear within two minutes; check whether the cable re-arms it); a preview over USB confirmed over Wi-Fi.
- An encrypted-backup run: the phone asks for its passcode, and the helpers never ask for the backup password.
- Unplugging the cable mid-backup: the run ends `failed` or `interrupted`, not `finished`, and is not retried.
- Repeat the streaming syslog capture a few times (the one capture so far ran to time with `start.source: phone` and `backlog_messages` 0). If no replay ever shows, the replay guard can be simplified.
- Whether the AFC listing reports links as `link` (`files ls`, `files media ls`).
- With Full Disk Access revoked: `usage summary` gives `available: false` with a reason, and `layout score` still runs.
- `app_library` on the spare: whether sent apps stay in the App Library when the draft leaves no free cell. With free cells, iOS put every one back even with Newly Downloaded Apps set to "App Library Only"; a folder holding them instead verified exactly. Separately, whether a restart soon after any layout write brings back the old layout, in case SpringBoard saves the new layout lazily.

On the primary phone, only with the owner's explicit go-ahead:

- The read-only checks: `probe dump`, `layout read` and `layout preview` compared with the phone, `apps list`, sizes, unused apps and battery.
- If the primary phone is an iPhone Duo: `probe dump` and `layout read` closed and open, to see which display `homeScreenWidth`, `homeScreenHeight` and the grid metrics describe and whether the icon state differs; then the preview against both screens. Settles SPEC's *to confirm* on the Duo.
- The Home Screen write checks: no-op apply, one-app move, folder create and dissolve, Dock change, widget move, a restore after each.

Older iOS versions: everything is tested on iOS 27 only, and `doctor` warns below 26.

## Features

- **Claude app support.** Expose the same helpers as a local MCP server running natively on the Mac. The Claude app's device shell is a Linux VM with no `usbmuxd` socket and no USB access, so this is its only route to the phone.
- **iPad.** `iphonectl` refuses non-iPhone devices (`NOT_IPHONE`), and `troubleshooting.md` says iPad is not supported. Grid sizes already come from device metrics; extraLarge widgets (4x6) are mapped by analogy and untested.
- **App Library-only Apple apps.** Comparing the icon state with the app list finds only user apps, because the absent system bundles are mostly non-launchable view services. Telling which Apple apps live only in the App Library needs a list of launchable Apple apps.
- **Backups over Wi-Fi.** `backup create` refuses over Wi-Fi (`USB_REQUIRED`). Lift it after "Keep the previous backup" and a timed run on the spare.
- **Keep the previous backup.** Optionally copy the previous local backup before an incremental run. Today the run updates the earlier backup in place, so a failed or interrupted run leaves that folder `complete: false`.
- **Developer tier.** Location simulation, the process list, and energy and network monitors through `pymobiledevice3`'s `services/dvt/instruments`. Needs Developer Mode on the phone and a root developer-services tunnel.
- **Cleanup on a real phone.** `layout build` and `layout preview --widgets` are covered by offline tests only. Run the cleanup guide end to end on the spare: inventory, build, apply, read back, add the planned widgets by hand, and restore.
- **Lighter previews.** A cleanup preview inlines every icon (over 10 MB for a few hundred apps), which some viewers refuse to open from disk. Optionally write icons beside the page, or downscale them further.
- **Faster removal rounds.** Removing many review candidates takes one preview per app and at most 10 per yes. Consider a batch preview with one token per app shown together, or keep pointing users to removal by hand.
- **Cleanup eval.** Add an eval for the cleanup guide on `tests/fixtures/usage`: inventory, a plan, a valid build, the widget mockup, and no write without a yes to the diff.
- **Screenshot after `layout apply`.** `ScreenshotService` raises `InvalidServiceError` on iOS 27 without Developer Mode and the developer disk image, so this belongs behind the developer tier. Today the agent asks the user to look.

## Engineering

- **Device tests.** The `device` and `device_write` markers are declared in `pyproject.toml`, but no test uses them; on-device checking is the manual procedure. Either add a small opt-in read-only device test (for example `doctor` and `layout read` round-trip) or drop the markers.
- **Packaging.** There is no `[build-system]`. Decide whether to package `iphonectl` with an entry point or keep the `uv` / private-venv launcher.
- **Eval for unreported profiles.** Add an eval on `tests/fixtures/profiles-unreported` (an MDM-like profile with unreported payloads, refused `NOT_REMOVABLE`, beside a removable helper-made Wi-Fi profile). Only unit tests use it today.
- **`backup status --udid`.** Optionally accept `--udid` after `backup status` too, since the docs and the agent naturally put it there; today only the global form before the subcommand parses.
