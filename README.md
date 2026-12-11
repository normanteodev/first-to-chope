# First-to-Chope

Be first in the Scoot staff standby queue on chopemyseat.flyscoot.com.

Drop in a screenshot (or PDF) of your Scoot itinerary. It reads the booking ref,
departure airport and departure time, shows when the queue opens (departure
minus 3 hours, in the airport's own time zone), and at that moment presses
**Retrieve Booking** for you, then goes through passenger details to get your
queue number.

> **Heads-up:** automating this may break Scoot/SIA staff travel rules and could
> risk your staff travel privileges. Check the policy before relying on it.

## Setup (once)

Needs Python 3.12 or 3.13 (not 3.14+, the OCR engine has no build for it yet) and Google Chrome.

```
cd first-to-chope
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium   # backup browser if Chrome isn't found
```

## Use it

```
python -m chope serve
```
Open http://127.0.0.1:8765, drop in the screenshot (or paste it with Ctrl/Cmd+V),
check the three fields, and press **Arm the bot**. Leave the computer on and the
terminal open. About 2 minutes before the queue opens, a Chrome window opens on
the chope page with your details filled in; at the exact second it clicks once.

Command-line versions:
```
python -m chope parse itinerary.png
python -m chope arm itinerary.png
python -m chope arm --ref ABC123 --from SIN --dep 2026-12-26T05:20
python -m chope check itinerary.png     # one retrieval now; the site replies with its opening time
```

Every run saves screenshots and a log in `~/.first-to-chope/runs/`.

## iPhone

The Mac does the choping; the iPhone is a remote control. When you start it
with the double-click launcher (or `python -m chope serve --phone`), the Mac page
shows a QR code and a 6-digit PIN. Scan it with the iPhone camera while on the
same Wi-Fi, enter the PIN once, then Share → Add to Home Screen. From then on,
tap the icon, pick the screenshot from Photos and press Arm.

The launcher installs First-to-Chope as a background service: it keeps running
after you close the window and starts by itself when the Mac restarts. Armed
chopes are saved and picked up again after a restart. The Mac must be on,
plugged in and lid open when a queue opens. "Stop First-to-Chope" turns it off.

To use the phone away from home, install Tailscale (free) on the Mac and the
iPhone with the same account; the QR code then uses the Tailscale address.

## How it stays fast and fair

- **Atomic-clock time.** Your computer's clock is corrected against NTP time
  servers (Google, Cloudflare, SG pool) twice: at start and ~2 min before.
- **Pre-loaded page.** The page is loaded, the form filled and the mouse resting
  on the button before the moment, so the shot is one click. In testing the
  request left within ~10 ms of the target.
- **No hammering.** One click at the opening second. Only if the site replies
  "not open yet" (clocks a hair apart) does it try again, at most 4 more times,
  60 ms apart.
- **Your own browser, no tricks.** It uses a normal Chrome window, doesn't call
  the site's API directly and doesn't hide that it's automated. The site has
  Akamai bot protection; if that ever blocks the bot, you'll see it in the
  window and can finish by hand.
- **Partial seats.** If there aren't enough seats for everyone on the booking,
  the site asks you to choose per passenger. The bot stops there and leaves
  that choice to you.

Options: `--lead-ms 20` fires 20 ms early; `--manual-after-retrieve` stops after
Retrieve so you finish passenger details yourself.

## Layout (for the future web/mobile app)

- `chope/itinerary.py` reads screenshots/PDFs → flights
- `chope/timing.py` time zones, queue-open time, NTP clock
- `chope/runner.py` the browser automation
- `chope/web/` the local upload page (FastAPI) — swap for a hosted front end later
