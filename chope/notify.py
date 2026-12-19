"""Alerts (Mac + iPhone) and power control (wake / stay awake with lid shut).

iPhone alerts use ntfy (free app). Each install gets its own random, secret
topic name; only short, name-free text is sent: e.g. "TR100 26 Dec: Queue #1".

Power control needs a one-time permission, set up by the launcher, that lets
this app run `pmset` (Apple's power tool) without a password.
"""
from __future__ import annotations

import os
import platform
import secrets
import subprocess
import urllib.request
from datetime import datetime
from pathlib import Path

HOME = Path.home() / ".first-to-chope"
TOPIC_FILE = HOME / "ntfy_topic"
IS_MAC = platform.system() == "Darwin"


def topic() -> str:
    HOME.mkdir(parents=True, exist_ok=True)
    if not TOPIC_FILE.exists():
        # Own short tag per install, so two people's alerts never mix.
        TOPIC_FILE.write_text("firsttochope-" + secrets.token_hex(3))
    return TOPIC_FILE.read_text().strip()


def battery_level() -> tuple[int, str] | None:
    """(percent, state) from macOS, e.g. (82, "discharging"). None if unknown."""
    if not IS_MAC:
        return None
    try:
        import re
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"(\d+)%;\s*([a-zA-Z ]+?);", out)
        if not m:
            return None
        return int(m.group(1)), m.group(2).strip().lower()
    except Exception:
        return None


def battery() -> str:
    """The Mac's battery, e.g. "Mac 🔋 82% charging". Empty if unknown."""
    b = battery_level()
    if not b:
        return ""
    pct, state = b
    icon = "🪫" if pct <= 20 and state == "discharging" else "🔋"
    note = {"charging": " charging", "charged": " full", "finishing charge": " charging",
            "ac attached": " plugged in"}.get(state, "")
    return f"Mac {icon} {pct}%{note}"


def push(title: str, message: str, urgent: bool = False) -> tuple[bool, str]:
    """Send to the ntfy app on the phone. Sent as JSON so emoji and any
    characters work (plain HTTP headers can't carry them)."""
    import json
    batt = battery()
    if batt:
        message = f"{message}\n{batt}"
    body = json.dumps({"topic": topic(), "title": title, "message": message,
                       "priority": 5 if urgent else 4, "tags": ["airplane"]}).encode()
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
        return True, "Sent to your phone."
    except Exception as e:
        return False, f"Couldn't reach the phone alert service ({e})."


def notify(title: str, message: str, urgent: bool = False) -> bool:
    """Best effort: never raises. Returns True if the phone alert went out."""
    if IS_MAC:
        try:
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                           timeout=5, capture_output=True)
        except Exception:
            pass
    if os.environ.get("CHOPE_NO_PUSH") == "1":
        return False
    ok, _ = push(title, message, urgent)
    if not ok:  # one retry, e.g. Wi-Fi still reconnecting after a wake
        import time
        time.sleep(3)
        ok, _ = push(title, message, urgent)
    return ok


# ------------------------------------------------------------ power

def _pmset(*args: str) -> bool:
    if not IS_MAC:
        return False
    try:
        r = subprocess.run(["sudo", "-n", "/usr/bin/pmset", *args], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def power_ready() -> bool:
    """True when the one-time pmset permission is in place."""
    return _pmset("-g") if IS_MAC else False


def schedule_wake(at_local: datetime) -> bool:
    """Wake the Mac at this time (local), even with the lid shut."""
    return _pmset("schedule", "wake", at_local.strftime("%m/%d/%y %H:%M:%S"))


def stay_awake_lid_closed(on: bool) -> bool:
    """While on, closing the lid doesn't put the Mac to sleep."""
    return _pmset("-a", "disablesleep", "1" if on else "0")


# ------------------------------------------------------------ Apple Reminders

def add_reminder(title: str, due_local: datetime, alert_minutes_before: int = 3) -> tuple[bool, str]:
    """Add a reminder to the Mac's Reminders app (syncs to the iPhone via iCloud).
    Dates are set field by field so the Mac's language settings don't matter."""
    if not IS_MAC:
        return False, "Reminders needs a Mac"
    from datetime import timedelta
    alert = due_local - timedelta(minutes=alert_minutes_before)

    def as_script(var, d):
        return (f"set {var} to current date\n"
                f"set day of {var} to 1\n"
                f"set year of {var} to {d.year}\n"
                f"set month of {var} to {d.month}\n"
                f"set day of {var} to {d.day}\n"
                f"set time of {var} to {d.hour * 3600 + d.minute * 60 + d.second}\n")

    esc = title.replace("\\", "\\\\").replace('"', '\\"')
    script = (as_script("dueD", due_local) + as_script("alertD", alert) +
              'tell application "Reminders"\n'
              '  tell default list\n'
              f'    make new reminder with properties {{name:"{esc}", due date:dueD, remind me date:alertD}}\n'
              '  end tell\n'
              'end tell\n')
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return True, "Added to Reminders"
        err = (r.stderr or "").strip()
        if "-1743" in err or "not allowed" in err.lower():
            return False, "Allow access: System Settings → Privacy & Security → Automation (or Reminders), turn on Reminders for python"
        return False, err[:160] or "Couldn't add the reminder"
    except Exception as e:
        return False, str(e)[:160]
