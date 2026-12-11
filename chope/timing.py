"""When the queue opens, and an accurate clock to hit it with."""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

QUEUE_OPENS_BEFORE = timedelta(hours=3)
SGT = ZoneInfo("Asia/Singapore")

_FALLBACK_TZ = {"SIN": "Asia/Singapore"}


def airport_tz(code: str) -> ZoneInfo:
    code = code.upper()
    try:
        import airportsdata
        return ZoneInfo(airportsdata.load("IATA")[code]["tz"])
    except Exception:
        if code in _FALLBACK_TZ:
            return ZoneInfo(_FALLBACK_TZ[code])
        raise ValueError(f"Unknown airport code {code!r}")


@dataclass
class Window:
    departure: datetime      # aware, airport local
    opens: datetime          # aware, airport local

    @property
    def opens_utc(self) -> datetime:
        return self.opens.astimezone(timezone.utc)

    def describe(self) -> dict:
        local = self.opens.astimezone()  # this computer's zone
        return {
            "departure": self.departure.strftime("%a %d %b %Y %H:%M %Z"),
            "queue_opens_airport": self.opens.strftime("%a %d %b %Y %H:%M:%S %Z"),
            "queue_opens_sgt": self.opens.astimezone(SGT).strftime("%a %d %b %Y %H:%M:%S SGT"),
            "queue_opens_here": local.strftime("%a %d %b %Y %H:%M:%S %Z"),
            "queue_opens_utc": self.opens_utc.isoformat(),
        }


def queue_window(origin: str, departure_local_iso: str) -> Window:
    tz = airport_tz(origin)
    dep = datetime.fromisoformat(departure_local_iso).replace(tzinfo=tz)
    return Window(departure=dep, opens=dep - QUEUE_OPENS_BEFORE)


# ---------------------------------------------------------------- clock

NTP_SERVERS = ["time.google.com", "time.cloudflare.com", "sg.pool.ntp.org", "pool.ntp.org"]


def ntp_offset(samples_per_server: int = 3) -> tuple[float, float]:
    """Seconds to ADD to time.time() to get true time, and the best round-trip.

    Takes the lowest-delay answers from several servers and uses their median,
    which is typically good to a few milliseconds.
    """
    import ntplib
    client = ntplib.NTPClient()
    results = []
    for host in NTP_SERVERS:
        for _ in range(samples_per_server):
            try:
                r = client.request(host, version=3, timeout=2)
                results.append((r.delay, r.offset))
            except Exception:
                break  # this server isn't answering; try the next one
    if not results:
        return 0.0, float("nan")
    results.sort()
    best = results[: max(3, len(results) // 3)]
    return statistics.median(o for _d, o in best), best[0][0]


class TrueClock:
    def __init__(self):
        self.offset = 0.0
        self.delay = float("nan")

    def sync(self) -> "TrueClock":
        self.offset, self.delay = ntp_offset()
        return self

    def now(self) -> float:
        return time.time() + self.offset

    def until(self, t_utc: datetime) -> float:
        return t_utc.timestamp() - self.now()

    async def sleep_until(self, t_utc: datetime, spin_last: float = 0.25):
        """Coarse async sleep, then a tight spin for the last fraction of a second."""
        import asyncio
        while (left := self.until(t_utc)) > spin_last:
            await asyncio.sleep(min(left - spin_last, 1.0))
        target = t_utc.timestamp()
        while time.time() + self.offset < target:
            pass
