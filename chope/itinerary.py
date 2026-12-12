"""Read a Scoot itinerary (screenshot or PDF) and pull out the flights.

Images are read with RapidOCR (pip-only, no system install). PDFs use their
own text layer, and fall back to OCR of the rendered page if they have none.
Both paths produce the same thing: rows of text in reading order, which the
parser then walks.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, timedelta
from pathlib import Path

MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}


@dataclass
class Flight:
    booking_ref: str
    flight_no: str          # e.g. "TR100"
    origin: str             # IATA code of departure airport, e.g. "SIN"
    destination: str | None
    departure_local: str    # ISO "2026-12-26T05:20", local to origin
    passengers: list[str] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


# ---------------------------------------------------------------- reading

Box = tuple[float, float, str]  # (x, y, text)


def _ocr_boxes(image) -> list[Box]:
    """image: a path or a numpy array. Small images are enlarged first, which
    makes the reader keep the spaces in names (MR TAN AH KOW)."""
    import numpy as np
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR
    engine = _ocr_boxes.engine = getattr(_ocr_boxes, "engine", None) or RapidOCR()
    im = Image.open(image) if isinstance(image, str) else Image.fromarray(image)
    im = im.convert("RGB")
    scale = 2.0 if max(im.size) < 2200 else 1.0
    if scale != 1.0:
        im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
    result, _ = engine(np.array(im))
    return [(b[0][0] / scale, b[0][1] / scale, t) for b, t, _c in (result or [])]


def _pdf_boxes(path: Path) -> list[Box]:
    import pdfplumber
    boxes: list[Box] = []
    with pdfplumber.open(path) as pdf:
        offset = 0.0
        for page in pdf.pages:
            for line in page.extract_text_lines():
                boxes.append((line["x0"], line["top"] + offset, line["text"]))
            offset += page.height
    if boxes:
        return boxes
    # Scanned PDF with no text layer: render and OCR.
    import numpy as np
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(path))
    offset = 0.0
    for page in doc:
        img = page.render(scale=2).to_pil()
        for x, y, t in _ocr_boxes(np.array(img)):
            boxes.append((x, y + offset, t))
        offset += img.height
    return boxes


def read_rows(path: str | Path) -> list[str]:
    """Text of the file as rows, top to bottom, left to right."""
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        boxes = _pdf_boxes(path)
    else:
        boxes = _ocr_boxes(str(path))
    return rows_from_boxes(boxes)


def rows_from_boxes(boxes: list[Box], tol: float = 12) -> list[str]:
    rows: list[list[Box]] = []
    for box in sorted(boxes, key=lambda b: b[1]):
        if rows and abs(rows[-1][0][1] - box[1]) <= tol:
            rows[-1].append(box)
        else:
            rows.append([box])
    return ["   ".join(t for _x, _y, t in sorted(r)) for r in rows]


# ---------------------------------------------------------------- parsing

RE_REF = re.compile(r"\b([A-Z0-9]{6})\b")
RE_FLIGHT_HDR = re.compile(r"FLIGHT\s*\d+\s*:", re.I)
RE_FLIGHT_NO = re.compile(r"\b(TR)\s*(\d{1,4})\b")
RE_CODE = re.compile(r"\(([A-Z]{3})\)")
RE_DT = re.compile(r"(\d{1,2})\s*([A-Za-z]{3})[a-z]*\s*(\d{4})\s*(\d{1,2})\s*[:.]?\s*(\d{2})")


def _booking_ref(rows: list[str]) -> str | None:
    for i, row in enumerate(rows):
        if re.search(r"Booking\s*Ref", row, re.I):
            tail = re.split(r"Booking\s*Ref\w*", row, flags=re.I)[-1]
            for chunk in [tail] + rows[i + 1:i + 4]:
                for m in RE_REF.finditer(chunk.upper()):
                    tok = m.group(1)
                    if re.search(r"[A-Z]", tok) and tok not in ("SCOOT",):
                        return tok
    return None


def _parse_dt(s: str) -> datetime | None:
    m = RE_DT.search(s)
    if not m:
        return None
    d, mon, y, hh, mm = m.groups()
    month = MONTHS.get(mon[:3].lower())
    if not month:
        return None
    return datetime(int(y), month, int(d), int(hh), int(mm))


RE_PAX = re.compile(r"^(MSTR|MISS|MRS|MDM|MR|MS|DR)\.?\s*([A-Z][A-Z' -]{2,})$")


RE_NAME_LABEL = re.compile(r"^(Name\(s\)|Names?|Traveller|Passengers?)\s*:\s*", re.I)
RE_NAME_PART = re.compile(r"^[A-Z][A-Z' -]+$")
NOT_NAME = {"CHECK-IN", "CHECKIN", "CABIN", "SEAT", "MEAL", "SCOOTPLUS", "ECONOMY"}


def _passengers(rows: list[str]) -> list[str]:
    """Names as printed. Long names wrap onto a second line on the e-ticket, so
    an all-capitals line right under a name is joined onto it."""
    names = []
    for i, row in enumerate(rows):
        cells = [c.strip() for c in row.split("   ")]
        first = RE_NAME_LABEL.sub("", cells[0]).strip()
        if not first and len(cells) > 1:  # "Traveller:   MR ..." in two cells
            first = cells[1]
        first = first.upper()
        m = RE_PAX.match(first)
        if not m:
            continue
        parts = [m.group(2)]
        for nxt in rows[i + 1:i + 3]:
            cell = nxt.split("   ")[0].strip()
            if (RE_NAME_PART.match(cell) and not RE_PAX.match(cell)
                    and cell.replace(" ", "") not in NOT_NAME and not re.search(r"\d", cell)):
                parts.append(cell)
            else:
                break
        name = f"{m.group(1).title()} {' '.join(' '.join(parts).split()).title()}"
        if name.replace(" ", "").lower() not in [n.replace(" ", "").lower() for n in names]:
            names.append(name)
    return names


def parse_rows(rows: list[str]) -> list[Flight]:
    ref = _booking_ref(rows) or ""
    passengers = _passengers(rows)
    # Only the itinerary part; the "Passenger & Add-ons" section repeats flights.
    for i, row in enumerate(rows):
        if re.search(r"Passenger\s*&?\s*Add", row, re.I):
            rows = rows[:i]
            break

    # Split into one chunk per "FLIGHT n:" header (or the whole thing if none).
    starts = [i for i, r in enumerate(rows) if RE_FLIGHT_HDR.search(r)] or [0]
    chunks = [rows[a:b] for a, b in zip(starts, starts[1:] + [len(rows)])]

    flights = []
    for chunk in chunks:
        text = "\n".join(chunk)
        fno = RE_FLIGHT_NO.search(text.upper())
        dep_at = next((i for i, r in enumerate(chunk) if re.search(r"\bDeparture\b", r, re.I)), 0)
        after = "\n".join(chunk[dep_at:])
        codes = RE_CODE.findall(after)
        dt = _parse_dt(after)
        if not codes or not dt:
            continue
        flights.append(Flight(
            booking_ref=ref,
            flight_no=f"{fno.group(1)}{fno.group(2)}" if fno else "",
            origin=codes[0],
            destination=codes[1] if len(codes) > 1 else None,
            departure_local=dt.isoformat(timespec="minutes"),
            passengers=passengers,
        ))
    return flights


# ------------------------------------------------- myIDTravel and other layouts
# myIDTravel shows each booking as: ref, name, "TR100 | 789   SIN - CAN",
# "13 December   05:20 - 09:30 | 4h 10m" (no year). Its booking-confirmation
# page has "Booking Reference: C86G7P", "MR ...", "TR552  SIN - SGN",
# "12 Dec  13:30 - 14:45". The reader often sees the "|" as a "1" or drops it.
RE_ROUTE = re.compile(r"\b([A-Z]{3})\s*[-\u2013\u2014>]+\s*([A-Z]{3})\b")
RE_TR = re.compile(r"\bTR\s*(\d+)\s*(?:[|lI!/]\s*\d+)?")
RE_DAYMON = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\b(?:\s+(\d{4}))?")
RE_TIME = re.compile(r"\b(\d{1,2})[:.](\d{2})\b(?:\s*([AaPp])\.?[Mm]\b)?")
# Mail-app summary cards: "SIN   2h 15m   SGN"
RE_ROUTE_ENDS = re.compile(r"^([A-Z]{3})\s{3}.*\s{3}([A-Z]{3})$")
RE_BARE_REF = re.compile(r"^[A-Z0-9]{6}$")
NOT_REF = {"SCOOT", "UPCOMING", "TICKET"}


def _flight_digits(raw: str) -> str:
    d = raw
    if len(d) > 4:            # "1001789" = "100" + "|" read as 1 + "789"
        d = d[:-3]
        if len(d) == 4 and d.endswith("1"):
            d = d[:-1]
    return d


def _guess_year(day: int, month: int, today: date) -> int:
    y = today.year
    try:
        if date(y, month, day) < today - timedelta(days=2):
            y += 1
    except ValueError:
        pass
    return y


def _short_name(row: str) -> bool:
    words = row.replace(".", " ").split()
    return (len(words) >= 2 and bool(re.fullmatch(r"[A-Z][A-Z .'-]+", row))
            and not any(w in NOT_NAME or w in ("SCOOT", "TICKETLESS") for w in words))


def parse_rows_loose(rows: list[str], today: date | None = None) -> list[Flight]:
    today = today or date.today()
    global_ref = _booking_ref(rows)
    global_pax = _passengers(rows)
    flights = []
    for i, row in enumerate(rows):
        route = RE_ROUTE.search(row) or RE_ROUTE_ENDS.match(row.strip())
        if not route or route.group(1) == route.group(2):
            continue
        near = [row] + rows[i + 1:i + 4] + rows[max(0, i - 4):i][::-1]
        fno = next((m for r in near for m in [RE_TR.search(r.upper())] if m), None)
        dm = tm = None
        for r in rows[i:i + 4]:
            r2 = RE_ROUTE.sub(" ", r)
            dm = dm or next((m for m in RE_DAYMON.finditer(r2) if MONTHS.get(m.group(2)[:3].lower())), None)
            tm = tm or RE_TIME.search(r2)
        if not (dm and tm):
            continue
        day, month = int(dm.group(1)), MONTHS[dm.group(2)[:3].lower()]
        year = int(dm.group(3)) if dm.group(3) else _guess_year(day, month, today)
        try:
            hh = int(tm.group(1)) % 12 + (12 if (tm.group(3) or "").lower() == "p" else 0) \
                if tm.group(3) else int(tm.group(1))
            dep = datetime(year, month, day, hh, int(tm.group(2)))
        except ValueError:
            continue
        # The ref and name sit just above each booking in a list.
        ref, pax = global_ref, list(global_pax)
        for r in reversed(rows[max(0, i - 6):i]):
            t = r.strip().upper()
            if not pax and _short_name(t):
                pax = [t.title()]
            if RE_BARE_REF.match(t) and re.search(r"[A-Z]", t) and t not in NOT_REF:
                ref = ref if global_ref else t
                break
        flights.append(Flight(
            booking_ref=ref or "",
            flight_no=f"TR{_flight_digits(fno.group(1))}" if fno else "",
            origin=route.group(1), destination=route.group(2),
            departure_local=dep.isoformat(timespec="minutes"), passengers=pax))
    return flights


def parse_table(boxes: list[Box], rows: list[str]) -> list[Flight]:
    """myIDTravel's email: a table with columns Flightno, Date, From, Dept*,
    To, Arrv*. Underlined links shift the baseline, so the cells are read
    left to right by position rather than as text rows."""
    head = next((b for b in boxes if re.search(r"Flight\s*no", b[2], re.I)), None)
    if not head:
        return []
    end = next((b[1] for b in sorted(boxes, key=lambda b: b[1])
                if b[1] > head[1] and re.search(r"times are local", b[2], re.I)), head[1] + 200)
    # one table row per flight number found under the header
    starts = sorted(b[1] for b in boxes if head[1] + 5 < b[1] < end and re.match(r"TR\s*\d", b[2]))
    flights = []
    for k, y0 in enumerate(starts):
        y1 = starts[k + 1] - 5 if k + 1 < len(starts) else end
        cells = " ".join(t for _x, _y, t in sorted(b for b in boxes if y0 - 25 <= b[1] < y1))
        fno = RE_TR.search(cells.upper())
        dm = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b", cells)
        codes = re.findall(r"\b([A-Z]{3})\b", cells)
        tm = RE_TIME.search(cells[dm.end():] if dm else cells)
        if not (fno and dm and codes and tm):
            continue
        try:
            dep = datetime(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)), int(tm.group(1)), int(tm.group(2)))
        except ValueError:
            continue
        flights.append(Flight(
            booking_ref=_booking_ref(rows) or "", flight_no=f"TR{_flight_digits(fno.group(1))}",
            origin=codes[0], destination=codes[1] if len(codes) > 1 else None,
            departure_local=dep.isoformat(timespec="minutes"), passengers=_passengers(rows)))
    return flights


def parse_file(path: str | Path) -> list[Flight]:
    path = Path(path)
    boxes = _pdf_boxes(path) if path.suffix.lower() == ".pdf" else _ocr_boxes(str(path))
    rows = rows_from_boxes(boxes)
    return parse_rows(rows) or parse_table(boxes, rows) or parse_rows_loose(rows)
