"""Small local web app: drop in an itinerary, see when the queue opens, arm the bot.

Run with:  python -m chope serve   then open http://127.0.0.1:8765
All logic lives in chope.itinerary / chope.timing / chope.runner, so this
layer can be swapped for a hosted web or mobile front end later.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import secrets
import shutil
import socket

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from ..itinerary import parse_file
from .. import notify as nt
from ..runner import Job, Runner
from ..timing import TrueClock, airport_tz, queue_window

app = FastAPI(title="First-to-Chope")
JOBS: dict[str, dict] = {}
HERE = Path(__file__).parent
INDEX = (HERE / "index.html").read_text()
PORT = 8765

# ------------------------------------------------------------ phone access
# Requests from this Mac itself are always let in. Anything else (your
# iPhone on the same Wi-Fi) must know the PIN once; it's then remembered.
PIN_FILE = Path.home() / ".first-to-chope" / "pin"


def _pin() -> str:
    PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not PIN_FILE.exists():
        PIN_FILE.write_text(f"{secrets.randbelow(10**6):06d}")
    return PIN_FILE.read_text().strip()


PIN = _pin()
OPEN_PATHS = {"/login", "/manifest.webmanifest", "/icon.png"}

LOGIN = """<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>First-to-Chope</title><style>body{font:17px system-ui;background:#faf8f2;display:grid;place-items:center;height:90vh}
form{background:#fff;border:1px solid #e4e1d8;border-radius:12px;padding:24px;text-align:center}
input{font-size:28px;width:7em;text-align:center;letter-spacing:.2em;padding:8px;border:1px solid #ccc;border-radius:8px}
button{margin-top:14px;font:inherit;padding:10px 22px;border-radius:8px;background:#1b1b1b;color:#fff;border:0}</style></head>
<body><form method="post" action="/login"><p>Enter the PIN shown on your Mac</p>
<input name="pin" inputmode="numeric" maxlength="6" autofocus><br><button>Open</button>%s</form></body></html>"""


def _is_local(request: Request) -> bool:
    return (request.client.host if request.client else "") in ("127.0.0.1", "::1", "localhost")


@app.middleware("http")
async def pin_gate(request: Request, call_next):
    if _is_local(request) or request.url.path in OPEN_PATHS or request.cookies.get("chope_pin") == PIN:
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "PIN needed"}, status_code=401)
    return HTMLResponse(LOGIN % "")


_BAD = {"count": 0, "until": 0.0}


@app.post("/login")
def login(pin: str = Form(...)):
    import time
    if time.time() < _BAD["until"]:
        return HTMLResponse(LOGIN % "<p style='color:#b00020'>Too many tries. Wait 10 minutes.</p>", status_code=429)
    if not secrets.compare_digest(pin.strip(), PIN):
        _BAD["count"] += 1
        if _BAD["count"] >= 10:
            _BAD.update(count=0, until=time.time() + 600)
        return HTMLResponse(LOGIN % "<p style='color:#b00020'>Wrong PIN</p>", status_code=401)
    _BAD["count"] = 0
    r = RedirectResponse("/", status_code=303)
    r.set_cookie("chope_pin", PIN, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax")
    return r


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except Exception:
        return None


@app.get("/api/phone")
def phone(request: Request):
    if not _is_local(request) or not getattr(app.state, "phone", False):
        return {"enabled": False}
    ts = _tailscale_ip()
    ip = ts or _lan_ip()
    if not ip:
        return {"enabled": False}
    url = f"http://{ip}:{PORT}/"
    import io
    import qrcode
    import qrcode.image.svg
    buf = io.BytesIO()
    qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8).save(buf)
    return {"enabled": True, "url": url, "pin": PIN, "anywhere": bool(ts), "qr_svg": buf.getvalue().decode()}


def _tailscale_ip() -> str | None:
    for exe in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=3)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.split()[0]
        except Exception:
            continue
    return None


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "First-to-Chope", "short_name": "Chope", "start_url": "/", "display": "standalone",
        "background_color": "#faf8f2", "theme_color": "#1f5f4a",
        "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}],
    }, media_type="application/manifest+json")


@app.get("/icon.png")
def icon():
    return FileResponse(HERE / "icon.png", media_type="image/png")


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX


def _window(origin: str, departure_local: str) -> dict:
    return queue_window(origin, departure_local).describe()


@app.post("/api/parse")
async def parse(file: UploadFile = File(...)):
    suffix = Path(file.filename or "x.png").suffix or ".png"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(await file.read())
    try:
        flights = await asyncio.to_thread(parse_file, tmp.name)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    if not flights:
        raise HTTPException(422, "Couldn't find a flight in that file. Fill the fields in by hand.")
    out = []
    for f in flights:
        d = f.to_dict()
        d["last_name"] = last_name_of(f.passengers)
        try:
            d["window"] = _window(f.origin, f.departure_local)
        except ValueError as e:
            d["window_error"] = str(e)
        out.append(d)
    return {"flights": out}


TITLES = {"MR", "MRS", "MS", "MISS", "MSTR", "MDM", "DR", "MX"}


def last_name_of(passengers: list[str]) -> str:
    """'Mr Tan Ah Kow' -> 'Kow' (Scoot lists the family name last)."""
    for p in passengers or []:
        words = [w for w in p.replace(",", " ").split() if w.upper().strip(".") not in TITLES]
        if words:
            return words[-1]
    return ""


class FlightIn(BaseModel):
    booking_ref: str
    origin: str
    departure_local: str  # "2026-12-26T05:20"
    lead_ms: int = 0
    auto_continue: bool = True
    # shown in the app only
    flight_no: str = ""
    destination: str | None = None
    passengers: list[str] = []
    last_name: str = ""  # any passenger's last name; Scoot's form asks for it


@app.post("/api/window")
def window(f: FlightIn):
    try:
        return _window(f.origin, f.departure_local)
    except ValueError as e:
        raise HTTPException(422, str(e))


# ------------------------------------------------------------ armed runs
# Saved to disk so they survive a restart of the Mac or the app.
JOBS_FILE = Path.home() / ".first-to-chope" / "jobs.json"
JOBS: dict[str, dict] = {}
ACTIVE = {"waiting", "warming", "armed", "continuing", "pending"}


def _save():
    keep = []
    for rec in JOBS.values():
        keep.append({k: v for k, v in rec.items() if k not in ("runner", "task")})
    JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    JOBS_FILE.write_text(json.dumps(keep, indent=2))


def _start(rec: dict):
    f = FlightIn(**rec["flight"])
    w = queue_window(f.origin, f.departure_local)

    def on_status(msg):
        rec["log"] = (rec.get("log", []) + [msg])[-40:]
        _sync(rec)

    dep = datetime.fromisoformat(f.departure_local)
    label = " ".join(x for x in (f.flight_no, f"{f.origin}-{f.destination}" if f.destination else f.origin,
                                 dep.strftime("%-d %b")) if x)
    if rec.get("test"):
        label = "Lid-shut test"
    runner = Runner(Job(booking_ref=f.booking_ref, origin=f.origin, opens_utc=w.opens_utc, label=label,
                        last_name=f.last_name.strip() or last_name_of(f.passengers),
                        lead_ms=f.lead_ms, auto_continue=f.auto_continue, dry_run=bool(rec.get("test"))),
                    on_status=on_status)
    rec["runner"] = runner
    rec["status"] = "waiting"

    async def go():
        try:
            res = await runner.run()
            rec["status"] = "done" if res.ok else "failed"
        except asyncio.CancelledError:
            rec["status"] = "cancelled"
            raise
        except Exception as e:  # keep the app alive whatever happens
            rec["status"], rec["message"] = "failed", str(e)
        finally:
            _sync(rec)

    rec["task"] = asyncio.create_task(go())


def _sync(rec: dict):
    r = rec.get("runner")
    if r:
        res = r.result
        if rec["status"] not in ("done", "failed", "cancelled"):
            rec["status"] = res.stage if res.stage != "pending" else "waiting"
        rec.update(queue_number=res.queue_number, message=res.message or rec.get("message", ""),
                   fired_at_utc=res.fired_at_utc, retrieval_ms=res.retrieval_ms, attempts=res.attempts,
                   after_open_ms=res.after_open_ms)
        if rec["status"] == "done" and res.ok and not rec.get("test") and res.after_open_ms is not None:
            _record(rec)
    _save()


RECORD_FILE = Path.home() / ".first-to-chope" / "record.json"


def _record(rec: dict):
    """Remember the latest real chope's speed for the headline."""
    try:
        RECORD_FILE.write_text(json.dumps({
            "after_open_ms": rec["after_open_ms"], "ref": rec["flight"]["booking_ref"],
            "queue": rec.get("queue_number"), "when_utc": rec.get("fired_at_utc")}))
    except Exception:
        pass


def _updated() -> str:
    """When this copy of the app was last updated: newest file in it."""
    root = Path(__file__).resolve().parent.parent
    newest = max(f.stat().st_mtime for f in root.rglob("*") if f.is_file() and "__pycache__" not in f.parts)
    return datetime.fromtimestamp(newest, timezone.utc).isoformat()


@app.on_event("startup")
async def _restore():
    # Undo any "stay awake with the lid shut" left on by a run that was
    # interrupted (restart, crash). Runs that need it switch it back on.
    nt.stay_awake_lid_closed(False)
    if not JOBS_FILE.exists():
        return
    for rec in json.loads(JOBS_FILE.read_text()):
        JOBS[rec["id"]] = rec
        if not rec["flight"].get("last_name"):  # saved before Scoot asked for it
            rec["flight"]["last_name"] = last_name_of(rec["flight"].get("passengers", [])).upper()
        if rec.get("status") in ACTIVE:
            opens = datetime.fromisoformat(rec["window"]["queue_opens_utc"])
            if opens > datetime.now(timezone.utc) + timedelta(seconds=30):
                _start(rec)
            else:
                rec["status"], rec["message"] = "missed", "The app wasn't running when the queue opened."
    _save()


@app.on_event("startup")
async def _start_background():
    asyncio.create_task(_background())


async def _arm(f: FlightIn) -> dict:
    f.booking_ref, f.origin = f.booking_ref.strip().upper(), f.origin.strip().upper()
    f.last_name = (f.last_name.strip() or last_name_of(f.passengers)).upper()
    try:
        w = queue_window(f.origin, f.departure_local)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if w.opens_utc <= datetime.now(timezone.utc) + timedelta(seconds=30):
        raise HTTPException(409, "The queue for this flight is already open. Chope it by hand now.")
    for rec in JOBS.values():
        if rec["flight"]["booking_ref"] == f.booking_ref and rec["status"] in ACTIVE:
            raise HTTPException(409, "This booking is already set to chope.")
    rec = {"id": uuid.uuid4().hex[:8], "flight": f.model_dump(), "window": w.describe(),
           "status": "waiting", "log": [], "message": ""}
    JOBS[rec["id"]] = rec
    _start(rec)
    rec["reminder"], rec["reminder_msg"] = await asyncio.to_thread(_add_reminder, rec)
    _save()
    return rec


@app.post("/api/arm")
async def arm(f: FlightIn):
    return _public(await _arm(f))


# ------------------------------------------------------------ background checks
# Inbox: a booking file saved to iCloud Drive > First-to-Chope (e.g. from your
# phone while you're away) is read and set to chope, and the phone is told
# what happened. ~/.first-to-chope/inbox works the same way.
INBOX = Path.home() / ".first-to-chope" / "inbox"
ICLOUD = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
INBOX_TYPES = {".pdf", ".png", ".jpg", ".jpeg", ".heic", ".webp"}


def _inboxes() -> list[Path]:
    dirs = [INBOX]
    if ICLOUD.is_dir():
        dirs.append(ICLOUD / "First-to-Chope")
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    return [d for d in dirs if d.is_dir()]


async def _inbox_once():
    for box in _inboxes():
        for path in sorted(box.iterdir()):
            if path.name.endswith(".icloud"):  # not downloaded yet: ask for it
                try:
                    subprocess.run(["brctl", "download", str(path)], capture_output=True, timeout=10)
                except Exception:
                    pass
                continue
            if path.is_file() and path.suffix.lower() in INBOX_TYPES and not path.name.startswith("."):
                await _take(path)


_TRIES: dict[str, int] = {}


def _local_copy(path: Path) -> Path:
    """Copy to a temp file first. A file that iCloud hasn't fully downloaded
    yet can't be read; ask iCloud for it and raise so we try again later."""
    try:
        data = path.read_bytes()
    except OSError:
        try:
            subprocess.run(["brctl", "download", str(path)], capture_output=True, timeout=10)
        except Exception:
            pass
        raise
    tmp = Path(tempfile.mkdtemp()) / ("booking" + path.suffix.lower())
    tmp.write_bytes(data)
    return tmp


async def _take(path: Path):
    if datetime.now().timestamp() - path.stat().st_mtime < 5:
        return  # still being copied in
    lines, ok = [], False
    try:
        local = await asyncio.to_thread(_local_copy, path)
    except OSError as e:
        _TRIES[path.name] = _TRIES.get(path.name, 0) + 1
        if _TRIES[path.name] < 20:  # about 10 min of waiting for iCloud
            return
        local, lines = None, [f"Couldn't open {path.name} ({e})."]
    _TRIES.pop(path.name, None)
    flights = []
    if local:
        try:
            flights = await asyncio.to_thread(parse_file, str(local))
        except Exception as e:
            lines = [f"Couldn't read {path.name} ({type(e).__name__}: {e})."]
        finally:
            shutil.rmtree(local.parent, ignore_errors=True)
    if not flights and not lines:
        lines = [f"Couldn't find a flight in {path.name}."]
    for fl in flights:
        d = fl.to_dict()
        d["last_name"] = last_name_of(d.get("passengers", []))
        name = f"{d['booking_ref']} {d['flight_no']} {d['origin']}-{d.get('destination') or ''}".strip(" -")
        try:
            rec = await _arm(FlightIn(**{k: v for k, v in d.items() if k in FlightIn.model_fields}))
            ok = True
            opens = datetime.fromisoformat(rec["window"]["queue_opens_utc"]).astimezone(airport_tz(d["origin"]))
            lines.append(f"{name}: set. Chopes {opens:%a %-d %b, %H:%M} {d['origin']} time. "
                         f"Last name: {d['last_name'] or 'none found, add it on the page'}.")
        except HTTPException as e:
            lines.append(f"{name}: {e.detail}")
        except Exception as e:
            lines.append(f"{name}: {e}")
    dest = path.parent / ("Added" if ok else "Not added")
    dest.mkdir(exist_ok=True)
    try:
        path.rename(dest / path.name)
    except Exception:
        path.unlink(missing_ok=True)
    nt.notify("📥 Booking added" if ok else "⚠️ Booking not added", "\n".join(lines), urgent=not ok)


LOW_BATT = (20, 10)  # warn once at each of these, until it's plugged in again
_batt_warned: set[int] = set()


def _battery_once():
    b = nt.battery_level()
    if not b:
        return
    pct, state = b
    if state != "discharging":
        _batt_warned.clear()
        return
    # Only bother you when a chope is coming up within 12 hours.
    soon = [r for r in JOBS.values() if r.get("status") in ACTIVE and not r.get("test")]
    if not soon:
        return
    nxt = min(soon, key=lambda r: r["window"]["queue_opens_utc"])
    if datetime.fromisoformat(nxt["window"]["queue_opens_utc"]) - datetime.now(timezone.utc) > timedelta(hours=12):
        return
    due = [t for t in LOW_BATT if pct <= t and t not in _batt_warned]
    if not due:
        return
    _batt_warned.update(t for t in LOW_BATT if pct <= t)
    msg = (f"Plug in your Mac, or it can't chope. "
           f"Next chope: {nxt['flight']['booking_ref']}, {nxt['window']['queue_opens_sgt']}.")
    nt.notify(f"🪫 Mac battery low ({pct}%)", msg, urgent=True)


async def _background():
    tick = 0
    while True:
        try:
            await _inbox_once()
            if tick % 10 == 0:  # every 5 min
                await asyncio.to_thread(_battery_once)
        except Exception:
            pass
        tick += 1
        await asyncio.sleep(30)


def _reminder_title(rec: dict) -> str:
    # Time as on the departing airport's clock; the reminder still fires at the right moment.
    opens = datetime.fromisoformat(rec["window"]["queue_opens_utc"]).astimezone(airport_tz(rec["flight"]["origin"]))
    return f"{opens:%H:%M}HRS {rec['flight']['booking_ref']} Check In"


def _add_reminder(rec: dict):
    opens = datetime.fromisoformat(rec["window"]["queue_opens_utc"]).astimezone().replace(tzinfo=None)
    return nt.add_reminder(_reminder_title(rec), opens)


class LastNameIn(BaseModel):
    last_name: str


@app.post("/api/jobs/{job_id}/last-name")
def set_last_name(job_id: str, body: LastNameIn):
    rec = JOBS.get(job_id)
    if not rec:
        raise HTTPException(404)
    rec["flight"]["last_name"] = body.last_name.strip().upper()
    if rec.get("runner"):
        rec["runner"].job.last_name = rec["flight"]["last_name"]
    _save()
    return _public(rec)


@app.post("/api/jobs/{job_id}/reminder")
async def add_reminder(job_id: str):
    rec = JOBS.get(job_id)
    if not rec:
        raise HTTPException(404)
    rec["reminder"], rec["reminder_msg"] = await asyncio.to_thread(_add_reminder, rec)
    _save()
    return {"ok": rec["reminder"], "message": rec["reminder_msg"]}


@app.post("/api/test-run")
async def test_run(minutes: int = 10):
    """Rehearsal: in N minutes the Mac wakes, loads Scoot's page and fills the
    form with a dummy reference, but presses nothing."""
    from zoneinfo import ZoneInfo
    for rec in JOBS.values():
        if rec.get("test") and rec["status"] in ACTIVE:
            raise HTTPException(409, "A test is already scheduled.")
    opens = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(second=0, microsecond=0) + timedelta(minutes=1)
    dep = (opens + timedelta(hours=3)).astimezone(ZoneInfo("Asia/Singapore")).replace(tzinfo=None)
    f = FlightIn(booking_ref="TEST00", origin="SIN", departure_local=dep.isoformat(timespec="minutes"))
    w = queue_window(f.origin, f.departure_local)
    rec = {"id": uuid.uuid4().hex[:8], "flight": f.model_dump(), "window": w.describe(), "test": True,
           "status": "waiting", "log": [], "message": ""}
    JOBS[rec["id"]] = rec
    _start(rec)
    _save()
    return _public(rec)


class HandIn(BaseModel):
    booking_ref: str
    origin: str
    passengers: list[str] = []


@app.post("/api/open-filled")
async def open_filled(h: HandIn, request: Request):
    """Chope it yourself: on the Mac, open Scoot's page already filled in."""
    if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        return {"ok": False, "message": "phone"}  # the phone does its own copy-and-open
    saved = next((r["flight"] for r in JOBS.values() if r["flight"]["booking_ref"] == h.booking_ref.strip().upper()), {})
    last = saved.get("last_name") or last_name_of(h.passengers or saved.get("passengers", []))
    runner = Runner(Job(booking_ref=h.booking_ref.strip().upper(), origin=h.origin.strip().upper(),
                        opens_utc=datetime.now(timezone.utc), last_name=last))

    async def go():
        try:
            await runner.open_for_hand()
        except Exception as e:
            runner.say(f"Couldn't open the filled-in page: {e}")
    asyncio.create_task(go())
    return {"ok": True}


@app.post("/api/check")
async def check(f: FlightIn):
    try:
        w = queue_window(f.origin, f.departure_local)
        runner = Runner(Job(booking_ref=f.booking_ref.strip().upper(), origin=f.origin.strip().upper(),
                            opens_utc=w.opens_utc, last_name=f.last_name.strip() or last_name_of(f.passengers)))
        res = await runner.check()
        return {"ok": True, "message": res.message}
    except Exception as e:
        return {"ok": False, "message": f"Test didn't work: {e}"}


@app.delete("/api/jobs/{job_id}")
def remove(job_id: str):
    rec = JOBS.pop(job_id, None)
    if not rec:
        raise HTTPException(404)
    if rec.get("task") and not rec["task"].done():
        rec["task"].cancel()
    _save()
    return {"ok": True}


def _public(rec: dict) -> dict:
    return {k: rec.get(k) for k in ("id", "flight", "window", "status", "queue_number", "message",
                                     "fired_at_utc", "retrieval_ms", "attempts", "after_open_ms", "log",
                                     "reminder", "reminder_msg", "test")}


@app.get("/api/jobs/{job_id}/reminder.ics")
def reminder(job_id: str):
    """Backup: a phone calendar alarm 3 minutes before the queue opens."""
    rec = JOBS.get(job_id)
    if not rec:
        raise HTTPException(404)
    opens = datetime.fromisoformat(rec["window"]["queue_opens_utc"]).astimezone(timezone.utc)
    st = (opens - timedelta(minutes=5)).strftime("%Y%m%dT%H%M%SZ")
    en = (opens + timedelta(minutes=5)).strftime("%Y%m%dT%H%M%SZ")
    f = rec["flight"]
    title = f"Chope opens: {f['booking_ref']} {f.get('flight_no') or ''}".strip()
    ics = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//First-to-Chope//EN", "BEGIN:VEVENT",
        f"UID:{job_id}@first-to-chope", f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{st}", f"DTEND:{en}", f"SUMMARY:{title}",
        "DESCRIPTION:First-to-Chope should do this for you. If you got no 'Choped!' alert\\, chope by hand.",
        "URL:https://chopemyseat.flyscoot.com/",
        "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{title}", "TRIGGER:PT2M", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR", ""])
    from fastapi.responses import Response
    return Response(ics, media_type="text/calendar",
                    headers={"Content-Disposition": f'inline; filename="chope-{f["booking_ref"]}.ics"'})


@app.get("/api/setup")
def setup():
    try:
        record = json.loads(RECORD_FILE.read_text())
    except Exception:
        record = None
    return {"ntfy_topic": nt.topic(), "power_ready": nt.power_ready(), "is_mac": nt.IS_MAC,
            "updated_utc": _updated(), "record": record}


@app.post("/api/test-alert")
def test_alert():
    ok, msg = nt.push("✅ First-to-Chope", "Alerts are working. You'll get one when each chope is done.")
    return {"ok": ok, "message": msg}


@app.get("/api/jobs")
def jobs():
    return sorted((_public(r) for r in JOBS.values()), key=lambda r: r["window"]["queue_opens_utc"])
