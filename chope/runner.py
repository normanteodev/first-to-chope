"""Drive chopemyseat.flyscoot.com in a real browser and chope at the exact second.

The site sits behind Akamai bot protection, so this never calls the API
directly and never tries to hide that it is automated. It opens the normal
page in your own Chrome, fills the form ahead of time, and clicks once at
the moment the queue opens, the same as a very fast person would.
"""
from __future__ import annotations

import asyncio
import json
import urllib.error
import os
import platform
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import notify as nt
from .timing import TrueClock

SITE = os.environ.get("CHOPE_SITE", "https://chopemyseat.flyscoot.com/home")
HOME = Path.home() / ".first-to-chope"

NOT_OPEN = "OnlineCheckInIsNotOpenYet"
# Buttons the bot may press after retrieval, in order of preference.
GO_BUTTONS = [r"^Ok, Please proceed$", r"^Confirm$", r"^Continue$", r"^Proceed$", r"^Ok$"]


HOLD_AWAKE_S = 20 * 60   # from 20 min before warm-up, a shut lid won't put the Mac to sleep


SITE_DOWN_MSG = "ChopeMySeat itself is down (Scoot's page says to queue at the staff travel counter)"


class SiteDown(RuntimeError):
    """Scoot's own maintenance page is showing."""


@dataclass
class Job:
    booking_ref: str
    origin: str
    opens_utc: datetime                  # when the queue opens (aware, UTC)
    lead_ms: int = 0                      # fire this many ms before opens_utc
    max_not_open_retries: int = 4         # only if the server says "not open yet"
    retry_gap_ms: int = 60
    warm_up: timedelta = timedelta(seconds=90)  # site session idles out after ~5 min
    auto_continue: bool = True            # also press through passenger details
    headless: bool = os.environ.get("CHOPE_HEADLESS") == "1"
    label: str = ""                       # e.g. "TR100 26 Dec", used in alerts
    dry_run: bool = False                 # test: do everything except press Retrieve
    last_name: str = ""                   # any passenger's last name (the site now asks for it)


@dataclass
class Result:
    ok: bool = False
    stage: str = "pending"
    queue_number: str | None = None
    message: str = ""
    fired_at_utc: str | None = None
    after_open_ms: float | None = None    # how long after the queue opened the request left
    retrieval_ms: float | None = None
    attempts: int = 0
    log: list[str] = field(default_factory=list)
    run_dir: str | None = None


class Runner:
    def __init__(self, job: Job, on_status: Callable[[str], None] | None = None):
        self.job = job
        self.clock = TrueClock()
        self.result = Result()
        self.on_status = on_status or (lambda s: None)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_dir = HOME / "runs" / f"{stamp}-{job.booking_ref}"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.result.run_dir = str(self.run_dir)

    # ------------------------------------------------------------ helpers
    def say(self, msg: str):
        line = f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]}  {msg}"
        print(line, flush=True)
        self.result.log.append(line)
        self.on_status(msg)

    async def snapshot(self, page, name: str):
        try:
            await page.screenshot(path=str(self.run_dir / f"{name}.png"), full_page=True)
            (self.run_dir / f"{name}.txt").write_text(await page.locator("body").aria_snapshot())
        except Exception as e:  # never let logging break a run
            self.say(f"(snapshot {name} failed: {e})")

    async def open_browser(self, pw, headless: bool | None = None):
        profile = HOME / "browser-profile"
        kw = dict(user_data_dir=str(profile), headless=self.job.headless if headless is None else headless,
                  viewport={"width": 1280, "height": 900})
        try:
            return await pw.chromium.launch_persistent_context(channel="chrome", **kw)
        except Exception:
            self.say("Google Chrome not found, using Playwright's Chromium")
            return await pw.chromium.launch_persistent_context(**kw)

    async def open_for_hand(self):
        """Open Scoot's page in a normal Chrome window with the ref and airport
        filled in. Nothing is pressed: the person taps Retrieve themselves.
        Uses its own profile so it never clashes with a scheduled chope."""
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            kw = dict(user_data_dir=str(HOME / "hand-profile"), headless=False, no_viewport=True)
            try:
                ctx = await pw.chromium.launch_persistent_context(channel="chrome", **kw)
            except Exception:
                ctx = await pw.chromium.launch_persistent_context(**kw)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.bring_to_front()
            await self.fill_form(page)
            await ctx.wait_for_event("close", timeout=0)  # stays open until the window is closed

    async def fill_form(self, page):
        # The real site has duplicate (hidden) copies of some inputs, so every
        # locator here is limited to what's visible.
        await page.goto(SITE, wait_until="domcontentloaded")
        pnr = page.get_by_placeholder("Enter Your Booking Reference").filter(visible=True)
        try:
            await pnr.wait_for(timeout=30_000)
        except Exception:
            try:
                text = (await page.locator("body").inner_text(timeout=3000)).lower()
            except Exception:
                text = ""
            if "temporarily unavailable" in text or "maintenance" in text:
                raise SiteDown(SITE_DOWN_MSG)
            raise
        await self.dismiss_session_expired(page)
        await pnr.fill(self.job.booking_ref.upper())

        # Newer form: "Last name of any passenger in booking".
        last = page.get_by_role("textbox", name="Last name field").filter(visible=True)
        self.missing_last_name = False
        if await last.count():
            if self.job.last_name:
                await last.first.fill(self.job.last_name.upper())
            else:
                self.missing_last_name = True
                self.say("The page asks for a passenger's last name, but none is saved for this booking")

        code = self.job.origin.upper()
        airport = page.locator('[aria-label="Dropdown input for home.form-departing"]').filter(visible=True)
        await airport.first.click()
        try:
            await airport.first.fill(code, timeout=2000)  # filters the list
        except Exception:
            pass
        option = (page.locator('[aria-label="Dropdown option for home.form-departing"]')
                  .filter(visible=True).filter(has=page.get_by_text(code, exact=True)))
        await option.first.click()
        chosen = await page.locator('[aria-label="Dropdown input for home.form-departing"]').filter(
            visible=True).first.input_value()
        if not chosen:
            raise RuntimeError(f"Couldn't pick {code} as the departing airport")
        self.say(f"Form ready: {self.job.booking_ref} from {chosen}")

    async def dismiss_session_expired(self, page) -> bool:
        """The site expires an idle page after ~5 minutes and shows a Refresh popup."""
        btn = page.get_by_role("button", name=re.compile("Session expired ok", re.I))
        if await btn.count() and await btn.first.is_visible():
            self.say("Site session had expired, refreshing")
            await btn.first.click()
            await page.get_by_placeholder("Enter Your Booking Reference").filter(visible=True).wait_for(timeout=30_000)
            return True
        return False

    # ------------------------------------------------------------ the shot
    async def aim(self, page):
        """Find the Retrieve button once and rest the mouse on it, so the shot
        is a single trusted click with no lookups in between."""
        button = page.get_by_role("button", name=re.compile("Retrieve Booking")).filter(visible=True).first
        await button.scroll_into_view_if_needed()
        box = await button.bounding_box()
        self._aim = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await page.mouse.move(*self._aim)

    async def fire(self, page) -> dict | None:
        """Click Retrieve once; return the retrieval JSON."""
        if not getattr(self, "_aim", None):
            await self.aim(page)
        async with page.expect_response(lambda r: r.url.rstrip("/").endswith("/booking/retrieval")
                                        and r.request.method == "POST", timeout=20_000) as info:
            t0 = time.perf_counter()
            if self.result.fired_at_utc is None:
                now = self.clock.now()
                self.result.fired_at_utc = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds")
                self.result.after_open_ms = round((now - self.job.opens_utc.timestamp()) * 1000, 1)
            await page.mouse.click(*self._aim)
        resp = await info.value
        self.result.retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
        self.result.attempts += 1
        try:
            return await resp.json()
        except Exception:
            # The page moved on before we could read the answer: that only
            # happens when the retrieval worked.
            try:
                await page.wait_for_url(lambda u: "/home" not in u, timeout=5000)
                return {"data": {"status": {"isSuccess": True}}, "_note": "inferred from navigation"}
            except Exception:
                return {"_status": resp.status}

    @staticmethod
    def status_of(body: dict | None) -> tuple[bool, str]:
        data = (body or {}).get("data") or {}
        st = data.get("status") or {}
        return bool(st.get("isSuccess")), str(st.get("errorMessage") or body)

    async def press_through(self, page):
        """After a successful retrieval: passenger details -> confirmation."""
        deadline = time.monotonic() + 60
        seen = set()
        while time.monotonic() < deadline:
            url = page.url
            if "/confirmation" in url:
                return True
            if "/error" in url or "/maintenance" in url:
                raise RuntimeError(f"Site went to {url}")
            if "/partial-check-in" in url:
                await self.snapshot(page, "partial-check-in")
                raise RuntimeError("Not enough seats for everyone on the booking. "
                                   "The page wants you to choose per passenger: finish it by hand now.")
            step = url.split("?")[0]
            if step not in seen:
                seen.add(step)
                await self.snapshot(page, "step-" + step.rstrip("/").split("/")[-1])
            # Tick every passenger / declaration box that is still empty.
            for box in await page.get_by_role("checkbox").filter(visible=True).all():
                try:
                    if not await box.is_checked():
                        await box.check(timeout=1500)
                except Exception:
                    pass
            for pattern in GO_BUTTONS:
                btn = page.get_by_role("button", name=re.compile(pattern, re.I)).filter(visible=True)
                if await btn.count() and await btn.first.is_enabled():
                    self.say(f"Pressing '{(await btn.first.inner_text()).strip()}' on {step}")
                    await btn.first.click()
                    break
            await page.wait_for_timeout(40)
        return "/confirmation" in page.url

    @staticmethod
    def queue_from(body) -> str | None:
        """The real site puts each passenger's queue number (e.g. "SQY-1") in
        the retrieval answer."""
        try:
            nums = [p.get("queueNumber") for p in (body or {}).get("data", {}).get("passengers", [])]
            nums = [n for n in nums if n]
            return ", ".join(dict.fromkeys(nums)) or None
        except Exception:
            return None

    async def read_confirmation(self, page):
        """Best effort: the page never goes fully quiet (tracking scripts), so
        wait briefly for text, never for the network."""
        text = ""
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10_000)
            await page.wait_for_timeout(1500)
            text = await page.locator("body").inner_text(timeout=5_000)
            m = re.search(r"\b([A-Z]{2,4}-\d+)\b", text) or re.search(r"Queue[:\s#No.]*\s*(\d+)", text, re.I)
            if m and not self.result.queue_number:
                self.result.queue_number = m.group(1)
            await self.snapshot(page, "confirmation")
        except Exception as e:
            self.say(f"(couldn't read the confirmation page: {str(e)[:60]})")
        return text

    # ------------------------------------------------------------ main flows
    async def run(self) -> Result:
        try:
            return await self._run()
        finally:  # also when cancelled or restarted mid-wait
            nt.stay_awake_lid_closed(False)

    async def _run(self) -> Result:
        from playwright.async_api import async_playwright
        job = self.job
        label = job.label or job.booking_ref
        fire_at = job.opens_utc - timedelta(milliseconds=job.lead_ms)
        local = lambda t: t.astimezone().replace(tzinfo=None)
        opens_txt = local(job.opens_utc).strftime("%-d %b %-I:%M %p") if os.name != "nt" else str(local(job.opens_utc))

        with KeepAwake():
            self.clock.sync()
            self.say(f"Clock synced, offset {self.clock.offset*1000:+.1f} ms. Firing at "
                     f"{fire_at.isoformat(timespec='milliseconds')}")
            # Heads-ups on the phone at 1 day, 1 hour and 5 minutes before, each
            # sent only after a real check. The Mac is told to wake itself up
            # for each one (and for the chope), even asleep with the lid shut.
            warm_at = fire_at - job.warm_up
            checkpoints = [(fire_at - d, name) for d, name in
                           ((timedelta(days=1), "1 day"), (timedelta(hours=1), "1 hour"), (timedelta(minutes=5), "5 min"))
                           if self.clock.until(fire_at - d) > 60]
            # A scheduled wake with the lid shut only lasts a few seconds before the
            # Mac dozes off again, so ask for several in the last 20 minutes: any one
            # of them is enough for us to switch sleep off and stay up.
            wakes = [t - timedelta(minutes=m) for t, _ in checkpoints for m in (3, 2, 1)] + \
                    [warm_at - timedelta(minutes=m) for m in (20, 15, 11, 8, 5, 3, 2)]
            woke = [nt.schedule_wake(local(t)) for t in wakes if self.clock.until(t) > 60]
            if woke:
                self.say("Mac will wake itself up for each heads-up and the chope" if all(woke) else
                         "Couldn't set the Mac to wake itself (run Start First-to-Chope again to allow it)")
            fires_txt = local(job.opens_utc).strftime("%-I:%M:%S %p")

            # 1. wait (cheaply); re-reads the real time after any sleep
            holding = False
            while (left := self.clock.until(warm_at)) > 0:
                self.result.stage = "waiting"
                if not holding and left < HOLD_AWAKE_S:
                    holding = True  # from here on, a shut lid won't put it back to sleep
                    self.say("Mac will now stay awake even with the lid shut" if nt.stay_awake_lid_closed(True) else
                             "Couldn't keep the Mac awake with the lid shut (run Start First-to-Chope again and answer y)")
                # Heads-ups. Around each one the Mac is kept awake for a few
                # minutes (a lid-shut wake-up otherwise lasts only seconds). If the
                # Mac slept through one anyway, it is sent late, saying so, rather
                # than skipped.
                due = [c for c in checkpoints if self.clock.until(c[0]) <= 0]
                if due:
                    checkpoints = [c for c in checkpoints if c not in due]
                    t, name = due[-1]
                    late = -self.clock.until(t)
                    await self.heads_up(name, label, fires_txt, full=(name == "5 min"),
                                        late_min=round(late / 60) if late > 120 else 0)
                    if not holding:
                        nt.stay_awake_lid_closed(False)
                near = checkpoints and self.clock.until(checkpoints[0][0]) < 4 * 60
                if near and not holding:
                    nt.stay_awake_lid_closed(True)  # stay up through this heads-up
                # Short naps near a heads-up or the chope: the Mac's own timers
                # pause while it is asleep, so we must notice a wake-up within seconds.
                close = left < HOLD_AWAKE_S + 25 * 60 or (checkpoints and self.clock.until(checkpoints[0][0]) < 10 * 60)
                step = 2 if close else 20
                await asyncio.sleep(min(left, step, max(1, self.clock.until(checkpoints[0][0]) if checkpoints else step)))

            nt.stay_awake_lid_closed(True)
            try:
                async with async_playwright() as pw:
                    self._pw = pw
                    self._ctx = ctx = await self.open_browser(pw)
                    self._page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    try:
                        await self._shoot(self._page, fire_at, label)
                    except Exception as e:
                        self.result.stage, self.result.message = "failed", str(e)
                        self.say(f"FAILED: {e}")
                        await self.snapshot(self._page, "failed")
                        nt.notify(f"Chope didn't work: {label}", f"Chope it by hand now. ({str(e)[:120]})", urgent=True)
                    finally:
                        (self.run_dir / "result.json").write_text(json.dumps(self.result.__dict__, indent=2))
                        if not job.headless:
                            await asyncio.sleep(60)  # leave it on screen briefly
                        try:
                            await self._ctx.close()
                        except Exception:
                            pass
            finally:
                nt.stay_awake_lid_closed(False)
        return self.result

    async def heads_up(self, name, label, fires_txt, full=False, late_min=0):
        """Check that everything works, then tell the phone. Silence = act."""
        problems = []
        try:
            await asyncio.to_thread(self.clock.sync)
        except Exception:
            pass  # not a blocker: the Mac's own clock is then used
        if full:
            # Same real Chrome window as the chope itself (a hidden one gets
            # held up by the site's bot check). Two tries before any alarm.
            from playwright.async_api import async_playwright
            err = None
            for attempt in range(2):
                try:
                    async with async_playwright() as pw:
                        ctx = await self.open_browser(pw)
                        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                        try:
                            await self.fill_form(page)
                            err = None
                        finally:
                            try:
                                await ctx.close()
                            except Exception:
                                pass
                    break
                except Exception as e:
                    err = e
                    self.say(f"5-min check try {attempt + 1} didn't load ({str(e)[:60]})")
                    await asyncio.sleep(5)
            if getattr(self, "missing_last_name", False):
                problems.append("no passenger last name saved (Scoot's page now asks for one)")
            if isinstance(err, SiteDown):
                problems.append(SITE_DOWN_MSG)
            elif err:
                problems.append("Scoot's page didn't load on two tries")
        else:
            ok = await asyncio.to_thread(_site_reachable)
            if not ok:
                problems.append("can't reach the chope site")
        clock_txt = (f"Clock accurate to ±{max(1, round(self.clock.delay * 500))} ms."
                     if self.clock.delay == self.clock.delay else "Using the Mac's own clock.")
        if problems:
            self.say(f"Heads-up {name}: PROBLEM: {'; '.join(problems)}")
            nt.notify(f"⚠️ {name} to chope: {label}",
                      f"Problem: {'; '.join(problems)}. Fix it or chope by hand at {fires_txt}.", urgent=True)
        else:
            what = "Chope page loaded and your details filled in." if full else "Online and the chope site is reachable."
            if late_min:
                what = f"(Sent {late_min} min late: the Mac was asleep.) " + what
            self.say(f"Heads-up {name}: all good" + (f", {late_min} min late" if late_min else ""))
            nt.notify(f"✅ {name} to chope: {label}",
                      f"{what} {clock_txt} Fires at {fires_txt} sharp.")

    async def _reopen(self):
        """The chope window was closed (by hand, or Chrome quit): open a fresh one."""
        try:
            page = await self._ctx.new_page()
        except Exception:
            try:
                await self._ctx.close()
            except Exception:
                pass
            self._ctx = await self.open_browser(self._pw)
            page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        self._page = page
        self.say("The chope window was closed, so it was opened again")
        return page

    async def _shoot(self, page, fire_at, label):
        job = self.job
        # 2. pre-warm: load the site and fill the form. If the internet isn't
        #    there yet (just woke, hotspot joining), keep trying until 5s before.
        self.result.stage = "warming"
        warned = False
        while True:
            try:
                await self.fill_form(page)
                break
            except Exception as e:
                left = self.clock.until(fire_at)
                if page.is_closed() or not getattr(self, "_ctx", None) or "closed" in str(e):
                    try:
                        page = await self._reopen()
                        continue
                    except Exception as e2:
                        e = e2
                self.say(f"Not ready yet ({str(e)[:80]}), retrying")
                down = isinstance(e, SiteDown)
                if left < 30 and not warned:
                    warned = True
                    if down:
                        nt.notify(f"ChopeMySeat is down: {label}",
                                  "Scoot's site is under maintenance. Queue at the staff travel counter.", urgent=True)
                    else:
                        nt.notify(f"Can't reach the chope site: {label}",
                                  "The Mac has no internet or the site isn't loading. Chope by hand now.", urgent=True)
                if left < 5:
                    raise RuntimeError(SITE_DOWN_MSG if down else "Couldn't load the chope page in time")
                await asyncio.sleep(5)
        await self.aim(page)
        await self.snapshot(page, "armed")
        self.clock.sync()
        self.say(f"Re-synced, offset {self.clock.offset*1000:+.1f} ms, {self.clock.until(fire_at):.1f}s to go")

        # 3. the shot
        self.result.stage = "armed"
        # Wait, but watch the window: if it gets closed, reopen and refill it.
        while self.clock.until(fire_at) > 4:
            if page.is_closed() and self.clock.until(fire_at) > 10:
                page = await self._reopen()
                await self.fill_form(page)
                await self.aim(page)
            await asyncio.sleep(min(1.0, max(0.05, self.clock.until(fire_at) - 4)))
        await self.clock.sleep_until(fire_at - timedelta(seconds=3))
        if await self.dismiss_session_expired(page):
            await self.fill_form(page)
            await self.aim(page)
        await self.clock.sleep_until(fire_at)
        if job.dry_run:
            now = datetime.fromtimestamp(self.clock.now(), timezone.utc)
            self.result.after_open_ms = round((now - job.opens_utc).total_seconds() * 1000, 1)
            await self.snapshot(page, "test-ready")
            self.result.ok, self.result.stage = True, "done"
            self.result.message = "Test passed. The Mac woke, loaded Scoot's page and was ready to press on time."
            self.say(self.result.message)
            nt.notify("✅ Lid-shut test passed",
                      f"Mac woke by itself, loaded the chope page and was ready at {now.astimezone():%H:%M:%S} "
                      f"({self.result.after_open_ms:+.0f} ms). Nothing was pressed.")
            return
        body = await self.fire(page)
        ok, err = self.status_of(body)
        self.say(f"Retrieve #{self.result.attempts}: {'OK' if ok else err} "
                 f"(sent {self.result.after_open_ms} ms after opening, answer in {self.result.retrieval_ms} ms)")
        while not ok and NOT_OPEN in err and self.result.attempts <= job.max_not_open_retries:
            await asyncio.sleep(job.retry_gap_ms / 1000)
            body = await self.fire(page)
            ok, err = self.status_of(body)
            self.say(f"Retrieve #{self.result.attempts}: {'OK' if ok else err}")
        (self.run_dir / "retrieval.json").write_text(json.dumps(body, indent=2)[:20000])
        if not ok:
            await self.snapshot(page, "retrieval-failed")
            raise RuntimeError(f"The site said: {err}")

        # 4. queue number. The site usually hands it out with the retrieval
        #    itself; then the chope is done, whatever happens to the window after.
        secs = (self.result.after_open_ms or 0) / 1000

        def done():
            q = self.result.queue_number
            self.result.ok, self.result.stage = True, "done"
            self.result.message = f"Queue {q}" if q else "In the queue (see screenshot)"
            self.say(f"Done. {self.result.message}")
            nt.notify(f"✅ Choped! {self.result.message}",
                      f"{label}: sent {secs:.4f}s after the queue opened. Faster than any finger.")

        self.result.queue_number = self.queue_from(body)
        if self.result.queue_number:
            done()
            try:  # keep a screenshot of the confirmation, if it comes
                await page.wait_for_url(re.compile("/confirmation"), timeout=20_000)
                await self.read_confirmation(page)
            except Exception:
                pass
            return

        # Otherwise: passenger details -> confirmation page.
        self.result.stage = "continuing"
        if not job.auto_continue:
            self.result.ok, self.result.message = True, "Retrieved. Finish the steps in the browser now."
            await page.wait_for_url(re.compile("/confirmation"), timeout=300_000)
        elif not await self.press_through(page):
            raise RuntimeError("Did not reach the confirmation page in 60s")
        await self.read_confirmation(page)
        done()

    async def check(self) -> Result:
        """One retrieval right now. Before the window, the site answers with the
        exact opening time it will use, which confirms the calculation."""
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            ctx = await self.open_browser(pw)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            try:
                await self.fill_form(page)
                body = await self.fire(page)
                ok, err = self.status_of(body)
                await page.wait_for_timeout(1500)
                banner = await page.locator("body").inner_text()
                m = re.search(r"Online check-in is not open yet!.*?\)", banner, re.S)
                self.result.message = m.group(0) if m else ("Window is OPEN now" if ok else err)
                self.result.ok = True
                self.result.stage = "checked"
                await self.snapshot(page, "check")
                (self.run_dir / "retrieval.json").write_text(json.dumps(body, indent=2)[:20000])
                self.say(self.result.message)
            finally:
                await ctx.close()
        return self.result


def _site_reachable() -> bool:
    import urllib.request
    try:
        req = urllib.request.Request(SITE, headers={"User-Agent": "Mozilla/5.0"})
        urllib.request.urlopen(req, timeout=10)
        return True
    except urllib.error.HTTPError:
        return True  # the site answered (even if it refused a plain request)
    except Exception:
        return False


class KeepAwake:
    """Stop the computer sleeping while a run is armed."""
    def __enter__(self):
        self.proc = None
        system = platform.system()
        try:
            if system == "Darwin":
                self.proc = subprocess.Popen(["caffeinate", "-ims"])  # Mac stays awake; screen may sleep
            elif system == "Windows":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        if self.proc:
            self.proc.terminate()
        if platform.system() == "Windows":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            except Exception:
                pass
