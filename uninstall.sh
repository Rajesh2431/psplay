#!/usr/bin/env bash
# PSPlay uninstaller: removes only files PSPlay installed (listed in its manifest).
# Preferences, logs and cache are kept unless --purge is given.
set -euo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
DATA="$DATA_HOME/psplay"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/psplay"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/psplay"
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/psplay"
RUNTIME="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/psplay"
RC_MARK="# added by PSPlay installer"
PURGE=0; YES=0
for a in "$@"; do case "$a" in --purge) PURGE=1 ;; -y|--yes) YES=1 ;; esac; done

echo "PSPlay uninstaller"
if [ -x "$HOME/.local/bin/psplay" ] && "$HOME/.local/bin/psplay" --status >/dev/null 2>&1; then
  "$HOME/.local/bin/psplay" --stop || true
fi

if [ ! -f "$DATA/manifest.txt" ]; then
  echo "No manifest at $DATA/manifest.txt - nothing to remove (PSPlay not installed by install.sh)."
  exit 1
fi

while IFS= read -r entry; do
  [ -n "$entry" ] || continue
  case "$entry" in
    rc:*)
      rc="${entry#rc:}"
      if [ -f "$rc" ] && grep -qF "$RC_MARK" "$rc"; then
        cp -p "$rc" "$rc.psplay-uninstall-bak-$(date +%Y%m%d-%H%M%S)"
        grep -vF "$RC_MARK" "$rc" > "$rc.psplay-tmp" && cat "$rc.psplay-tmp" > "$rc" && rm -f "$rc.psplay-tmp"
        echo "removed PATH line from $rc (backup kept)"
      fi ;;
    "$HOME"/*|"$DATA_HOME"/*)
      [ -e "$entry" ] || continue
      # the launcher is only removed if it is still ours (someone may have replaced it)
      if [ "$entry" = "$HOME/.local/bin/psplay" ] && ! grep -q 'PSPLAY-LAUNCHER' "$entry"; then
        echo "kept $entry (not a PSPlay launcher anymore)"; continue
      fi
      rm -f -- "$entry" && echo "removed $entry" ;;
    *) echo "skipping unexpected manifest entry: $entry" ;;
  esac
done < "$DATA/manifest.txt"

rm -rf -- "$DATA" "$RUNTIME"
echo "removed $DATA"
command -v update-desktop-database >/dev/null && update-desktop-database -q "$DATA_HOME/applications" 2>/dev/null || true

if [ $PURGE -eq 0 ] && [ $YES -eq 0 ] && [ -t 0 ]; then
  read -r -p "Also delete preferences, logs and cache ($CONFIG, $STATE, $CACHE)? [y/N] " ans
  [[ "$ans" =~ ^[Yy]$ ]] && PURGE=1
fi
if [ $PURGE -eq 1 ]; then
  rm -rf -- "$CONFIG" "$CACHE" "$STATE"
  echo "removed preferences, logs and cache"
else
  echo "kept $CONFIG, $STATE, $CACHE"
fi
echo "PSPlay uninstalled. Screenshots in ~/Pictures/PSPlay were left in place."
