#!/usr/bin/env bash
# Panic button — stops the watcher, kills any running bot process, clears the lock.

LABEL="com.liene_bot.shopify_watch"
LOCK_DIR="/tmp/liene_bot_shopify_watch.lock"

echo "=== LIENE BOT PANIC ==="

# 1. Unload the launchd agent so it won't fire again.
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "Watcher unloaded." || echo "Watcher unload failed (may already be stopped)."
else
  echo "Watcher not loaded."
fi

# 2. Kill any python process running liene_bot.
PIDS=$(pgrep -f "liene_bot" 2>/dev/null || true)
if [[ -n "$PIDS" ]]; then
  echo "Killing bot processes: $PIDS"
  kill $PIDS 2>/dev/null || true
  sleep 1
  # Force-kill if still alive.
  STILL=$(pgrep -f "liene_bot" 2>/dev/null || true)
  [[ -n "$STILL" ]] && kill -9 $STILL 2>/dev/null || true
  echo "Bot processes killed."
else
  echo "No bot processes found."
fi

# 3. Clear the lock dir so a fresh start won't be blocked.
if [[ -d "$LOCK_DIR" ]]; then
  rmdir "$LOCK_DIR" 2>/dev/null && echo "Lock cleared." || echo "Lock dir not empty; clear manually: $LOCK_DIR"
else
  echo "No lock present."
fi

echo "=== DONE ==="
