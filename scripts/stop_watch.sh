#!/usr/bin/env bash
set -euo pipefail

UID_VALUE="$(id -u)"
LABEL="com.liene_bot.shopify_watch"

if launchctl print "gui/$UID_VALUE/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$UID_VALUE/$LABEL" >/dev/null 2>&1 || true
  echo "Stopped: $LABEL"
  exit 0
fi

if [[ -f "$HOME/Library/LaunchAgents/$LABEL.plist" ]]; then
  launchctl unload "$HOME/Library/LaunchAgents/$LABEL.plist" >/dev/null 2>&1 || true
  echo "Stopped: $LABEL"
  exit 0
fi

echo "Not running: $LABEL"
