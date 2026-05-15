#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST="$ROOT/scripts/com.liene_bot.shopify_watch.plist"
LOG_DIR="$ROOT/logs"

mkdir -p "$LOG_DIR"

UID_VALUE="$(id -u)"
LABEL="com.liene_bot.shopify_watch"

if launchctl print "gui/$UID_VALUE/$LABEL" >/dev/null 2>&1; then
  echo "Already running: $LABEL"
  exit 0
fi

if launchctl bootstrap "gui/$UID_VALUE" "$PLIST" >/dev/null 2>&1; then
  launchctl enable "gui/$UID_VALUE/$LABEL" >/dev/null 2>&1 || true
  echo "Started: $LABEL"
  exit 0
fi

launchctl load "$PLIST"
echo "Started: $LABEL"
