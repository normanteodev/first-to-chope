#!/bin/bash
# Double-click (first time: right-click > Open). Installs or updates
# First-to-Chope and runs it in the background, also after a restart.
set -u
SRC="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/Library/Application Support/First-to-Chope"
LABEL="com.firsttochope.app"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/.first-to-chope/server.log"
fail() { echo ""; echo "$1"; read -p "Press Enter to close"; exit 1; }
# Clear the "downloaded from the internet" flag so macOS stops warning about these files.
xattr -dr com.apple.quarantine "$SRC" 2>/dev/null

# The screenshot reader needs Python 3.12 or 3.13.
PY=""
for v in 3.13 3.12; do
  for c in "python$v" "/Library/Frameworks/Python.framework/Versions/$v/bin/python$v"; do
    if command -v "$c" >/dev/null 2>&1; then PY="$(command -v "$c")"; break 2; fi
  done
done
[ -z "$PY" ] && fail "Please install Python 3.13 from https://www.python.org/downloads/macos/ and try again."

echo "Installing First-to-Chope…"
mkdir -p "$APP" "$HOME/.first-to-chope" "$HOME/Library/LaunchAgents"
echo "$SRC" > "$HOME/.first-to-chope/source_dir"   # lets the app icon find this folder
rm -rf "$APP/chope"
cp -R "$SRC/chope" "$SRC/requirements.txt" "$APP/" || fail "Couldn't copy the app files."

if [ ! -x "$APP/.venv/bin/python" ]; then
  "$PY" -m venv "$APP/.venv" || fail "Couldn't set up Python."
fi
if ! cmp -s "$APP/requirements.txt" "$APP/.venv/installed.txt"; then
  echo "Downloading what it needs (a few minutes the first time)…"
  "$APP/.venv/bin/pip" install --upgrade pip >/dev/null
  "$APP/.venv/bin/pip" install -r "$APP/requirements.txt" || fail "Download failed. Check the internet connection (try your hotspot) and run this again."
  "$APP/.venv/bin/python" -m playwright install chromium || true
  cp "$APP/requirements.txt" "$APP/.venv/installed.txt"
fi

# One-time: let the app wake the Mac before a chope and keep it awake with the
# lid shut, using Apple's power tool (pmset) only.
if ! sudo -n /usr/bin/pmset -g >/dev/null 2>&1; then
  echo ""
  echo "Let First-to-Chope wake your Mac before each chope, even asleep with the lid shut?"
  echo "It only gets permission to change power settings. Your Mac password is asked once."
  read -p "Allow? (y/n) " yn
  if [ "$yn" = "y" ] || [ "$yn" = "Y" ]; then
    RULE="$(id -un) ALL=(root) NOPASSWD: /usr/bin/pmset"
    TMP="$(mktemp)"; echo "$RULE" > "$TMP"
    if sudo visudo -cf "$TMP" >/dev/null && sudo install -m 0440 -o root -g wheel "$TMP" /etc/sudoers.d/first-to-chope; then
      echo "Done."
    else
      echo "Skipped (that didn't work). The bot still works while the Mac is awake."
    fi
    rm -f "$TMP"
  fi
fi

# Stop any older copy (including one left in a Terminal window).
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
lsof -ti tcp:8765 | xargs kill 2>/dev/null
sleep 1

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$APP/.venv/bin/python</string><string>-m</string><string>chope</string><string>serve</string><string>--phone</string>
  </array>
  <key>WorkingDirectory</key><string>$APP</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PL
launchctl bootstrap "gui/$(id -u)" "$PLIST" || fail "Couldn't start it in the background."

for i in $(seq 1 30); do
  curl -s -o /dev/null http://127.0.0.1:8765/ && break
  sleep 1
done
open http://127.0.0.1:8765
echo ""
echo "First-to-Chope is running in the background and will start by itself after a restart."
echo "You can close this window."
