# iphone-config

A Claude skill, with Python helpers, for inspecting and configuring a USB-connected iPhone from a Mac.

What it does:

- **Home Screen:** reads the layout, audits it, drafts a new one, checks it and previews it as HTML with real icons, scores it against how often you use each app, and applies it only after you have seen the change and said yes. The old layout is saved first, so any change can be undone.
- **Apps:** lists apps with categories, placement and sizes, finds the ones you have not opened lately, and removes the ones you pick.
- **Device basics:** device info, rename, language, region format, 12 or 24-hour time, AssistiveTouch, battery health and restart.
- **Profiles:** audits configuration profiles (certificates, device management and VPNs pointed out), sends a Wi-Fi profile whose password the helper reads from your own terminal or the Mac's keychain, never through the agent, and removes a profile.
- **Backup and files:** backs the phone up into the helpers' own folder on the Mac, with progress, and copies files from apps that share them and from the camera roll.
- **Diagnostics:** lists and copies crash reports, and captures the live log.

Every change to the phone is shown first and made only after your yes. Apart from removing an app you picked, nothing deletes anything on the phone. Erasing, passcode changes, restoring a backup and the like are left out on purpose.

## How it works

The helpers use [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3) to talk to the phone over the same USB pairing Finder uses. Nothing is installed on the phone. The agent calls a small CLI that prints one JSON object per command; prose guides in the skill tell it which commands to run and where to stop for confirmation.

## Docs

- [docs/SPEC.md](docs/SPEC.md): what the skill does, how it reaches the phone, the helper commands and the safety rules.
- [docs/ROADMAP.md](docs/ROADMAP.md): future work.
- [docs/device-checklists.md](docs/device-checklists.md): how to check the helpers on a real phone.
- [docs/raw-icon-state.md](docs/raw-icon-state.md): the raw Home Screen format.

## Requirements

- macOS, Python 3.11+, `uv` recommended.
- Claude Code running on the Mac. The Claude app's device shell is a Linux VM and cannot reach USB.
- An iPhone, unlocked and trusted, on a USB data cable. Tested on iOS 27; `doctor` warns below iOS 26.

## Install

```sh
git clone <this repo> && cd iphone-config
tools/install.sh               # symlinks skill/iphone-config into ~/.claude/skills/iphone-config
tools/install.sh --uninstall   # removes the symlink
```

The script is idempotent and refuses to replace anything at the target that is not a symlink.

First run: plug the iPhone in, unlock it, and ask Claude Code to check it. The skill always starts with

```sh
skill/iphone-config/scripts/iphone doctor
```

which reports the device, trust and lock state, with a fix for each problem. If the phone asks "Trust This Computer?", tap Trust. The first command builds a private Python environment with the first of `python3.13`, `python3.12`, `python3.11` or `python3` that is 3.11 or later (or uses `uv` in a repo checkout); if none is, it stops with `LIBRARY_MISSING` and builds nothing. The first preview fetches every icon (often several hundred), which can take up to a minute; later previews use the cache.

Usage-based scoring ("most-used apps first") reads Screen Time data synced to the Mac. It needs **Full Disk Access** for the app that runs the commands (Terminal, iTerm or Claude; in the Claude desktop app, also the separate "claude" helper): System Settings > Privacy & Security > Full Disk Access, then restart that app. On the phone, Settings > Screen Time > Share Across Devices must be on. Without it, everything else still works; the skill says usage is unavailable and continues without scores.

## Development

```sh
uv sync
uv run pytest          # offline tests; no phone needed
uv run ruff check .
uv run ruff format --check .
```

Tests and skill evals run against a fake phone built from synthetic fixtures (`tools/make_fixture.py`). For evals, set `IPHONECTL_FAKE_DEVICE` to a directory under `tests/fixtures/` and `IPHONECTL_HOME` to a temp dir (see the `notes` in `skill/iphone-config/evals/evals.json`). Checks on a real phone follow [docs/device-checklists.md](docs/device-checklists.md), spare phone first.

## Licence

[MIT](LICENSE).
