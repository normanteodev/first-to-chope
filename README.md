# First-to-Chope

Gets me first in the Scoot staff standby queue (chopemyseat.flyscoot.com).

Upload a screenshot of the booking (Scoot itinerary, Scoot email, myIDTravel page or email).
It reads the ref, airport and time, works out when the queue opens (3h before departure),
and presses Retrieve the moment it opens. Usually within 2 ms.

## Setup

Mac, Python 3.12/3.13 and Chrome.

1. Double-click `Start First-to-Chope.command` once (answer `y` so it can wake the Mac).
2. Drag `First-to-Chope.app` to the Dock. Click it to open the page from then on.

It runs in the background and survives restarts. `Stop First-to-Chope.command` turns it off.

## Phone

- Page has a QR code + PIN. Scan on the same Wi-Fi, then Add to Home Screen.
- Alerts go to the free ntfy app (topic is on the page): 1 day, 1 hour, 5 min before, and the result.

## Things to know

- Mac has to be on (asleep is ok) and plugged in or charged. Not shut down.
- Lid shut is fine. It schedules wake-ups through `pmset` and keeps the Mac awake
  with the lid closed from ~20 min before each chope, plus a few min around each heads-up.
  Then it goes back to normal sleep.
- Needs internet at chope time (known Wi-Fi or hotspot). Mac in a bag with no Wi-Fi = no chope.
- About 90 s before, a Chrome window pops up. Leave it.
- Logs and screenshots of every run: `~/.first-to-chope/runs/`

## Code

- `chope/itinerary.py` reads the screenshots
- `chope/timing.py` time zones and clock sync
- `chope/runner.py` the browser part
- `chope/web/` the page
