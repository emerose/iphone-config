#!/usr/bin/env bash
# Install the iphone-config skill for Claude Code by symlinking it into
# ~/.claude/skills/iphone-config. Safe to run again.
#
#   tools/install.sh              link (or relink) the skill
#   tools/install.sh --uninstall  remove the link
#
# Never overwrites or removes a real file or directory at the target.
set -euo pipefail

usage() { echo "usage: $0 [--uninstall]" >&2; exit 2; }

action=install
case "${1:-}" in
  "") ;;
  --uninstall) action=uninstall ;;
  -h|--help) echo "usage: $0 [--uninstall]"; exit 0 ;;
  *) usage ;;
esac
[ $# -le 1 ] || usage

repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo/skill/iphone-config"
dest_dir="$HOME/.claude/skills"
dest="$dest_dir/iphone-config"

if [ "$action" = uninstall ]; then
  if [ -L "$dest" ]; then
    rm "$dest"
    echo "Removed $dest"
  elif [ -e "$dest" ]; then
    echo "error: $dest is not a symlink; not removing it." >&2
    exit 1
  else
    echo "Nothing to remove at $dest"
  fi
  exit 0
fi

[ -d "$src" ] || { echo "error: skill not found at $src" >&2; exit 1; }

if [ -L "$dest" ]; then
  current="$(readlink "$dest")"
  if [ "$current" = "$src" ]; then
    echo "Already installed: $dest -> $src"
    exit 0
  fi
  ln -sfn "$src" "$dest"
  echo "Replaced $dest -> $current with $dest -> $src"
  exit 0
fi

if [ -e "$dest" ]; then
  echo "error: $dest exists and is not a symlink; move it away and run again." >&2
  exit 1
fi

mkdir -p "$dest_dir"
ln -s "$src" "$dest"
echo "Linked $dest -> $src"
echo "Next: in Claude Code on this Mac, plug in the iPhone and ask it to run 'scripts/iphone doctor'."
