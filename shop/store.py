"""Shop backend: prices, cart quotes, orders, payment, hand-over to the print inbox.

Rules:
- The server computes every price. What the browser shows is only a display.
- An order reaches the printer only after payment: hand_over() writes the images and JSON
  files into the inbox, in the same format as any other order source.
- Payment: see payments.py. "test" simulates it; Stripe comes later and calls pay() from its webhook.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from PIL import Image

from autoprint import colorpipe
from autoprint import db as print_db
from autoprint import intake, manual, stock
from autoprint.config import ONLINE_PAPER_FIELDS, PAPER_ID, Config, read_online_papers, write_online_papers

UPLOAD_ID = re.compile(r"^[a-f0-9]{16}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
THUMB_PX = 360

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_no        TEXT PRIMARY KEY,
    token           TEXT NOT NULL,        -- secret for the customer's order link
    status          TEXT NOT NULL,        -- pending_payment | paid | ready | picked_up | cancelled
    email           TEXT NOT NULL,
    customer        TEXT NOT NULL,        -- JSON billing address: name, street, zip, city, country, phone, note
    shipping_id     TEXT NOT NULL,
    subtotal_cents  INTEGER NOT NULL,
    shipping_cents  INTEGER NOT NULL,
    total_cents     INTEGER NOT NULL,
    vat_cents       INTEGER NOT NULL,
    payment         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    paid_at         TEXT,
    handed_over_at  TEXT,
    ready_at        TEXT,                 -- cut, packed, ready for pickup (set by hand)
    picked_up_at    TEXT,
    pickup_date     TEXT,                 -- the customer's wish, YYYY-MM-DD
    pickup_window   TEXT                  -- e.g. "14:00-18:00"
);
CREATE TABLE IF NOT EXISTS order_lines (
    order_no    TEXT NOT NULL,
    line_no     INTEGER NOT NULL,
    upload_id   TEXT NOT NULL,
    item        TEXT NOT NULL,            -- JSON: paper, width_mm, height_mm, border_mm, fit, crop
    copies      INTEGER NOT NULL,
    unit_cents  INTEGER NOT NULL,
    PRIMARY KEY (order_no, line_no)
);
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL                   -- JSON
);
"""
MIGRATIONS = [
    ("orders", "pickup_date", "ALTER TABLE orders ADD COLUMN pickup_date TEXT"),
    ("orders", "pickup_window", "ALTER TABLE orders ADD COLUMN pickup_window TEXT"),
]

STATUS_TEXT = {
    "pending_payment": "Zahlung offen",
    "paid": "Bezahlt, in Produktion",
    "ready": "Abholbereit",
    "picked_up": "Abgeholt",
    "cancelled": "Abgebrochen",
}
# allowed manual steps in the admin
NEXT_STATUS = {"paid": "ready", "ready": "picked_up"}


class ShopError(ValueError):
    pass


def connect(cfg: Config) -> sqlite3.Connection:
    path = cfg.paths.db.parent / "shop.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    for table, column, sql in MIGRATIONS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(sql)
    return conn


def shop_dir(cfg: Config) -> Path:
    return cfg.paths.db.parent / "shop"


# ---------------------------------------------------------------- settings and prices

def _paper_overrides_path(cfg: Config) -> Path:
    return shop_dir(cfg) / "papers.json"


def price_points(cfg: Config) -> list[dict]:
    out = []
    for f in cfg.raw.get("pricing", {}).get("price_points", []):
        a, b = (float(v) for v in str(f["size"]).lower().split("x"))
        out.append({"id": str(f["id"]), "name": f.get("name", f["id"]), "short": min(a, b), "long": max(a, b)})
    return sorted(out, key=lambda f: f["short"] * f["long"])


def shop_papers(cfg: Config) -> list[dict]:
    """Every paper from papers.toml with its shop settings. The admin's choices (papers.json)
    override config.toml; ICC profile, roll width and printer queue stay in papers.toml."""
    defaults = cfg.raw.get("pricing", {}).get("prices", {})
    path = _paper_overrides_path(cfg)
    saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    points = price_points(cfg)
    fmt_ids = [f["id"] for f in points]
    sizes = settings(cfg, with_prices=False)["sizes"]
    step = float(cfg.raw.get("pricing", {}).get("round_to_chf", 0.5))
    out = []
    for paper in cfg.papers.values():
        o = saved.get(paper.id, {})
        prices = {**{k: float(v) for k, v in defaults.get(paper.id, {}).items()}, **o.get("prices", {})}
        complete = all(prices.get(f) for f in fmt_ids)
        use = paper_use(paper, o, paper.id in defaults)
        out.append({"id": paper.id, "name": o.get("name") or paper.name,
                    "description": o.get("description", paper.description),
                    "prices": {f: prices.get(f) for f in fmt_ids},
                    "use": use,
                    "active": use == "shop" and complete,
                    "sale_cents": [price_cents(points, prices, w, h, step) for w, h in sizes] if complete else None,
                    "roll_width_mm": paper.roll_width_mm, "roll": paper.roll, "source": paper.source,
                    "intent": paper.intent,
                    "queues": {k: getattr(paper, k) for k in QUEUE_FIELDS},
                    "icc": _icc_info(cfg, paper)})
    return out


USES = ("shop", "intern", "off")   # in the shop · only for internal events («Anlässe») · not used


def paper_use(paper, saved: dict, priced: bool) -> str:
    """What a paper is for: the admin's choice; before that papers.toml (intern = true) and prices."""
    if saved.get("use") in USES:
        return saved["use"]
    if "active" in saved:                               # saved before «use» existed
        return "shop" if saved["active"] else ("intern" if paper.intern else "off")
    if paper.intern:
        return "intern"
    return "shop" if priced else "intern"


def event_papers(cfg: Config) -> list[str]:
    """Papers offered for events: those of the shop and the internal ones."""
    return [p["id"] for p in shop_papers(cfg) if p["use"] != "off"]


def _icc_info(cfg: Config, paper) -> dict | None:
    if not paper.icc:
        return None
    uploaded = Path(paper.icc) == cfg.paths.profiles / f"{paper.id}.icc"
    exists = Path(paper.icc).is_file()
    return {"source": "upload" if uploaded else "papers.toml", "file": Path(paper.icc).name,
            "name": colorpipe.profile_description(paper.icc) if exists else "Datei fehlt", "ok": exists}


def upload_icc(cfg: Config, paper_id: str, data: bytes) -> str:
    """Store an uploaded ICC profile for a paper in the shared folder; the printer PC uses it from
    the next run on (it wins over papers.toml)."""
    if paper_id not in cfg.papers:
        raise ShopError("Unbekanntes Papier")
    try:
        name = colorpipe.check_profile(data, cfg.model.name if cfg.model else "der Drucker")
    except colorpipe.ColorError as exc:
        raise ShopError(str(exc)) from None
    cfg.paths.profiles.mkdir(parents=True, exist_ok=True)
    tmp = cfg.paths.profiles / f"{paper_id}.icc.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, cfg.paths.profiles / f"{paper_id}.icc")
    return name


def remove_icc(cfg: Config, paper_id: str) -> None:
    if paper_id not in cfg.papers:
        raise ShopError("Unbekanntes Papier")
    (cfg.paths.profiles / f"{paper_id}.icc").unlink(missing_ok=True)


def set_shop_papers(cfg: Config, data: list) -> list[dict]:
    if not isinstance(data, list):
        raise ShopError("Ungültige Papierliste")
    known = {p.id: p for p in cfg.papers.values()}
    fmts = price_points(cfg)
    clean = {}
    for d in data:
        pid = d.get("id") if isinstance(d, dict) else None
        if pid not in known:
            raise ShopError(f"Unbekanntes Papier «{pid}». Neue Papiere unten mit «Papier hinzufügen» anlegen.")
        name = str(d.get("name") or "").strip()[:80] or known[pid].name
        use = d.get("use") if d.get("use") in USES else ("shop" if d.get("active") else "off")
        prices = {}
        for f in fmts:
            raw = (d.get("prices") or {}).get(f["id"])
            if raw in (None, "") and use != "shop":
                continue
            try:
                chf = round(float(raw), 2)
            except (TypeError, ValueError):
                raise ShopError(f"{name}: Preis für {f['name']} fehlt") from None
            if not 0.1 <= chf <= 10000:
                raise ShopError(f"{name}: Preis für {f['name']} zwischen 0.10 und 10000 CHF")
            prices[f["id"]] = chf
        clean[pid] = {"use": use, "active": use == "shop", "name": name, "prices": prices,
                      "description": str(d.get("description") or "").strip()[:300]}
    if not any(p["active"] for p in clean.values()):
        raise ShopError("Mindestens ein Papier muss im Shop angeboten werden")
    path = _paper_overrides_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return shop_papers(cfg)


QUEUE_FIELDS = ("windows_queue", "windows_queue_sheet", "windows_queue_borderless", "windows_queue_sheet_borderless")
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "é": "e", "è": "e", "à": "a"})


def save_online_paper(cfg: Config, data: dict, paper_id: str | None = None) -> str:
    """Add a paper in the admin (paper_id None) or change one added there. It goes to
    steuerung/papiere.json; the printer PC knows it from its next run. Returns its id."""
    if not isinstance(data, dict):
        raise ShopError("Ungültige Angaben")
    papers = read_online_papers(cfg.paths.control)
    name = " ".join(str(data.get("name") or "").split())[:80]
    if not name:
        raise ShopError("Bitte einen Namen angeben")
    if paper_id is None:
        base = re.sub(r"[^a-z0-9]+", "-", name.lower().translate(UMLAUTS)).strip("-")[:34] or "papier"
        if len(base) < 2:
            base = f"papier-{base}"
        paper_id, n = base, 1
        while paper_id in cfg.papers or paper_id in papers:
            n += 1
            paper_id = f"{base}-{n}"
        old = {"intern": True}                      # new papers start as «nur intern»
    else:
        if paper_id in cfg.papers and cfg.papers[paper_id].source != "online":
            raise ShopError("Dieses Papier steht in papers.toml und wird dort geändert")
        if paper_id not in papers:
            raise ShopError("Unbekanntes Papier")
        old = papers[paper_id]
    if not PAPER_ID.match(paper_id):
        raise ShopError("Ungültige Papier-Kennung")
    model = cfg.model
    if data.get("kind") == "sheet":
        width = 0.0
    else:
        try:
            width = round(float(data.get("roll_width_mm")), 1)
        except (TypeError, ValueError):
            raise ShopError("Rollenbreite in mm angeben (oder «nur Einzelblätter» wählen)") from None
        if model and not model.roll_width_min_mm <= width <= model.roll_width_max_mm:
            raise ShopError(f"Rollenbreite {width:g} mm passt nicht in den {model.name} "
                            f"({model.roll_width_min_mm:g}–{model.roll_width_max_mm:g} mm)")
    entry = {**{k: v for k, v in old.items() if k in ONLINE_PAPER_FIELDS}, "name": name, "roll_width_mm": width,
             "description": str(data.get("description") or "").strip()[:300],
             "intent": "perceptual" if data.get("intent") == "perceptual" else "relative"}
    for k in QUEUE_FIELDS:
        if k in data:
            entry[k] = str(data.get(k) or "").strip()[:120]
    papers[paper_id] = entry
    write_online_papers(cfg, papers)
    return paper_id


def paper_name(cfg: Config, paper_id: str) -> str:
    return next((p["name"] for p in shop_papers(cfg) if p["id"] == paper_id), paper_id)


def settings(cfg: Config, with_prices: bool = True) -> dict:
    s, p = cfg.raw.get("shop", {}), cfg.raw.get("pricing", {})
    sizes = []
    for text in s.get("sizes", ["200x300", "300x400"]):
        a, b = (float(v) for v in str(text).lower().split("x"))
        sizes.append([min(a, b), max(a, b)])
    return {
        "name": s.get("name", "Fotokommission"),
        "sizes": sizes,
        "price_points": price_points(cfg),
        "borders_mm": s.get("borders_mm", [0, 10, 20]),
        "warn_dpi": s.get("warn_dpi", 200),
        "countries": s.get("countries", ["CH", "LI"]),
        "pickup_info": s.get("pickup_info", ""),
        "currency": p.get("currency", "CHF"),
        "vat_percent": float(p.get("vat_percent", 0)),
        "round_to_chf": float(p.get("round_to_chf", 0.5)),
        "prices": {x["id"]: x["prices"] for x in shop_papers(cfg) if x["active"]} if with_prices else {},
        "shipping": p.get("shipping", [{"id": "pickup", "name": "Abholung", "chf": 0}]),
    }


def price_cents(points: list[dict], prices: dict, w_mm: float, h_mm: float, step: float) -> int:
    """Price by area on a straight line between the two nearest price points."""
    pts = [(f["short"] * f["long"], float(prices[f["id"]])) for f in points]
    area = w_mm * h_mm
    if area <= pts[0][0]:
        chf = pts[0][1]                               # minimum: the smallest price point
    elif area >= pts[-1][0]:
        chf = pts[-1][1] * area / pts[-1][0]          # beyond the largest: same price per m²
    else:
        (a0, p0), (a1, p1) = next((pts[i], pts[i + 1]) for i in range(len(pts) - 1) if area <= pts[i + 1][0])
        chf = p0 + (area - a0) / (a1 - a0) * (p1 - p0)
    step = step or 0.05
    return round(math.floor(chf / step + 0.5 + 1e-9) * step * 100)


def unit_cents(cfg: Config, paper_id: str, w_mm: float, h_mm: float) -> int:
    s = settings(cfg)
    if paper_id not in s["prices"]:
        raise ShopError("Dieses Papier ist zurzeit nicht erhältlich")
    if not s["price_points"]:
        raise ShopError("Keine Preispunkte eingerichtet")
    return price_cents(s["price_points"], s["prices"][paper_id], w_mm, h_mm, s["round_to_chf"])


def shipping_options(cfg: Config, subtotal_cents: int) -> list[dict]:
    out = []
    for m in settings(cfg)["shipping"]:
        cents = round(float(m.get("chf", 0)) * 100)
        free_from = round(float(m.get("free_from_chf", 0)) * 100)
        if free_from and subtotal_cents >= free_from:
            cents = 0
        out.append({"id": m["id"], "name": m["name"], "cents": cents,
                    "free_from_cents": free_from or None})
    return out


# ---------------------------------------------------------------- cart lines

def stock_overview(cfg: Config) -> dict | None:
    """The paper stock: from the printer database in test mode (same computer), otherwise as the
    printer PC last published it (status/lager.json)."""
    if cfg.printer.backend == "dryrun":
        conn = print_db.connect(cfg.paths.db)
        try:
            return stock.overview(cfg, conn)
        finally:
            conn.close()
    return stock.published(cfg)


def sheet_sizes(cfg: Config, paper_id: str, sizes: list, overview: dict | None) -> list[int]:
    """Indexes of the sizes a paper without roll can be ordered in now: not smaller than the smallest
    sheet the printer feeds, and a sheet that holds the print (with crop marks) is in stock."""
    avail = manual.usable_stock(cfg, overview)
    return [n for n, (a, b) in enumerate(sizes)
            if manual.sheet_size_ok(cfg, a, b) and manual.sheet_for(cfg, paper_id, a, b, avail)]


def upload_meta(cfg: Config, upload_id: str) -> dict:
    if not UPLOAD_ID.match(str(upload_id)):
        raise ShopError("Ungültiger Upload")
    meta = cfg.paths.uploads / upload_id / "meta.json"
    if not meta.is_file():
        raise ShopError("Das Bild ist nicht mehr auf dem Server. Bitte neu hochladen.")
    return json.loads(meta.read_text(encoding="utf-8"))


def check_line(cfg: Config, line: dict, overview: dict | None = None) -> dict:
    """Validate one cart line like the print intake will, so a paid order is never refused.
    overview: the paper stock, for papers without roll (looked up if not given)."""
    if not isinstance(line, dict):
        raise ShopError("Ungültige Position")
    meta = upload_meta(cfg, line.get("upload_id"))
    paper = line.get("paper")
    if paper not in cfg.papers:
        raise ShopError("Unbekanntes Papier")
    if paper not in settings(cfg)["prices"]:
        raise ShopError("Dieses Papier ist zurzeit nicht erhältlich")
    try:
        w, h = float(line["width_mm"]), float(line["height_mm"])
        border = float(line.get("border_mm") or 0)
        copies = int(line.get("copies", 1))
    except (KeyError, TypeError, ValueError):
        raise ShopError("Grösse, Rand oder Anzahl fehlt") from None
    if not (w > 0 and h > 0 and 1 <= copies <= 100):
        raise ShopError("Ungültige Grösse oder Anzahl")
    p = cfg.paper(paper)
    if not p.roll:                                  # single sheets: a sheet that holds it must be in stock
        if not manual.sheet_size_ok(cfg, w, h):
            raise ShopError(f"{p.name} gibt es nur als Einzelblatt, erst ab {manual.sheet_min_text(cfg)}")
        avail = manual.usable_stock(cfg, overview if overview is not None else stock_overview(cfg))
        if manual.sheet_for(cfg, paper, w, h, avail) is None:
            raise ShopError(f"{w / 10:g} × {h / 10:g} cm gibt es auf {p.name} zurzeit nicht "
                            "(kein passendes Blatt an Lager)")
    else:
        usable = p.roll_width_mm - 2 * cfg.layout.side_margin_mm
        if min(w, h) > usable:
            raise ShopError(f"Zu breit: höchstens {usable / 10:g} cm an der kurzen Seite")
        if max(w, h) > cfg.layout.max_length_mm - cfg.layout.lead_margin_mm - cfg.layout.trail_margin_mm:
            raise ShopError("Zu lang")
    if border < 0 or min(w, h) - 2 * border < 20:
        raise ShopError("Weisser Rand zu breit")
    fit = line.get("fit", "fill")
    if fit not in ("fill", "fit"):
        raise ShopError("Ungültige Bildeinpassung")
    crop = line.get("crop") if fit == "fill" else None
    if crop is not None:
        try:
            crop = {k: float(crop[k]) for k in ("x", "y", "w", "h")}
        except (TypeError, KeyError, ValueError):
            raise ShopError("Ungültiger Ausschnitt") from None
        if not (crop["w"] > 0 and crop["h"] > 0 and crop["x"] >= -1e-3 and crop["y"] >= -1e-3
                and crop["x"] + crop["w"] <= 1.001 and crop["y"] + crop["h"] <= 1.001):
            raise ShopError("Ausschnitt liegt ausserhalb des Bildes")

    inner_w, inner_h = w - 2 * border, h - 2 * border
    px_w, px_h = meta["width_px"], meta["height_px"]
    src_w, src_h = (px_w * crop["w"], px_h * crop["h"]) if crop else (px_w, px_h)
    dpi_w, dpi_h = src_w / (inner_w / 25.4), src_h / (inner_h / 25.4)
    dpi = min(dpi_w, dpi_h) if fit == "fill" else max(dpi_w, dpi_h)
    if dpi < cfg.layout.min_effective_dpi:
        raise ShopError(f"Auflösung zu gering ({int(dpi)} dpi, mindestens {cfg.layout.min_effective_dpi})")

    return {"upload_id": line["upload_id"], "paper": paper, "width_mm": w, "height_mm": h,
            "border_mm": border, "fit": fit, "crop": crop, "copies": copies, "dpi": round(dpi),
            "filename": meta.get("filename", "")}


def quote(cfg: Config, lines: list, shipping_id: str | None = None) -> dict:
    out, subtotal, ok = [], 0, True
    for line in lines if isinstance(lines, list) else []:
        try:
            item = check_line(cfg, line)
            unit = unit_cents(cfg, item["paper"], item["width_mm"], item["height_mm"])
            out.append({"ok": True, "unit_cents": unit, "total_cents": unit * item["copies"], "dpi": item["dpi"]})
            subtotal += unit * item["copies"]
        except ShopError as exc:
            ok = False
            out.append({"ok": False, "error": str(exc)})
    options = shipping_options(cfg, subtotal)
    chosen = next((o for o in options if o["id"] == shipping_id), options[0] if options else None)
    shipping = chosen["cents"] if chosen and out else 0
    total = subtotal + shipping
    rate = settings(cfg)["vat_percent"]
    return {"lines": out, "ok": ok and bool(out), "subtotal_cents": subtotal, "shipping": options,
            "shipping_id": chosen["id"] if chosen else None, "shipping_cents": shipping,
            "total_cents": total, "vat_percent": rate,
            "vat_cents": round(total * rate / (100 + rate)) if rate else 0,
            "currency": settings(cfg)["currency"]}


# ---------------------------------------------------------------- pickup dates

WEEKDAY_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
WINDOW = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_PICKUP = {
    # Concrete days on which someone is on site, each with its time windows. Nothing else is offered.
    "days": [],            # [{"date": "2027-01-09", "windows": ["10:00-14:00"], "note": ""}]
    "lead_days": 9,        # earliest pickup: print interval (7) + buffer (2), so the weekly run makes it
}


def get_pickup(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM settings WHERE key='pickup'").fetchone()
    p = json.loads(row["value"]) if row else json.loads(json.dumps(DEFAULT_PICKUP))
    if "days" not in p:                       # settings from the weekly-hours prototype
        p = {"days": [], "lead_days": p.get("lead_days", DEFAULT_PICKUP["lead_days"])}
    return p


def _windows(value, label: str) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    out = []
    for w in value or []:
        w = str(w).replace(" ", "").replace("–", "-").replace(".", ":")
        if not w:
            continue
        if not WINDOW.match(w) or w[:5] >= w[6:]:
            raise ShopError(f"{label}: «{w}» ist kein Zeitfenster wie 10:00-14:00")
        out.append(w)
    if not out:
        raise ShopError(f"{label}: bitte mindestens ein Zeitfenster angeben")
    return sorted(set(out))


def set_pickup(conn: sqlite3.Connection, data: dict, today: date | None = None) -> dict:
    """Validate and store the pickup days from the admin. Days in the past are dropped."""
    if not isinstance(data, dict):
        raise ShopError("Ungültige Einstellungen")
    today = today or date.today()
    days: dict[str, dict] = {}
    for d in data.get("days") or []:
        try:
            day = date.fromisoformat(str(d.get("date")))
        except (AttributeError, ValueError):
            raise ShopError("Abholtage: bitte bei jeder Zeile ein Datum wählen") from None
        label = f"{day.day}.{day.month}.{day.year}"
        if day.isoformat() in days:
            raise ShopError(f"{label} ist doppelt eingetragen")
        windows = _windows(d.get("windows"), label)
        if day >= today:
            days[day.isoformat()] = {"date": day.isoformat(), "windows": windows,
                                     "note": str(d.get("note") or "")[:100]}
    try:
        lead = int(data.get("lead_days"))
    except (TypeError, ValueError):
        raise ShopError("Vorlaufzeit muss eine ganze Zahl sein") from None
    if not 0 <= lead <= 60:
        raise ShopError("Vorlaufzeit: 0 bis 60 Tage")
    clean = {"days": sorted(days.values(), key=lambda d: d["date"]), "lead_days": lead}
    conn.execute("INSERT INTO settings(key, value) VALUES('pickup', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(clean),))
    return clean


def _day(d: dict) -> dict:
    day = date.fromisoformat(d["date"])
    return {"date": d["date"], "weekday": WEEKDAY_DE[day.weekday()], "windows": d["windows"],
            "note": d.get("note", "")}


def pickup_days(conn: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """All upcoming pickup days (admin view: also those inside the lead time)."""
    today = (today or date.today()).isoformat()
    return [_day(d) for d in get_pickup(conn)["days"] if d["date"] >= today]


def pickup_dates(conn: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """Days a customer can choose now: upcoming pickup days at least lead_days away."""
    today = today or date.today()
    first = (today + timedelta(days=get_pickup(conn)["lead_days"])).isoformat()
    return [d for d in pickup_days(conn, today) if d["date"] >= first]


def bookings(conn: sqlite3.Connection) -> dict[str, int]:
    """Open orders per pickup day."""
    rows = conn.execute("SELECT pickup_date, COUNT(*) n FROM orders WHERE pickup_date IS NOT NULL"
                        " AND status IN ('paid', 'ready') GROUP BY pickup_date")
    return {r["pickup_date"]: r["n"] for r in rows}


def check_pickup(conn: sqlite3.Connection, pickup: dict | None, days: list[dict] | None = None) -> tuple:
    """The customer's choice; (None, None) only if no day is offered at all (we arrange a date later)."""
    days = pickup_dates(conn) if days is None else days
    if not days and not (isinstance(pickup, dict) and pickup.get("date")):
        return None, None
    if not isinstance(pickup, dict) or not pickup.get("date") or not pickup.get("window"):
        raise ShopError("Bitte einen Abholtermin und ein Zeitfenster wählen")
    for d in days:
        if d["date"] == pickup["date"]:
            if pickup["window"] in d["windows"]:
                return d["date"], pickup["window"]
            raise ShopError("Dieses Zeitfenster gibt es an diesem Tag nicht")
    raise ShopError("An diesem Datum ist keine Abholung möglich. Bitte einen anderen Termin wählen.")


def set_order_pickup(cfg: Config, conn: sqlite3.Connection, order_no: str, pickup: dict | None) -> dict:
    """Admin: move an order to another pickup day (any upcoming one, lead time ignored) or to «open»."""
    order = get_order(conn, order_no)
    if order["status"] not in ("pending", "paid", "ready"):
        raise ShopError("Diese Bestellung ist abgeschlossen")
    if pickup and pickup.get("date"):
        when = check_pickup(conn, pickup, pickup_days(conn))
    else:
        when = (None, None)
    conn.execute("UPDATE orders SET pickup_date=?, pickup_window=? WHERE order_no=?", (*when, order_no))
    _update_due(cfg, conn, order_no, when[0])
    return {"pickup_date": when[0], "pickup_window": when[1]}


def _update_due(cfg: Config, conn: sqlite3.Connection, order_no: str, due: str | None) -> None:
    """Tell the printer about a moved date: in the waiting JSON files and in its queue."""
    for path in cfg.paths.inbox.glob(f"{order_no}-*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["due"] = due
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        stat = path.stat()
        os.replace(tmp, path)
        os.utime(path, (stat.st_atime, stat.st_mtime))
    if cfg.paths.db.exists():
        pconn = print_db.connect(cfg.paths.db)
        try:
            pconn.execute("UPDATE items SET due=? WHERE order_id=? AND status='queued'", (due, order_no))
        finally:
            pconn.close()


# ---------------------------------------------------------------- orders

def _check_customer(cfg: Config, c: dict) -> dict:
    if not isinstance(c, dict):
        raise ShopError("Adresse fehlt")
    clean = {k: str(c.get(k, "")).strip()[:200] for k in
             ("email", "name", "street", "zip", "city", "country", "phone", "note")}
    clean["note"] = str(c.get("note", "")).strip()[:1000]
    if not EMAIL.match(clean["email"]):
        raise ShopError("Bitte eine gültige E-Mail-Adresse angeben")
    for key, label in (("name", "Name"), ("street", "Strasse"), ("zip", "PLZ"), ("city", "Ort")):
        if not clean[key]:
            raise ShopError(f"{label} fehlt")
    if clean["country"] not in settings(cfg)["countries"]:
        raise ShopError("Bitte ein Land aus der Liste wählen")
    if clean["country"] in ("CH", "LI") and not re.fullmatch(r"\d{4}", clean["zip"]):
        raise ShopError("Die PLZ hat 4 Ziffern")
    return clean


def _next_order_no(conn: sqlite3.Connection) -> str:
    prefix = datetime.now().strftime("%y%m")
    row = conn.execute("SELECT value FROM counters WHERE name=?", (prefix,)).fetchone()
    value = (row["value"] if row else 0) + 1
    conn.execute("INSERT INTO counters(name, value) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET value=?",
                 (prefix, value, value))
    return f"{prefix}-{value:04d}"


def create_order(cfg: Config, conn: sqlite3.Connection, lines: list, customer: dict,
                 shipping_id: str, payment: str, pickup: dict | None = None) -> dict:
    if not isinstance(lines, list) or not lines:
        raise ShopError("Der Warenkorb ist leer")
    if len(lines) > 50:
        raise ShopError("Höchstens 50 Positionen pro Bestellung")
    customer = _check_customer(cfg, customer)
    pickup_date, pickup_window = check_pickup(conn, pickup) if shipping_id == "pickup" else (None, None)
    q = quote(cfg, lines, shipping_id)
    if not q["ok"]:
        errors = [f"Position {i + 1}: {l['error']}" for i, l in enumerate(q["lines"]) if not l["ok"]]
        raise ShopError("; ".join(errors))
    if q["shipping_id"] != shipping_id:
        raise ShopError("Unbekannte Liefer- oder Abholart")
    items = [check_line(cfg, line) for line in lines]

    token = secrets.token_urlsafe(16)
    conn.execute("BEGIN IMMEDIATE")
    try:
        order_no = _next_order_no(conn)
        conn.execute(
            "INSERT INTO orders(order_no, token, status, email, customer, shipping_id, subtotal_cents,"
            " shipping_cents, total_cents, vat_cents, payment, created_at, pickup_date, pickup_window)"
            " VALUES(?,?,'pending_payment',?,?,?,?,?,?,?,?,?,?,?)",
            (order_no, token, customer["email"], json.dumps(customer, ensure_ascii=False), shipping_id,
             q["subtotal_cents"], q["shipping_cents"], q["total_cents"], q["vat_cents"], payment,
             print_db.now_iso(), pickup_date, pickup_window))
        for n, (item, priced) in enumerate(zip(items, q["lines"]), start=1):
            stored = {k: item[k] for k in ("paper", "width_mm", "height_mm", "border_mm", "fit", "crop", "filename")}
            conn.execute("INSERT INTO order_lines(order_no, line_no, upload_id, item, copies, unit_cents)"
                         " VALUES(?,?,?,?,?,?)",
                         (order_no, n, item["upload_id"], json.dumps(stored), item["copies"], priced["unit_cents"]))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # Keep a copy of each picture with the order: uploads are cleaned up after a few days.
    folder = shop_dir(cfg) / "orders" / order_no
    folder.mkdir(parents=True, exist_ok=True)
    for n, item in enumerate(items, start=1):
        meta = upload_meta(cfg, item["upload_id"])
        src = cfg.paths.uploads / item["upload_id"]
        shutil.copy2(src / f"original{meta['ext']}", folder / f"{n}{meta['ext']}")
        make_thumb(src / "preview.jpg", item, folder / f"{n}_thumb.jpg")
    return {"order_no": order_no, "token": token, "total_cents": q["total_cents"]}


def make_thumb(preview: Path, item: dict, dest: Path) -> None:
    """Small picture of the print as ordered: paper, white border, chosen part of the image."""
    w, h, b = item["width_mm"], item["height_mm"], item["border_mm"]
    k = THUMB_PX / max(w, h)
    sheet = Image.new("RGB", (max(1, round(w * k)), max(1, round(h * k))), "white")
    aw, ah = round((w - 2 * b) * k), round((h - 2 * b) * k)
    with Image.open(preview) as img:
        img = img.convert("RGB")
        iw, ih = img.size
        if item["fit"] == "fill":
            c = item["crop"] or _centre_crop(iw, ih, aw / ah)
            part = img.crop((round(c["x"] * iw), round(c["y"] * ih),
                             round((c["x"] + c["w"]) * iw), round((c["y"] + c["h"]) * ih)))
            sheet.paste(part.resize((max(1, aw), max(1, ah))), (round(b * k), round(b * k)))
        else:
            scale = min(aw / iw, ah / ih)
            fw, fh = max(1, round(iw * scale)), max(1, round(ih * scale))
            sheet.paste(img.resize((fw, fh)), (round(b * k + (aw - fw) / 2), round(b * k + (ah - fh) / 2)))
    sheet.save(dest, "JPEG", quality=85)


def _centre_crop(iw: int, ih: int, ratio: float) -> dict:
    if iw / ih > ratio:
        w = ih * ratio / iw
        return {"x": (1 - w) / 2, "y": 0.0, "w": w, "h": 1.0}
    h = iw / ratio / ih
    return {"x": 0.0, "y": (1 - h) / 2, "w": 1.0, "h": h}


def get_order(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_no=?", (order_no,)).fetchone()
    if not row:
        raise ShopError("Bestellung nicht gefunden")
    return row


def pay(cfg: Config, conn: sqlite3.Connection, order_no: str, success: bool) -> None:
    """Record the payment result. Only call after the payment is verified (test page or provider webhook)."""
    order = get_order(conn, order_no)
    if order["status"] != "pending_payment":
        return  # already handled (double click, webhook retry)
    conn.execute("UPDATE orders SET status=?, paid_at=? WHERE order_no=? AND status='pending_payment'",
                 ("paid" if success else "cancelled", print_db.now_iso() if success else None, order_no))
    if success:
        hand_over(cfg, conn, order_no)


def hand_over(cfg: Config, conn: sqlite3.Connection, order_no: str) -> None:
    """Write the paid order into the print inbox. Safe to call again: already written lines are skipped."""
    order = get_order(conn, order_no)
    if order["status"] not in ("paid", "ready", "picked_up") or order["handed_over_at"]:
        return
    inbox = cfg.paths.inbox
    inbox.mkdir(parents=True, exist_ok=True)
    folder = shop_dir(cfg) / "orders" / order_no
    for line in conn.execute("SELECT * FROM order_lines WHERE order_no=? ORDER BY line_no", (order_no,)):
        item = json.loads(line["item"])
        item_id = f"{order_no}-{line['line_no']}"
        image = next(p for p in folder.iterdir() if p.stem == str(line["line_no"]))
        final = inbox / f"{item_id}.json"
        if final.exists():
            continue
        shutil.copy2(image, inbox / f"{item_id}{image.suffix}")
        data = {"order_id": order_no, "item_id": item_id, "image": f"{item_id}{image.suffix}",
                "width_mm": item["width_mm"], "height_mm": item["height_mm"], "paper": item["paper"],
                "fit": item["fit"], "border_mm": item["border_mm"], "copies": line["copies"],
                "created_at": order["paid_at"] or print_db.now_iso()}
        if item["crop"]:
            data["crop"] = item["crop"]
        if order["pickup_date"]:
            data["due"] = order["pickup_date"]
        data["label"] = json.loads(order["customer"])["name"]  # printed next to the crop marks, for sorting
        tmp = inbox / f"{item_id}.json.tmp"
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, final)
        past = time.time() - intake.SETTLE_SECONDS - 1  # complete: the intake need not wait
        os.utime(final, (past, past))
    conn.execute("UPDATE orders SET handed_over_at=? WHERE order_no=?", (print_db.now_iso(), order_no))


def _line_status(cfg: Config, pconn: sqlite3.Connection, item_id: str, copies: int) -> tuple[str, str]:
    ids = [item_id] if copies == 1 else [f"{item_id}-k{n}" for n in range(1, copies + 1)]
    marks = ','.join('?' * len(ids))
    rows = pconn.execute(f"SELECT status FROM items WHERE item_id IN ({marks}) OR reprint_of IN ({marks})",
                         ids + ids).fetchall()                 # reprints after a misprint count too
    states = {r["status"] for r in rows}
    if not rows:
        return "received", "Eingegangen"
    if states == {"printed"}:
        return "printed", "Gedruckt"
    if "held" in states:
        return "check", "In Prüfung"
    if "batched" in states or "printed" in states:
        return "printing", "Wird gedruckt"
    if "station" in states:
        return "queued", "Wartet auf den Druck auf Einzelblatt"
    return "queued", "Wartet auf den nächsten Druck"


def order_view(cfg: Config, conn: sqlite3.Connection, order: sqlite3.Row) -> dict:
    """What the customer may see about an order."""
    pconn = print_db.connect(cfg.paths.db)
    try:
        lines = []
        for line in conn.execute("SELECT * FROM order_lines WHERE order_no=? ORDER BY line_no", (order["order_no"],)):
            item = json.loads(line["item"])
            state, text = ("pending", "Zahlung offen") if order["status"] == "pending_payment" else \
                _line_status(cfg, pconn, f"{order['order_no']}-{line['line_no']}", line["copies"])
            if order["status"] in ("ready", "picked_up"):
                state, text = order["status"], STATUS_TEXT[order["status"]]
            lines.append({"line_no": line["line_no"], "copies": line["copies"], "unit_cents": line["unit_cents"],
                          "paper": item["paper"], "paper_name": paper_name(cfg, item["paper"]),
                          "width_mm": item["width_mm"], "height_mm": item["height_mm"],
                          "border_mm": item["border_mm"], "fit": item["fit"], "filename": item.get("filename", ""),
                          "thumb": f"/shop-thumbs/{order['order_no']}/{order['token']}/{line['line_no']}.jpg",
                          "state": state, "state_text": text})
    finally:
        pconn.close()
    customer = json.loads(order["customer"])
    return {"order_no": order["order_no"], "token": order["token"], "status": order["status"],
            "status_text": STATUS_TEXT.get(order["status"], order["status"]),
            "created_at": order["created_at"], "paid_at": order["paid_at"], "ready_at": order["ready_at"],
            "picked_up_at": order["picked_up_at"], "pickup_info": settings(cfg)["pickup_info"],
            "pickup_date": order["pickup_date"], "pickup_window": order["pickup_window"],
            "customer": customer, "shipping_id": order["shipping_id"],
            "shipping_name": next((s["name"] for s in settings(cfg)["shipping"] if s["id"] == order["shipping_id"]),
                                  order["shipping_id"]),
            "subtotal_cents": order["subtotal_cents"], "shipping_cents": order["shipping_cents"],
            "total_cents": order["total_cents"], "vat_cents": order["vat_cents"],
            "vat_percent": settings(cfg)["vat_percent"], "currency": settings(cfg)["currency"],
            "payment": order["payment"], "lines": lines}


def find_order(conn: sqlite3.Connection, order_no: str, email: str | None = None, token: str | None = None):
    order = get_order(conn, order_no)
    if token and secrets.compare_digest(order["token"], token):
        return order
    if email and order["email"].lower() == email.strip().lower():
        return order
    raise ShopError("Bestellung nicht gefunden")


def thumb_path(cfg: Config, conn: sqlite3.Connection, order_no: str, token: str, line_no: int) -> Path:
    find_order(conn, order_no, token=token)
    return shop_dir(cfg) / "orders" / order_no / f"{int(line_no)}_thumb.jpg"


DONE = ("picked_up", "cancelled")       # finished orders: tab «Abgeschlossen», not «Bestellungen & Druck»


def _admin_row(cfg: Config, conn: sqlite3.Connection, o) -> dict:
    view = order_view(cfg, conn, o)
    return ({k: view[k] for k in ("order_no", "token", "status", "status_text", "created_at", "paid_at", "ready_at",
                                  "picked_up_at", "total_cents", "lines", "pickup_date", "pickup_window")}
            | {"name": view["customer"]["name"], "email": view["customer"]["email"],
               "phone": view["customer"].get("phone", ""),
               "city": f"{view['customer']['zip']} {view['customer']['city']}"})


def admin_orders(cfg: Config, conn: sqlite3.Connection) -> list[dict]:
    """Orders still to do (not picked up or cancelled), newest first."""
    rows = conn.execute(f"SELECT * FROM orders WHERE status NOT IN ({','.join('?' * len(DONE))})"
                        " ORDER BY created_at DESC LIMIT 300", DONE)
    return [_admin_row(cfg, conn, o) for o in rows]


def _local_month(iso: str | None) -> str:
    return print_db.parse_iso(iso).astimezone().strftime("%Y-%m") if iso else ""


def done_orders(cfg: Config, conn: sqlite3.Connection, month: str = "", query: str = "",
                offset: int = 0, limit: int = 50) -> dict:
    """Finished orders (picked up or cancelled), newest first; month YYYY-MM by pickup, query in
    number, name or e-mail. Also the months that have finished orders."""
    rows = conn.execute(f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(DONE))})"
                        " ORDER BY COALESCE(picked_up_at, created_at) DESC", DONE).fetchall()
    months = sorted({_local_month(o["picked_up_at"] or o["created_at"]) for o in rows}, reverse=True)
    q = " ".join(str(query or "").lower().split())
    hits = []
    for o in rows:
        if month and _local_month(o["picked_up_at"] or o["created_at"]) != month:
            continue
        if q:
            c = json.loads(o["customer"])
            if q not in " ".join([o["order_no"], o["email"] or "", c.get("name", ""), c.get("email", "")]).lower():
                continue
        hits.append(o)
    offset, limit = max(0, int(offset)), max(1, min(int(limit), 200))
    return {"orders": [_admin_row(cfg, conn, o) for o in hits[offset:offset + limit]], "total": len(hits),
            "offset": offset, "limit": limit, "months": months,
            "total_cents": sum(o["total_cents"] for o in hits if o["status"] == "picked_up")}


def active_order_numbers(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(f"SELECT order_no FROM orders WHERE status NOT IN ({','.join('?' * len(DONE))})", DONE)]


def advance(conn: sqlite3.Connection, order_no: str, to: str) -> None:
    """Admin steps: paid -> ready (cut and packed) -> picked_up."""
    order = get_order(conn, order_no)
    if NEXT_STATUS.get(order["status"]) != to:
        raise ShopError(f"Von «{STATUS_TEXT.get(order['status'], order['status'])}» geht es nicht zu «{STATUS_TEXT.get(to, to)}»")
    column = {"ready": "ready_at", "picked_up": "picked_up_at"}[to]
    conn.execute(f"UPDATE orders SET status=?, {column}=? WHERE order_no=? AND status=?",
                 (to, print_db.now_iso(), order_no, order["status"]))
