# First-to-Chope

Gets me first in the Scoot staff standby queue (chopemyseat.flyscoot.com).

Give it a screenshot or PDF of the booking (Scoot itinerary, Scoot email, myIDTravel page or email).
It reads the ref, airport and time, works out when the queue opens (3h before departure,
in the departing airport's time zone) and presses Retrieve the moment it opens. Usually within 2 ms.

## Setup

Mac, Python 3.12/3.13 and Chrome.

1. Double-click `Start First-to-Chope.command` once (answer `y` so it can wake the Mac).
2. Drag `First-to-Chope.app` to the Dock. Click it to open the page from then on.
   After an update, click it again to install.
3. On your phone, get the free [ntfy](https://apps.apple.com/app/ntfy/id1625396347) app
   ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)), allow notifications,
   tap + and subscribe to the topic shown on the page under "Alerts on your iPhone".
   Hit "Send a test alert" to check.

It runs in the background and survives restarts. `Stop First-to-Chope.command` turns it off.

## Adding a booking

- On the Mac: drop it on the page.
- Phone at home: scan the QR on the page (same Wi-Fi only), enter the PIN, Add to Home Screen.
- Anywhere else: save it into iCloud Drive > First-to-Chope (Files app). The Mac picks it up
  within a minute and moves it into Added (or Not added). Deleting it after is fine.

## Alerts

- 1 day, 1 hour and 5 min before, then the result. Each one ends with the Mac's battery.
- Pings you to plug in the Mac at 20% and 10%, only when a chope is within 12 hours.
- Make a folder called Status in iCloud Drive > First-to-Chope to get the battery and next chopes.

## Things to know

- Mac has to be on (asleep is ok) and plugged in or charged. Not shut down.
- Lid shut is fine for chopes. It wakes the Mac through `pmset` and keeps it awake
  from ~20 min before each chope, plus a few min around each heads-up.
- But a sleeping Mac won't see iCloud bookings or Status until its next wake-up. Away for a while:
  lid open, plugged in, Battery > Options > "Prevent automatic sleeping on power adapter
  when the display is off", and Charge Limit at 80% to go easy on the battery.
- Needs internet at chope time. Mac in a bag with no Wi-Fi = no chope.
- About 90 s before, a Chrome window pops up. Leave it.
- Logs and screenshots of every run: `~/.first-to-chope/runs/`

## Code

- `chope/itinerary.py` reads the screenshots and PDFs
- `chope/timing.py` time zones and clock sync
- `chope/runner.py` the browser part
- `chope/notify.py` phone alerts, battery, wake-ups
- `chope/web/` the page, iCloud inbox
