# Capabilities

What this skill can do, what the phone does not expose over USB, what it exposes but
the skill does not offer, and what is excluded on purpose. When a request falls outside
what the skill does, say which group it is in and offer the closest thing that works.

## What the skill does

| Task | Command |
| --- | --- |
| Check the connection, trust, lock state, Full Disk Access | `doctor` |
| Device name, model, iOS version and build, storage, battery | `info` |
| Installed apps: name, App Store category, user or system, offloaded, on the Home Screen or App Library only | `apps list` (`--all` adds hidden system entries) |
| Read the Home Screen: Dock, pages, folders, widgets, stacks, web clips | `layout read` |
| List saved snapshots | `layout snapshots` |
| Check that a proposed layout keeps every item and fits the grid | `layout check` |
| HTML preview of the current or a proposed layout, with real icons | `layout preview` |
| Most-used apps from Screen Time data synced to the Mac | `usage summary` |
| Estimated swipes and taps for a layout, before and after | `layout score` |
| Edit a draft: move, swap, folders, Dock, sort | `layout edit` |
| The change list for a draft, and steps to do it by hand | `layout diff` |
| **Write** a reviewed layout to the phone, with a snapshot first and a read-back check | `layout apply` |
| **Undo**: put a saved snapshot back | `layout restore` |
| App sizes: the app and its data, largest first | `apps list --sizes` |
| Apps not opened in N days, largest first | `apps unused` |
| **Remove** an app the user installed, with its data (no undo) | `apps uninstall` |
| Name, language, region format, 12/24-hour time, AssistiveTouch | `device settings` |
| **Rename** the phone; **set** its language or region format; **switch** 12/24-hour time or AssistiveTouch | `device rename`, `device language`, `device locale`, `device clock`, `device assistive-touch` |
| Battery charge, cycles, estimated health | `device battery` |
| **Restart** the phone | `device restart` |
| App removals, settings changes, restarts, profile changes and backups made by the helpers | `device history` |
| Installed configuration profiles, with certificate, management, VPN, proxy and DNS payloads marked | `profiles list` |
| **Send** a Wi-Fi profile the helpers build; the user installs it on the phone. The helper reads the password from the user's terminal or the Mac's keychain | `profiles wifi` |
| **Remove** a profile (not management profiles, ones that disallow removal, or ones whose contents the phone does not report) | `profiles remove` |
| Backup encryption, iCloud Backup, last backup dates, stored backups (trustworthy only when `complete: true`; each run updates the previous backup's folder in place, so a failed, interrupted or running backup makes that folder `complete: false`, including the earlier backup in it) | `backup info` |
| Local backup into the helpers' store (writes only to the Mac), and its progress | `backup create`, `backup status` |
| Apps that share files; list and copy their Documents to the Mac (APP is an `id` from `files apps`, or a name exactly one app has) | `files apps`, `files ls`, `files pull` |
| List and copy the media folder (camera roll originals in `DCIM`) | `files media ls`, `files media pull` |
| Crash and resource reports for an app; copy them to the Mac | `logs crashes`, `logs crashes pull` |
| Capture the live system log, filtered to a process or text | `logs syslog` |

The skill writes only these, and each only after the user has seen the change and said
yes: the Home Screen layout (Dock, pages, folders, the places of widgets and web clips);
removing apps the user installed; the phone's name, language and region format; 12 or
24-hour time and AssistiveTouch; a restart; sending its own Wi-Fi profile (which the user then installs on the phone); and
removing a profile. A backup writes only to the Mac. Files, reports and logs are only
copied to the Mac, never into the iphone-config repo (except its `private/`); nothing
on the phone is deleted, renamed or written. It cannot create, edit or delete widgets or
web clips, install or offload apps, remove Apple's built-in apps, move apps to or from
the App Library, or hide pages. Usage needs Full Disk Access and Screen Time "Share
Across Devices"; without them, everything else still works.

A screenshot of the phone after a write is not available: it needs Developer Mode on
the phone. Ask the user to look at the phone instead.

## Not reachable over USB

No service on an unsupervised iPhone exposes these. Tell the user to change them on the
phone, and where:

| Setting | On the phone |
| --- | --- |
| Per-app notifications | Settings > Notifications |
| Focus modes | Settings > Focus |
| Screen Time limits | Settings > Screen Time |
| Control Center layout | Swipe down from the top right, touch and hold |
| Lock Screen and its widgets | Touch and hold the Lock Screen |
| Default apps | Settings > Apps > Default Apps |
| App Library order or categories | Not configurable |
| Hiding or reordering Home Screen pages | Edit Home Screen, tap the page dots |
| Time zone, other Settings | Settings |
| Install, reinstall or offload apps | App Store; Settings > General > iPhone Storage |
| Most of the Settings app | Settings |

Shortcuts on the phone can automate some of these; that is outside this skill.

The phone does expose this over USB, but this skill does not do it. Say so, rather
than that it is impossible, and give the manual route:

| Setting | On the phone |
| --- | --- |
| Shut down (left out on purpose: nothing could turn the phone back on from the Mac) | Side button and a volume button, then slide |

## Deliberately excluded

The skill never does these, even if asked, and never reaches for the raw device library
to do them:

- Erase the phone
- Clear or change the passcode
- Supervise the phone
- Restore from a backup
- Enter or leave recovery mode
- Activation

Say they are out of scope for this skill and that the user should use Finder, Apple
Configurator or the phone's own Settings if they really mean it.

## Not offered

The phone exposes these, but the skill does not do them, by design. Say so and give the
manual route:

| Request | Why not | Manual route |
| --- | --- | --- |
| Restore the phone from a backup (any backup, including the helpers' own) | Replaces everything on the phone | Finder: select the phone, Restore Backup… (see `backup-and-files.md`, "Restoring (manual)") |
| Unpack or extract files from a backup; change the backup password; turn iCloud Backup on or off | Not needed for a backup; the password is the user's secret | Finder (encryption), Settings > [name] > iCloud > iCloud Backup |
| Install a profile from a file, link or email (a `.mobileconfig`), or any profile other than the helpers' Wi-Fi profile | A profile can install root certificates or device management | The user opens the file on the phone (AirDrop or Mail), then Settings > Profile Downloaded, if they trust its source |
| Install a profile silently | Needs a supervised phone; supervision is excluded | - |
| Remove a management profile, one that disallows removal, or one whose contents the phone does not report | Its organisation manages it, or it may be device management | The organisation; sometimes Settings > General > VPN & Device Management |
| Delete, rename or upload files on the phone | Deletes are permanent; the helpers only copy | The app itself, or Files on the phone |
| Clear or delete crash reports | They are evidence; the helpers only copy | View them in Settings > Privacy & Security > Analytics & Improvements > Analytics Data; iOS removes old ones itself |
| Set the wallpaper | Not offered | Settings > Wallpaper |

## Hosts

- **Supported:** Claude Code on the Mac the iPhone is plugged into, by USB.
- **Not supported:** the Claude app's device shell (a Linux VM without USB), cloud
  sandboxes, Windows and Linux hosts, iPad. Wi-Fi works only when the user asks for it
  (`--udid <UDID> --allow-wifi`), and not for backups. Do not write your
  own code to work around these.
