"""What a print costs: purchases of paper and ink («Einkäufe»), and the calculation per size.

Purchases (table purchases, owned by the printer PC like the stock):
- roll: one row per roll with its own price. spare = on the shelf, active = in use (at most one per
  paper; stock.amount is its rest), used = finished. waste = what was left when it was finished.
- sheet: a pack of single sheets of one format. ink: cartridges, amount in ml.
Sheets and ink are used up oldest first; their price is the average of what is still there.

Prices are entered without VAT, in rappen (price_cents, for the whole row). Every batch keeps what
its paper and ink cost when it was printed (batches.paper_cents, ink_cents), NULL if the price was
not known. batches.lot_id names the roll or pack it came from: the paper book (paper_book) lists what became of
every roll and pack of sheets, and a corrected price or length corrects its batches too (correct).
Ink is an estimate: printed area × ml per A4. Until there are own values and purchases
the printer model's guide values count ([ink] in printer.toml; ink_settings, ink_price).

print_cost() works on the prices published in status/lager.json, so the online admin can use it.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date
from typing import TYPE_CHECKING

from . import db

if TYPE_CHECKING:
    from .config import Config

A4_MM2 = 210 * 297
FILL_START = 0.7            # how much of the paper is used (prints with their safety margin) until measured
FILL_BATCHES = 5            # measured from this many roll sheets on …
FILL_LAST = 30              # … the average of the last ones
NO_PRICES = {"papers": {}, "ink": {"ml_a4": None, "ml_papers": {}, "cents_ml": None, "left_ml": 0}}
OTHER = ("manuell-", "lokal-")            # order ids of events and of imports at the printer PC
KINDS = ("sheet_price", "buy_roll", "start_roll", "roll_price", "buy_sheets", "buy_ink", "ink_use", "fill_start", "lot_price", "lot_remove")
FIELDS = ("lot", "percent", "chf", "pack", "supplier", "note", "bought_on", "start", "keep_old", "ml", "ml_a4", "ml_papers", "tank_ml", "tank_chf")


class CostError(ValueError):
    pass


def _num(value, low: float, high: float, what: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise CostError(f"{what}: bitte eine Zahl") from None
    if not math.isfinite(v) or not low <= v <= high:
        raise CostError(f"{what}: {low:g} bis {high:g}")
    return v


def cents(value, what: str = "Einkaufspreis") -> int:
    return round(_num(value, 0, 100_000, f"{what} (CHF)") * 100)


def _text(value, n: int = 80) -> str:
    return " ".join(str(value or "").split())[:n]


def _day(value) -> str:
    if not value:
        return date.today().isoformat()
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise CostError("Kaufdatum: Tag, Monat und Jahr angeben") from None


def check(cfg: Config, data: dict) -> dict:
    """Check a change from a page; returns the clean values. Used before a request is sent as well."""
    kind = data.get("kind")
    out = {"kind": kind, "by": _text(data.get("by"))}
    if kind in ("buy_roll", "roll_price", "buy_sheets", "sheet_price"):
        paper = data.get("paper")
        if paper not in cfg.papers:
            raise CostError("Unbekanntes Papier")
        if kind in ("buy_roll", "roll_price") and not cfg.papers[paper].roll:
            raise CostError(f"{cfg.papers[paper].name} gibt es nur als Einzelblatt")
        out["paper"] = paper
    if kind in ("buy_roll", "roll_price"):
        out["mm"] = round(_num(data.get("mm"), 100, 200_000, "Länge der Rolle (mm)"), 1)
    if kind in ("buy_roll", "roll_price", "buy_sheets", "sheet_price", "buy_ink", "lot_price"):
        out["chf"] = cents(data.get("chf")) / 100
        clean = {"supplier": lambda v: _text(v), "note": lambda v: _text(v, 200), "bought_on": _day}
        out.update({k: f(data.get(k)) for k, f in clean.items() if kind != "lot_price" or k in data})   # a correction: only what is given
    if kind == "lot_price" and data.get("mm") not in (None, ""):
        out["mm"] = round(_num(data["mm"], 100, 200_000, "Länge der Rolle (mm)"), 1)
    if kind in ("buy_roll", "buy_ink"):
        out["count"] = int(_num(data.get("count") or 1, 1, 100, "Anzahl"))
    if kind == "buy_roll":
        out.update(start=bool(data.get("start")), keep_old=bool(data.get("keep_old")))
    if kind in ("buy_sheets", "sheet_price"):
        out["count"] = int(_num(data.get("count"), 1, 100_000, "Anzahl Blätter"))
        out["format"] = str(data.get("format") or "")
        if out["format"] == "custom":                # own size, in mm
            a, b = sorted(_num(data.get(k), 50, 3000, "Blattgrösse (mm)") for k in ("width_mm", "height_mm"))
            out["format"] = f"{a:g}x{b:g}"           # as stock.sheet_key
        if not out["format"] or len(out["format"]) > 30:
            raise CostError("Unbekanntes Blattformat")
        if data.get("pack") not in (None, ""):        # sheets per box: suggested at the next purchase
            out["pack"] = int(_num(data["pack"], 1, 10_000, "Blatt pro Packung"))
    if kind == "buy_ink":
        out["ml"] = _num(data.get("ml"), 1, 5000, "Inhalt (ml)")
    if kind == "ink_use":
        out["ml_a4"] = _num(data.get("ml_a4"), 0, 50, "Tinte pro A4 (ml)") if data.get("ml_a4") not in (None, "") else None
        per = data.get("ml_papers") if isinstance(data.get("ml_papers"), dict) else {}
        out["ml_papers"] = {p: _num(v, 0, 50, "Tinte pro A4 (ml)") for p, v in per.items()
                            if p in cfg.papers and v not in (None, "")}
        own = data.get("tank_chf") not in (None, "")      # own guide price of a cartridge, else the model's
        out["tank_ml"] = _num(data.get("tank_ml"), 1, 5000, "Inhalt (ml)") if own else None
        out["tank_chf"] = cents(data["tank_chf"], "Preis pro Patrone") / 100 if own else None
    if kind == "fill_start":
        out["percent"] = _num(data.get("percent"), 20, 100, "Platzausnutzung (%)")
    if kind in ("start_roll", "lot_price", "lot_remove"):
        out["lot"] = int(_num(data.get("lot"), 1, 1e12, "Einkauf"))
    if kind == "start_roll":
        out["keep_old"] = bool(data.get("keep_old"))
    if kind not in KINDS:
        raise CostError("Unbekannte Änderung")
    return out


# ---------------------------------------------------------------- purchases

def lot(conn: sqlite3.Connection, lot_id: int):
    row = conn.execute("SELECT * FROM purchases WHERE id=?", (lot_id,)).fetchone()
    if row is None:
        raise CostError("Diesen Einkauf gibt es nicht (mehr)")
    return row


def active_roll(conn: sqlite3.Connection, paper: str):
    return conn.execute("SELECT * FROM purchases WHERE kind='roll' AND paper_id=? AND state='active'", (paper,)).fetchone()


def add(conn: sqlite3.Connection, kind: str, paper: str, fmt: str, amount: float, price: int, state: str, data: dict,
        remaining: float | None = None) -> int:
    now = db.now_iso()
    return conn.execute(
        "INSERT INTO purchases(kind, paper_id, format, amount, remaining, price_cents, supplier, note, bought_on, at, by,"
        " state, opened_at, pack) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (kind, paper, fmt, amount, amount if remaining is None else remaining, price, data.get("supplier") or "",
         data.get("note") or "", data.get("bought_on") or date.today().isoformat(), now, data.get("by") or "", state,
         now if state == "active" else None, data.get("pack"))).lastrowid


def packs(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Sheets per box at the last purchase: {paper: {format: count}}."""
    out: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT paper_id, format, pack FROM purchases WHERE kind='sheet' AND pack > 0 ORDER BY bought_on, id"):
        out.setdefault(r["paper_id"], {})[r["format"]] = r["pack"]
    return out


def put_away(conn: sqlite3.Connection, paper: str, rest: float, keep: bool) -> None:
    """The roll in use comes out: back on the shelf (keep), or finished, its rest is waste."""
    old = active_roll(conn, paper)
    if old is None:
        return
    rest = min(max(rest, 0.0), old["amount"])
    if keep and rest > 0:
        conn.execute("UPDATE purchases SET state='spare', remaining=? WHERE id=?", (rest, old["id"]))
    else:
        conn.execute("UPDATE purchases SET state='used', remaining=0, waste=?, finished_at=? WHERE id=?",
                     (rest, db.now_iso(), old["id"]))


def set_rest(conn: sqlite3.Connection, paper: str, mm: float) -> None:
    """The rest of the roll in use was measured or counted down."""
    conn.execute("UPDATE purchases SET remaining=MIN(?, amount) WHERE kind='roll' AND paper_id=? AND state='active'", (mm, paper))


def take(conn: sqlite3.Connection, kind: str, paper: str, fmt: str, amount: float) -> None:
    """Use up sheets or ink, oldest purchase first."""
    for r in conn.execute("SELECT id, remaining FROM purchases WHERE kind=? AND paper_id=? AND format=? AND state='open'"
                          " ORDER BY bought_on, id", (kind, paper, fmt)).fetchall():
        if amount <= 0:
            return
        used = min(amount, r["remaining"])
        amount -= used
        rest = r["remaining"] - used
        conn.execute("UPDATE purchases SET remaining=?, state=?, finished_at=? WHERE id=?",
                     (rest, "open" if rest > 1e-6 else "used", None if rest > 1e-6 else db.now_iso(), r["id"]))


def sheets_left(conn: sqlite3.Connection, paper: str, fmt: str, count: float) -> None:
    """Sheets were counted: the purchases must not show more than there are."""
    have = conn.execute("SELECT COALESCE(SUM(remaining), 0) FROM purchases WHERE kind='sheet' AND paper_id=? AND format=?"
                        " AND state='open'", (paper, fmt)).fetchone()[0]
    if have > count:
        take(conn, "sheet", paper, fmt, have - count)


# ---------------------------------------------------------------- paper book
# batches.lot_id: the roll or pack of sheets a batch was printed on. A sheet batch uses one sheet.

QTY = "CASE WHEN COALESCE(b.medium, 'roll') = 'roll' THEN COALESCE(b.length_mm, 0) ELSE 1 END"


def _printed(conn: sqlite3.Connection, lot_id: int) -> float:
    return conn.execute(f"SELECT COALESCE(SUM({QTY}), 0) FROM batches b WHERE lot_id=?", (lot_id,)).fetchone()[0]


def _reprice(conn: sqlite3.Connection, lot_id: int) -> None:
    r = lot(conn, lot_id)
    conn.execute(f"UPDATE batches AS b SET paper_cents = {QTY} * ? / ? WHERE lot_id=?", (r["price_cents"], r["amount"], lot_id))


def correct(conn: sqlite3.Connection, row, price: int, amount: float) -> None:
    """Price (or length of a roll) was entered wrongly: also right for everything already printed on it."""
    fresh = row["state"] == "spare" and row["remaining"] == row["amount"]
    spoken_for = row["remaining"] + row["waste"] + _printed(conn, row["id"])
    if not fresh and amount < row["amount"] and amount < spoken_for - 1:
        raise CostError(f"Zu kurz: gedruckt und noch da sind zusammen {spoken_for / 1000:.2f} m. Zuerst die Restlänge korrigieren")
    conn.execute("BEGIN")
    conn.execute("UPDATE purchases SET price_cents=?, amount=?, remaining=? WHERE id=?",
                 (price, amount, amount if fresh else row["remaining"], row["id"]))
    _reprice(conn, row["id"])
    conn.execute("COMMIT")


def adopt(conn: sqlite3.Connection, lot_id: int) -> int:
    """A price entered late, for paper already in use: what is missing from it went into the last
    batches on this paper that belong to no roll or pack yet. Returns how many."""
    r = lot(conn, lot_id)
    left, n = r["amount"] - r["remaining"] - r["waste"], 0
    medium = "roll" if r["kind"] == "roll" else f"sheet:{r['format']}"
    for b in conn.execute(f"SELECT b.batch_id, {QTY} AS qty FROM batches b WHERE b.paper_id=? AND COALESCE(b.medium, 'roll')=?"
                          " AND b.lot_id IS NULL AND b.status IN ('sent', 'unknown') ORDER BY COALESCE(b.sent_at, b.created_at) DESC, b.rowid DESC",
                          (r["paper_id"], medium)).fetchall():
        if b["qty"] > left + 0.5:
            break
        left -= b["qty"]
        n += conn.execute("UPDATE batches SET lot_id=? WHERE batch_id=?", (lot_id, b["batch_id"])).rowcount
    _reprice(conn, lot_id)
    return n


def without_price(conn: sqlite3.Connection, paper: str, fmt: str, count: float) -> float:
    """How many of the sheets in stock belong to no purchase."""
    return max(count - conn.execute("SELECT COALESCE(SUM(remaining), 0) FROM purchases WHERE kind='sheet' AND paper_id=? AND format=?"
                                    " AND state='open'", (paper, fmt)).fetchone()[0], 0)


def paper_book(cfg: Config, conn: sqlite3.Connection, limit: int = 400) -> list[dict]:
    """Every roll and pack of sheets, newest first: what it cost, what was printed on it, what was
    left over. Amounts in mm or sheets, money in rappen. sold/other in a batch let the shop add the
    income (shop/costs.py): prints per order line, printed area per event or import."""
    sold: dict[str, dict] = {}
    for i in conn.execute("SELECT i.batch_id, i.item_id, i.order_id, i.reprint_of, i.width_mm * i.height_mm AS area FROM items i"
                          " JOIN batches b ON b.batch_id = i.batch_id WHERE b.lot_id IS NOT NULL"):
        s = sold.setdefault(i["batch_id"], {"prints": 0, "area_mm2": 0.0, "sold": {}, "other": {}})
        s["prints"] += 1
        s["area_mm2"] += i["area"]
        if i["order_id"].startswith(OTHER):
            s["other"][i["order_id"]] = s["other"].get(i["order_id"], 0) + (0 if i["reprint_of"] else i["area"])
        elif not i["reprint_of"]:                    # a reprint brings in nothing, the misprint had the income
            line = re.sub(r"-k\d+$", "", i["item_id"])
            s["sold"][line] = s["sold"].get(line, 0) + 1
    batches: dict[int, list] = {}
    for b in conn.execute(f"SELECT b.lot_id, b.batch_id, {QTY} AS qty, b.paper_cents, b.ink_cents, COALESCE(b.sent_at, b.created_at) AS at"
                          " FROM batches b WHERE b.lot_id IS NOT NULL ORDER BY at DESC"):
        batches.setdefault(b["lot_id"], []).append({"batch": b["batch_id"], "at": b["at"], "amount": round(b["qty"], 1), "cents": b["paper_cents"], "ink_cents": b["ink_cents"],
                                                    **sold.get(b["batch_id"], {"prints": 0, "area_mm2": 0, "sold": {}, "other": {}})})
    out = []
    for r in conn.execute("SELECT * FROM purchases WHERE kind IN ('roll', 'sheet') ORDER BY bought_on DESC, id DESC LIMIT ?", (limit,)):
        mine, unit, p = batches.get(r["id"], []), r["price_cents"] / r["amount"], cfg.papers.get(r["paper_id"])
        printed, area = sum(b["amount"] for b in mine), sum(b["area_mm2"] for b in mine)
        used = max(r["amount"] - r["remaining"] - r["waste"], 0)
        out.append({**{k: r[k] for k in ("id", "kind", "paper_id", "format", "amount", "remaining", "waste", "price_cents", "supplier", "note",
                                         "bought_on", "state", "opened_at", "finished_at")},
                    "name": p.name if p else r["paper_id"], "used": round(used, 1), "printed": round(printed, 1), "unexplained": round(used - printed, 1),
                    "used_cents": used * unit, "waste_cents": r["waste"] * unit, "left_cents": r["remaining"] * unit,
                    "ink_cents": sum(b["ink_cents"] or 0 for b in mine), "prints": sum(b["prints"] for b in mine), "area_mm2": round(area),
                    # paper per m² of finished prints, with what was cut off (not the thrown away rest)
                    "cents_m2": sum(b["cents"] or 0 for b in mine) / area * 1e6 if area else None, "batches": mine})
    return out


def other_orders(conn: sqlite3.Connection) -> list[dict]:
    """Events and imports at the printer PC: their income is entered by hand. The newest first."""
    share = {r["batch_id"]: r["area"] for r in conn.execute(
        "SELECT batch_id, SUM(width_mm * height_mm) AS area FROM items WHERE batch_id IS NOT NULL GROUP BY batch_id")}
    out: dict[str, dict] = {}
    for i in conn.execute("SELECT i.order_id, i.paper_id, i.width_mm AS w, i.height_mm AS h, i.reprint_of, i.batch_id, b.paper_cents, b.ink_cents,"
                          " COALESCE(b.sent_at, b.created_at) AS at FROM items i JOIN batches b ON b.batch_id = i.batch_id"
                          " WHERE i.status = 'printed' AND (i.order_id LIKE 'manuell-%' OR i.order_id LIKE 'lokal-%') ORDER BY at DESC"):
        o = out.setdefault(i["order_id"], {"order_id": i["order_id"], "at": i["at"], "prints": 0, "area_mm2": 0.0, "cost_cents": 0.0, "paper_cents": 0.0, "ink_cents": 0.0, "unpriced": 0, "sizes": {}})
        area = i["w"] * i["h"]
        part = area / (share[i["batch_id"]] or 1)
        o["paper_cents"] += (i["paper_cents"] or 0) * part
        o["ink_cents"] += (i["ink_cents"] or 0) * part
        o["cost_cents"] = o["paper_cents"] + o["ink_cents"]
        o["unpriced"] += i["paper_cents"] is None
        o["prints"] += 1
        if not i["reprint_of"]:
            o["area_mm2"] += area
            key = (i["paper_id"], i["w"], i["h"])
            o["sizes"][key] = o["sizes"].get(key, 0) + 1
    return [{**o, "sizes": [[*k, n] for k, n in o["sizes"].items()]} for o in out.values()]


# ---------------------------------------------------------------- prices

def _unit(conn: sqlite3.Connection, kind: str, paper: str, fmt: str) -> float | None:
    """Rappen per sheet or ml: the average of what is there, else of the last purchase."""
    where = "kind=? AND paper_id=? AND format=?"
    r = conn.execute(f"SELECT SUM(price_cents * remaining / amount) AS c, SUM(remaining) AS n FROM purchases"
                     f" WHERE {where} AND state='open'", (kind, paper, fmt)).fetchone()
    if r["n"]:
        return r["c"] / r["n"]
    r = conn.execute(f"SELECT price_cents, amount FROM purchases WHERE {where} ORDER BY bought_on DESC, id DESC LIMIT 1",
                     (kind, paper, fmt)).fetchone()
    return r["price_cents"] / r["amount"] if r else None


def ink_key(cfg: Config) -> str:
    return f"ink_use:{cfg.model.id}"                 # how much ink it takes belongs to the printer


def ink_settings(cfg: Config, conn: sqlite3.Connection) -> dict:
    """Ink per A4: the own value, else the guide value of the printer model."""
    own = json.loads(db.get_meta(conn, ink_key(cfg)) or "{}")
    ml = own.get("ml_a4")
    return {"ml_a4": cfg.model.ink.ml_a4 if ml is None else ml, "ml_own": ml is not None, "ml_papers": own.get("ml_papers") or {},
            "tank_ml": own.get("tank_ml"), "tank_chf": own.get("tank_chf"),
            "model": {"name": cfg.model.name, "ml_a4": cfg.model.ink.ml_a4, "tanks": cfg.model.ink.tanks}}


def ink_price(cfg: Config, conn: sqlite3.Connection, settings: dict) -> tuple[float | None, str | None]:
    """Rappen per ml and where it comes from: purchases, the own price per cartridge, the model's."""
    if (bought := _unit(conn, "ink", "", "")) is not None:
        return bought, "bought"
    if settings["tank_chf"] is not None:
        return settings["tank_chf"] * 100 / settings["tank_ml"], "own"
    guide = cfg.model.ink.cents_ml
    return guide, None if guide is None else "model"


def fill_start(conn: sqlite3.Connection) -> float:
    return float(db.get_meta(conn, "fill_start") or FILL_START)


def fills(cfg: Config, conn: sqlite3.Connection) -> dict[str, dict]:
    """Per paper how much of the roll the prints with their safety margin really filled: the last
    sheets of this paper, else of all rolls, else the start value. {paper: {value, source, batches}}."""
    g = cfg.layout.gutter_mm
    rows = conn.execute(
        "SELECT b.paper_id, b.length_mm, SUM((i.width_mm + ?) * (i.height_mm + ?)) AS used FROM batches b"
        " JOIN items i ON i.batch_id = b.batch_id WHERE b.status = 'sent' AND COALESCE(b.medium, 'roll') = 'roll'"
        " AND b.length_mm > 0 GROUP BY b.batch_id ORDER BY COALESCE(b.sent_at, b.created_at) DESC", (g, g)).fetchall()
    rows = [(r["paper_id"], r["used"], r["length_mm"] * cfg.papers[r["paper_id"]].roll_width_mm) for r in rows
            if r["paper_id"] in cfg.papers and cfg.papers[r["paper_id"]].roll]

    def measured(part: list, source: str) -> dict | None:
        part = part[:FILL_LAST]
        if len(part) < FILL_BATCHES:
            return None
        value = sum(x[1] for x in part) / sum(x[2] for x in part)
        return {"value": round(min(max(value, 0.2), 1.0), 3), "source": source, "batches": len(part)}
    start = {"value": fill_start(conn), "source": "start", "batches": 0}
    everything = measured(rows, "all") or start
    return {p.id: (measured([x for x in rows if x[0] == p.id], "paper") or everything) if p.roll else start
            for p in cfg.papers.values()}


def ink_ml(settings: dict, paper: str, area_mm2: float) -> float | None:
    per = settings.get("ml_papers", {}).get(paper, settings.get("ml_a4"))
    return None if per is None else area_mm2 / A4_MM2 * per


def prices(cfg: Config, conn: sqlite3.Connection) -> dict:
    """Unit prices now: {papers: {id: {roll_cents_mm, roll_exact, sheets: {format: cents}}}, ink: {…}}."""
    papers, fill = {}, fills(cfg, conn)
    for p in cfg.papers.values():
        roll, exact = active_roll(conn, p.id), True
        if roll is None:                             # nothing known about the roll in use: the last one bought
            exact = False
            roll = conn.execute("SELECT * FROM purchases WHERE kind='roll' AND paper_id=? ORDER BY bought_on DESC, id DESC"
                                " LIMIT 1", (p.id,)).fetchone()
        fmts = [r["format"] for r in conn.execute("SELECT DISTINCT format FROM purchases WHERE kind='sheet' AND paper_id=?", (p.id,))]
        papers[p.id] = {"roll_cents_mm": roll["price_cents"] / roll["amount"] if roll else None, "roll_exact": bool(roll) and exact, "fill": fill[p.id],
                        "sheets": {f: _unit(conn, "sheet", p.id, f) for f in fmts}}
    left = conn.execute("SELECT COALESCE(SUM(remaining), 0) FROM purchases WHERE kind='ink' AND state='open'").fetchone()[0]
    ink = ink_settings(cfg, conn)
    per_ml, source = ink_price(cfg, conn, ink)
    return {"papers": papers, "fill_start": fill_start(conn),
            "ink": {**ink, "cents_ml": per_ml, "price_source": source, "left_ml": round(left, 1)}}


def overview(cfg: Config, conn: sqlite3.Connection) -> dict:
    lots = [dict(r) for r in conn.execute(
        "SELECT * FROM purchases ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'open' THEN 1 WHEN 'spare' THEN 1 ELSE 2 END,"
        " bought_on DESC, id DESC LIMIT 300")]
    return {**prices(cfg, conn), "lots": lots, "book": paper_book(cfg, conn), "others": other_orders(conn)}


# ---------------------------------------------------------------- one print

def print_cost(cfg: Config, price: dict, paper: str, w: float, h: float, border: float = 0.0) -> dict:
    """What a print of this size costs, in rappen.

    Paper needed = print with its safety margin (the gap for crop marks and label) / how much of the
    paper is really filled (fills: roll margins, unused strips and gaps are in there), at most what
    it needs on its own (alone_cents). Single sheet: the smallest format with a known price it fits
    on; if several fit, shared by as many as the start value of the filling says."""
    from . import manual
    lay, p, info = cfg.layout, cfg.papers[paper], price["papers"].get(paper) or {}
    out = {"medium": None, "paper_cents": None, "alone_paper_cents": None, "ink_ml": None, "ink_cents": None, "cents": None,
           "alone_cents": None, "used_mm2": None, "print_mm2": w * h, "safe_mm2": None, "fill": None, "missing": []}
    if p.roll:
        g, usable = lay.gutter_mm, p.roll_width_mm - 2 * lay.side_margin_mm
        ways = [b for a, b in ((w, h), (h, w)) if a <= usable + 1]
        if ways:
            fill = (info.get("fill") or {}).get("value") or FILL_START
            alone = max(min(ways) + lay.lead_margin_mm + lay.trail_margin_mm, lay.min_length_mm)
            safe = (w + g) * (h + g)
            mm = min(safe / fill / p.roll_width_mm, alone)
            out.update(medium="roll", used_mm2=round(mm * p.roll_width_mm), roll_mm=round(mm, 1), safe_mm2=safe, fill=fill)
            if info.get("roll_cents_mm") is not None:
                out.update(paper_cents=mm * info["roll_cents_mm"], alone_paper_cents=alone * info["roll_cents_mm"])
    if out["paper_cents"] is None:                   # no roll, or no price for it: a single sheet
        for sh in sorted(((f, c) for f, c in (info.get("sheets") or {}).items() if c is not None and manual._format_dims(cfg, f)),
                         key=lambda x: math.prod(manual._format_dims(cfg, x[0]))):
            n = manual.sheet_fits(cfg, paper, sh[0], w, h)
            if n:
                part = min(1.0, 1 / (n * price.get("fill_start", FILL_START)))
                out.update(medium=f"sheet:{sh[0]}", paper_cents=sh[1] * part, alone_paper_cents=sh[1], per_sheet=n, fill=None,
                           safe_mm2=None, used_mm2=round(math.prod(manual._format_dims(cfg, sh[0])) * part))
                break
    ink = price["ink"]
    ml = ink_ml(ink, paper, max(w - 2 * border, 0) * max(h - 2 * border, 0))
    if ml is not None:
        out["ink_ml"] = round(ml, 2)
        if ink.get("cents_ml") is not None:
            out["ink_cents"] = ml * ink["cents_ml"]
    if out["paper_cents"] is None:
        out["missing"].append("Papierpreis")
    else:
        out["cents"] = out["paper_cents"] + (out["ink_cents"] or 0)
        out["alone_cents"] = out["alone_paper_cents"] + (out["ink_cents"] or 0)
    if out["ink_cents"] is None:
        out["missing"].append("Tinte")
    return out


# ---------------------------------------------------------------- what a batch really cost

def book(cfg: Config, conn: sqlite3.Connection, batch_id: str) -> None:
    """Note on a printed batch what it cost and take its ink off. Before the paper is taken off."""
    b = conn.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
    if b is None:
        return
    medium = b["medium"] or "roll"
    r = None
    if medium == "roll":
        r = active_roll(conn, b["paper_id"])
        paper = (b["length_mm"] or 0) * r["price_cents"] / r["amount"] if r else None
    else:
        fmt = medium.split(":", 1)[1]                # the oldest pack is used up first, as in take
        r = conn.execute("SELECT * FROM purchases WHERE kind='sheet' AND paper_id=? AND format=? AND state='open'"
                         " ORDER BY bought_on, id LIMIT 1", (b["paper_id"], fmt)).fetchone()
        paper = r["price_cents"] / r["amount"] if r else _unit(conn, "sheet", b["paper_id"], fmt)
    area = sum(max(i["width_mm"] - 2 * i["border_mm"], 0) * max(i["height_mm"] - 2 * i["border_mm"], 0) for i in
               conn.execute("SELECT width_mm, height_mm, border_mm FROM items WHERE batch_id=?", (batch_id,)))
    ink = ink_settings(cfg, conn)
    ml, unit = ink_ml(ink, b["paper_id"], area), ink_price(cfg, conn, ink)[0]
    conn.execute("UPDATE batches SET paper_cents=?, ink_ml=?, ink_cents=?, lot_id=? WHERE batch_id=?",
                 (paper, ml, None if ml is None or unit is None else ml * unit, r["id"] if r else None, batch_id))
    if ml:
        take(conn, "ink", "", "", ml)
