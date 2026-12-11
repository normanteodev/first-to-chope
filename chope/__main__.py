"""Command line.

  python -m chope serve                       # web page at http://127.0.0.1:8765
  python -m chope parse itinerary.png         # show what it reads and when the queue opens
  python -m chope arm itinerary.png           # wait, then chope (keep the terminal open)
  python -m chope arm --ref ABC123 --from SIN --dep 2026-12-26T05:20
  python -m chope check itinerary.png         # one retrieval now to confirm the opening time
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .itinerary import parse_file
from .runner import Job, Runner
from .timing import queue_window


def _flight(args):
    if args.file:
        flights = parse_file(args.file)
        if not flights:
            sys.exit("Couldn't read a flight from that file. Use --ref, --from and --dep.")
        f = flights[args.flight - 1].to_dict()
    else:
        f = {}
    ref = args.ref or f.get("booking_ref")
    origin = args.origin or f.get("origin")
    dep = args.dep or f.get("departure_local")
    if not (ref and origin and dep):
        sys.exit("Need a booking ref, departure airport and departure time.")
    return {**f, "booking_ref": ref.upper(), "origin": origin.upper(), "departure_local": dep}


def main(argv=None):
    p = argparse.ArgumentParser(prog="chope")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=8765)
    s.add_argument("--phone", action="store_true", help="also let your iPhone on the same Wi-Fi open it (PIN protected)")
    for name in ("parse", "arm", "check"):
        c = sub.add_parser(name)
        c.add_argument("file", nargs="?")
        c.add_argument("--ref"); c.add_argument("--from", dest="origin"); c.add_argument("--dep")
        c.add_argument("--flight", type=int, default=1, help="which flight in the file (1, 2, ...)")
        if name == "arm":
            c.add_argument("--lead-ms", type=int, default=0)
            c.add_argument("--manual-after-retrieve", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn
        from .web import app as web
        web.PORT = args.port
        web.app.state.phone = args.phone
        if args.phone:
            print(f"\nOn your iPhone (same Wi-Fi): http://{web._lan_ip()}:{args.port}/   PIN: {web.PIN}\n")
        uvicorn.run(web.app, host="0.0.0.0" if args.phone else "127.0.0.1", port=args.port)
        return

    f = _flight(args)
    w = queue_window(f["origin"], f["departure_local"])
    print(json.dumps({**f, **w.describe()}, indent=2))
    if args.cmd == "parse":
        return
    job = Job(booking_ref=f["booking_ref"], origin=f["origin"], opens_utc=w.opens_utc)
    if args.cmd == "check":
        asyncio.run(Runner(job).check())
        return
    job.lead_ms = args.lead_ms
    job.auto_continue = not args.manual_after_retrieve
    res = asyncio.run(Runner(job).run())
    print(json.dumps({k: v for k, v in res.__dict__.items() if k != "log"}, indent=2))


if __name__ == "__main__":
    main()
