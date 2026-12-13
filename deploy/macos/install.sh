#!/bin/bash
# Install (or reinstall) the daily Paper LaunchAgent for the current user.
#   deploy/macos/install.sh            install and start
#   deploy/macos/install.sh --remove   stop and remove
set -euo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
LABEL="com.ainvest.daily-paper"
TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$TARGET"
  echo "removed $LABEL"
  exit 0
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/ainvest"
sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" \
  "$REPO/deploy/macos/$LABEL.plist" >"$TARGET"
plutil -lint "$TARGET" >/dev/null
launchctl bootstrap "$DOMAIN" "$TARGET"
echo "installed $LABEL (runs every 30 minutes; works once per trading day after 10:00 ET)"
