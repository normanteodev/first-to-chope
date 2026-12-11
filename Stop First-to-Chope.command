#!/bin/bash
# Turns First-to-Chope off (cancels any waiting chopes until you start it again).
launchctl bootout "gui/$(id -u)/com.firsttochope.app" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/com.firsttochope.app.plist"
sudo -n /usr/bin/pmset -a disablesleep 0 2>/dev/null
echo "First-to-Chope is stopped. Double-click Start First-to-Chope to turn it back on."
read -p "Press Enter to close"
