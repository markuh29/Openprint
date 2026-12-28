"""Paper stock («Lager»): how much is left on each roll, how many single sheets are there.

- Roll: the remaining length of the roll of that paper. Every printed sheet takes its length off.
  A print run that would cut into the last metre (config [stock] reserve_mm) is not printed: it
  waits until a new roll is entered, or until someone measures the rest and confirms it
  («geprüft»). A confirmed rest allows exactly one print run into the reserve, keeping end_mm
  free (the end glued to the core). So at most the last few centimetres are thrown away.
- Single sheets: a count per paper and format; every printed sheet takes one off.
- Unknown stock (never entered) blocks printing on that paper: someone has to enter it once.

The printer itself also counts the rest of a roll (Canon: «Restmenge verwalten», barcode on the
roll end); that value is on the printer's display and can be entered here.

The printer PC owns the numbers (local database). The online admin sends changes as request files
(steuerung/lager_<time>.json) and reads them back from status/lager.json.
"""
from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path

from . import catalog, costs, db
from .config import Config

log = logging.getLogger("autoprint")

ROLL = ""                    # format of a roll in the stock table
REQUEST_PREFIX = "lager_"
STATUS_FILE = "lager.json"
MAX_ROLL_MM = 200_000        # 200 m
MAX_SHEETS = 100_000


StockError = costs.CostError


def _row(conn: sqlite3.Connection, paper: str, fmt: str):
    return conn.execute("SELECT * FROM stock WHERE paper_id=? AND format=?", (paper, fmt)).fetchone()


def _log(conn, paper: str, fmt: str, change: float, amount: float, reason: str, by: str) -> None:
    conn.execute("INSERT INTO stock_log(at, paper_id, format, change, amount, reason, by) VALUES(?,?,?,?,?,?,?)",
                 (db.now_iso(), paper, fmt, change, amount, reason[:200], by[:80]))


def _set(conn, paper: str, fmt: str, amount: float, reason: str, by: str, checked_mm: float | None = None) -> None:
    old = _row(conn, paper, fmt)
    conn.execute("BEGIN")
    conn.execute("INSERT INTO stock(paper_id, format, amount, checked_mm, updated_at) VALUES(?,?,?,?,?)"
                 " ON CONFLICT(paper_id, format) DO UPDATE SET amount=excluded.amount,"
                 " checked_mm=excluded.checked_mm, updated_at=excluded.updated_at",
                 (paper, fmt, amount, checked_mm, db.now_iso()))
    _log(conn, paper, fmt, amount - (old["amount"] if old else 0), amount, reason, by)
    conn.execute("DELETE FROM meta WHERE key='stock_blocked'")
    conn.execute("COMMIT")


def sheet_key(fmt: str | None, w: float | None = None, h: float | None = None) -> str:
    """Stock key of a single-sheet format: its id, or «WxH» for an own size."""
    if fmt and fmt != "custom":
        return fmt
    a, b = sorted([float(w or 0), float(h or 0)])
    return f"{a:g}x{b:g}"


# ---------------------------------------------------------------- changes

def set_roll(cfg: Config, conn: sqlite3.Connection, paper: str, mm, by: str = "", checked: bool = False,
             new_roll: bool = False, chf=None, keep_old: bool = False, purchase: dict | None = None) -> str:
    """Enter the remaining length of a roll. checked: someone measured it (allows the reserve once).
    new_roll: another roll was put in, chf is what it cost; keep_old: the old one goes back on the shelf."""
    p = cfg.paper(paper)
    if not p.roll:
        raise StockError(f"{p.name} gibt es nur als Einzelblatt")
    mm = _amount(mm, MAX_ROLL_MM, "Restlänge")
    reason = "neue Rolle" if new_roll else ("Rest geprüft" if checked else "Restlänge eingetragen")
    if new_roll:
        price = None if chf is None else costs.cents(chf)
        if price is not None and mm <= 0:
            raise StockError("Länge der neuen Rolle fehlt")
        _put_away(conn, paper, keep_old)
        if price is not None:
            costs.add(conn, "roll", paper, "", mm, price, "active", {**(purchase or {}), "by": by})
    else:
        costs.set_rest(conn, paper, mm)
    _set(conn, paper, ROLL, mm, reason, by, checked_mm=mm if checked else None)
    log.info("Lager: Rolle %s %s, %.2f m%s", p.name, reason, mm / 1000, f" ({by})" if by else "")
    return f"Rolle {p.name}: {mm / 1000:.2f} m ({reason})"


def _put_away(conn: sqlite3.Connection, paper: str, keep: bool) -> None:
    row = _row(conn, paper, ROLL)
    costs.put_away(conn, paper, row["amount"] if row else 0.0, keep)


def buy(cfg: Config, conn: sqlite3.Connection, data: dict) -> str:
    """Purchases and prices (costs.KINDS), already checked by costs.check."""
    kind, by, paper = data["kind"], data["by"], data.get("paper")
    if kind == "fill_start":
        db.set_meta(conn, "fill_start", str(data["percent"] / 100))
        return f"Startwert der Platzausnutzung: {data['percent']:g} %"
    if kind == "ink_use":
        db.set_meta(conn, costs.ink_key(cfg), json.dumps({k: data[k] for k in ("ml_a4", "ml_papers", "tank_ml", "tank_chf")}))
        return "Tinte gespeichert"
    price = costs.cents(data["chf"]) if "chf" in data else None
    if kind == "buy_ink":
        for _ in range(data["count"]):
            costs.add(conn, "ink", "", "", data["ml"], price, "open", data)
        return f"Tinte: {data['count']} × {data['ml']:g} ml eingetragen"
    if kind == "buy_sheets":
        costs.add(conn, "sheet", paper, data["format"], data["count"], price, "open", data)
        return set_sheets(cfg, conn, paper, data["format"], data["count"], by, add=True)
    if kind == "roll_price":                       # the roll in use, entered before prices existed
        rest = _row(conn, paper, ROLL)
        old = costs.active_roll(conn, paper)
        if old:
            raise StockError("Diese Rolle hat schon einen Einkaufspreis")
        if rest is None or rest["amount"] > data["mm"]:
            raise StockError("Die Rolle war neu mindestens so lang wie ihr Rest")
        lot_id = costs.add(conn, "roll", paper, "", data["mm"], price, "active", data, remaining=rest["amount"])
        return f"Einkaufspreis der Rolle {cfg.papers[paper].name} eingetragen" + _adopted(costs.adopt(conn, lot_id))
    if kind == "sheet_price":                      # sheets that were only counted so far
        have = _row(conn, paper, data["format"])
        open_ = costs.without_price(conn, paper, data["format"], have["amount"] if have else 0)
        if not open_:
            raise StockError("Diese Blätter haben alle schon einen Einkaufspreis")
        lot_id = costs.add(conn, "sheet", paper, data["format"], data["count"], price, "open", data, remaining=min(open_, data["count"]))
        return f"Einkaufspreis für {data['count']} Blatt {_format_name(cfg, data['format'])} eingetragen" + _adopted(costs.adopt(conn, lot_id))
    if kind == "buy_roll":
        ids = [costs.add(conn, "roll", paper, "", data["mm"], price, "spare", data) for _ in range(data["count"])]
        text = f"{data['count']} Rolle(n) {cfg.papers[paper].name} zu {data['chf']:.2f} CHF eingetragen"
        return text + " · " + _start(cfg, conn, ids[0], data["keep_old"], by) if data["start"] else text
    row = costs.lot(conn, data["lot"])
    if kind == "start_roll":
        return _start(cfg, conn, row["id"], data["keep_old"], by)
    if kind == "lot_price":
        keep = {k: data.get(k, row[k]) for k in ("supplier", "note", "bought_on")}
        mm = data.get("mm", row["amount"]) if row["kind"] == "roll" else row["amount"]
        if row["kind"] != "ink":
            costs.correct(conn, row, price, mm)
        conn.execute("UPDATE purchases SET price_cents=?, supplier=?, note=?, bought_on=? WHERE id=?", (price, *keep.values(), row["id"]))
        if (price, mm) == (row["price_cents"], row["amount"]):
            return "Einkauf geändert"
        have = _row(conn, row["paper_id"], row["format"])
        was = lambda c, n: f"{c / 100:.2f} CHF" + (f" für {n / 1000:.2f} m" if row["kind"] == "roll" else "")  # noqa: E731
        _log(conn, row["paper_id"], row["format"], 0, have["amount"] if have else 0,
             f"Einkauf Nr. {row['id']} korrigiert: {was(row['price_cents'], row['amount'])} → {was(price, mm)}", by)
        if row["kind"] != "ink":
            return ("Einkauf geändert, auch für alles, was schon darauf gedruckt ist"
                    + (". Bitte auch die Restlänge prüfen" if mm != row["amount"] and row["state"] == "active" else ""))
        return "Einkauf geändert (schon Gedrucktes behält seine Kosten)"
    if row["state"] in ("active", "used") or row["remaining"] < row["amount"]:     # lot_remove
        raise StockError("Schon angebraucht: nur der Preis lässt sich noch ändern")
    conn.execute("DELETE FROM purchases WHERE id=?", (row["id"],))
    if row["kind"] == "sheet":
        have = _row(conn, row["paper_id"], row["format"])
        _set(conn, row["paper_id"], row["format"], max(0.0, (have["amount"] if have else 0) - row["amount"]), "Einkauf gelöscht", by)
    return "Einkauf gelöscht"


def _adopted(n: int) -> str:
    return f", gilt auch für {n} schon gedruckte Bogen" if n else ""


def _start(cfg: Config, conn: sqlite3.Connection, lot_id: int, keep_old: bool, by: str) -> str:
    """Put a roll from the shelf into use."""
    row = costs.lot(conn, lot_id)
    if row["kind"] != "roll" or row["state"] != "spare":
        raise StockError("Diese Rolle ist nicht im Vorrat")
    _put_away(conn, row["paper_id"], keep_old)
    conn.execute("UPDATE purchases SET state='active', opened_at=COALESCE(opened_at, ?) WHERE id=?", (db.now_iso(), lot_id))
    _set(conn, row["paper_id"], ROLL, row["remaining"], "neue Rolle", by)
    return f"Rolle {cfg.papers[row['paper_id']].name}: {row['remaining'] / 1000:.2f} m in Gebrauch"


def set_sheets(cfg: Config, conn: sqlite3.Connection, paper: str, fmt: str, count, by: str = "",
               add: bool = False) -> str:
    p = cfg.paper(paper)
    if not fmt or len(fmt) > 30:
        raise StockError("Unbekanntes Blattformat")
    n = _amount(count, MAX_SHEETS, "Anzahl Blätter", whole=True, negative=add)
    old = _row(conn, paper, fmt)
    total = (old["amount"] if old else 0) + n if add else n
    if not 0 <= total <= MAX_SHEETS:
        raise StockError("So viele Blätter gibt es nicht")
    _set(conn, paper, fmt, total, "Blätter dazu" if add else "Blätter gezählt", by)
    costs.sheets_left(conn, paper, fmt, total)
    log.info("Lager: %s %s jetzt %d Blätter", p.name, fmt, total)
    return f"{p.name} {_format_name(cfg, fmt)}: {total:g} Blätter"


def _counts(data: dict) -> list[tuple[str, float, bool]]:
    """The sheet counts of a list change: {counts: {format: {count, add}}} → [(format, count, add)]."""
    counts = data.get("counts")
    if not isinstance(counts, dict) or not counts or len(counts) > 60:
        raise StockError("Keine Anzahl angegeben")
    out = []
    for fmt, v in counts.items():
        v = v if isinstance(v, dict) else {"count": v}
        add = bool(v.get("add"))
        if not fmt or len(str(fmt)) > 30:
            raise StockError("Unbekanntes Blattformat")
        out.append((str(fmt), _amount(v.get("count"), MAX_SHEETS, "Anzahl Blätter", whole=True, negative=add), add))
    return out


def set_sheet_counts(cfg: Config, conn: sqlite3.Connection, paper: str, data: dict, by: str = "") -> str:
    """Several formats of one paper at once (the list in «Lager»): each counted or added."""
    changes = _counts(data)
    cfg.paper(paper)
    for fmt, n, add in changes:                     # check all first: nothing half done
        old = _row(conn, paper, fmt)
        if not 0 <= ((old["amount"] if old else 0) + n if add else n) <= MAX_SHEETS:
            raise StockError(f"{_format_name(cfg, fmt)}: so viele Blätter gibt es nicht")
    done = [set_sheets(cfg, conn, paper, fmt, n, by, add) for fmt, n, add in changes]
    name = cfg.paper(paper).name
    return f"{name}: " + ", ".join(d.removeprefix(name + " ") for d in done)


def remove(cfg: Config, conn: sqlite3.Connection, paper: str, fmt: str) -> None:
    """Stop tracking a sheet format (e.g. an own size used once)."""
    conn.execute("DELETE FROM stock WHERE paper_id=? AND format=?", (paper, fmt))


def _amount(value, high: float, what: str, whole: bool = False, negative: bool = False) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise StockError(f"{what}: bitte eine Zahl") from None
    if not math.isfinite(v) or abs(v) > high or (v < 0 and not negative):
        raise StockError(f"{what}: 0 bis {high:g}")
    return float(round(v)) if whole else round(v, 1)


def use_roll(conn: sqlite3.Connection, paper: str, mm: float, reason: str) -> None:
    """Take a printed sheet off the roll. A confirmed rest is used up by it."""
    row = _row(conn, paper, ROLL)
    if row is None:
        return
    left = max(0.0, row["amount"] - mm)
    conn.execute("UPDATE stock SET amount=?, checked_mm=NULL, updated_at=? WHERE paper_id=? AND format=?",
                 (left, db.now_iso(), paper, ROLL))
    costs.set_rest(conn, paper, left)
    _log(conn, paper, ROLL, -mm, left, reason, "")


def use_sheets(conn: sqlite3.Connection, paper: str, fmt: str, n: int, reason: str) -> None:
    row = _row(conn, paper, fmt)
    if row is None:
        return
    left = max(0.0, row["amount"] - n)
    costs.take(conn, "sheet", paper, fmt, n)
    conn.execute("UPDATE stock SET amount=?, updated_at=? WHERE paper_id=? AND format=?",
                 (left, db.now_iso(), paper, fmt))
    _log(conn, paper, fmt, -n, left, reason, "")


# ---------------------------------------------------------------- checks before printing

def roll_check(cfg: Config, conn: sqlite3.Connection, paper: str, need_mm: float) -> str | None:
    """None if `need_mm` may be printed on the roll now, else why not (for the log and the pages)."""
    p = cfg.paper(paper)
    s = cfg.stock
    if not p.roll:
        return f"{p.name} gibt es nur als Einzelblatt, nicht auf der Rolle."
    row = _row(conn, paper, ROLL)
    if row is None:
        if not s.required:
            return None
        return (f"Restlänge der Rolle {p.name} ist nicht eingetragen: am Druck-PC oder im Admin unter «Lager» "
                "eintragen.")
    left, need = row["amount"], need_mm
    if left - need >= s.reserve_mm:
        return None
    if row["checked_mm"] is not None and need <= row["checked_mm"] - s.end_mm:
        return None                                  # someone measured the rest: it fits
    if row["checked_mm"] is not None:
        return (f"Rolle {p.name}: geprüfter Rest {row['checked_mm'] / 1000:.2f} m reicht nicht für "
                f"{need / 1000:.2f} m (am Ende bleiben {s.end_mm / 10:g} cm). Neue Rolle einlegen.")
    return (f"Rolle {p.name}: noch {left / 1000:.2f} m, der Druck braucht {need / 1000:.2f} m, "
            f"und {s.reserve_mm / 1000:g} m Reserve bleiben stehen. Neue Rolle einlegen oder den Rest messen "
            "und als «geprüft» eintragen.")


def sheet_check(cfg: Config, conn: sqlite3.Connection, paper: str, fmt: str, n: int = 1) -> str | None:
    p = cfg.paper(paper)
    row = _row(conn, paper, fmt)
    name = _format_name(cfg, fmt)
    if row is None:
        if not cfg.stock.required:
            return None
        return f"Bestand {p.name} {name} ist nicht eingetragen: am Druck-PC oder im Admin unter «Lager» eintragen."
    if row["amount"] < n:
        return f"Nur noch {row['amount']:g} Blatt {p.name} {name} an Lager, gebraucht {n}."
    return None


def block(conn: sqlite3.Connection, paper: str, message: str) -> None:
    """Remember why printing waits (shown on the pages until the stock changes)."""
    old = db.get_meta(conn, "stock_blocked")
    if not old or json.loads(old).get("message") != message:
        log.warning("Wartet auf Papier: %s", message)
    db.set_meta(conn, "stock_blocked", json.dumps({"paper": paper, "message": message, "at": db.now_iso()}))


def blocked(conn: sqlite3.Connection) -> dict | None:
    raw = db.get_meta(conn, "stock_blocked")
    return json.loads(raw) if raw else None


# ---------------------------------------------------------------- overview

def _format_name(cfg: Config, fmt: str) -> str:
    spec = cfg.model.sheets if cfg.model else None
    f = spec.format(fmt) if spec else None
    return f.name if f else f"{fmt.replace('x', '×')} mm"


def overview(cfg: Config, conn: sqlite3.Connection) -> dict:
    rows = {(r["paper_id"], r["format"]): r for r in conn.execute("SELECT * FROM stock")}
    s = cfg.stock
    papers, own_packs = [], costs.packs(conn)
    for p in cfg.papers.values():
        r = rows.get((p.id, ROLL))
        if not p.roll:
            state = "blatt"                          # single sheets only: no roll to count
        elif r is None:
            state = "unbekannt"
        elif r["amount"] - s.end_mm <= 0:
            state = "leer"
        elif r["amount"] < s.reserve_mm:
            state = "reserve"
        elif r["amount"] < s.reserve_mm + s.warn_mm:
            state = "knapp"
        else:
            state = "ok"
        sheets = [{"format": fmt, "name": _format_name(cfg, fmt), "count": row["amount"],
                   "without_price": costs.without_price(conn, p.id, fmt, row["amount"]), "updated_at": row["updated_at"]}
                  for (pid, fmt), row in sorted(rows.items()) if pid == p.id and fmt != ROLL]
        papers.append({"paper": p.id, "name": p.name, "roll_width_mm": p.roll_width_mm, "has_roll": p.roll,
                       "roll": None if r is None else {"remaining_mm": r["amount"], "checked_mm": r["checked_mm"],
                                                       "usable_mm": max(0.0, r["amount"] - s.reserve_mm),
                                                       "updated_at": r["updated_at"]},
                       "state": state, "sheets": sheets, "packs": {"maker": catalog.packs(p.id), "own": own_packs.get(p.id, {})}})
    spec = cfg.model.sheets if cfg.model else None
    history = [dict(r) for r in conn.execute("SELECT * FROM stock_log ORDER BY rowid DESC LIMIT 30")]
    return {"papers": papers, "reserve_mm": s.reserve_mm, "end_mm": s.end_mm, "required": s.required,
            "formats": [{"id": f.id, "name": f.name} for f in spec.formats] if spec else [],
            "costs": costs.overview(cfg, conn), "blocked": blocked(conn), "history": history, "at": db.now_iso()}


def publish(cfg: Config, conn: sqlite3.Connection) -> None:
    """status/lager.json for the online admin."""
    cfg.paths.status.mkdir(parents=True, exist_ok=True)
    data = overview(cfg, conn)
    tmp = cfg.paths.status / (STATUS_FILE + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cfg.paths.status / STATUS_FILE)


def published(cfg: Config) -> dict | None:
    try:
        return json.loads((cfg.paths.status / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- requests from the online admin

def apply(cfg: Config, conn: sqlite3.Connection, data: dict) -> str:
    """One change: {kind: roll|sheets|remove, paper, mm, checked, new_roll, format, count, add, by}."""
    kind, paper, by = data.get("kind"), data.get("paper"), str(data.get("by") or "")
    if kind in costs.KINDS:
        return buy(cfg, conn, costs.check(cfg, data))
    if paper not in cfg.papers:
        raise StockError("Unbekanntes Papier")
    if kind == "roll":
        _need_price(data)
        return set_roll(cfg, conn, paper, data.get("mm"), by, bool(data.get("checked")), bool(data.get("new_roll")),
                        data.get("chf"), bool(data.get("keep_old")))
    if kind == "sheets":
        return set_sheets(cfg, conn, paper, str(data.get("format") or ""), data.get("count"), by, bool(data.get("add")))
    if kind == "sheet_counts":
        return set_sheet_counts(cfg, conn, paper, data, by)
    if kind == "remove":
        remove(cfg, conn, paper, str(data.get("format") or ""))
        return "entfernt"
    raise StockError("Unbekannte Änderung")


def _need_price(data: dict) -> None:
    if data.get("new_roll") and data.get("chf") in (None, ""):
        raise StockError("Neue Rolle: bitte den Einkaufspreis angeben (CHF ohne MWST)")


def request(cfg: Config, data: dict) -> dict:
    """The online admin asks the printer PC to change the stock (checked here, applied there)."""
    kind, paper = data.get("kind"), data.get("paper")
    if kind in costs.KINDS:
        data = costs.check(cfg, data)
    elif paper not in cfg.papers:
        raise StockError("Unbekanntes Papier")
    elif kind == "roll":
        _need_price(data)
        if data.get("new_roll"):
            costs.cents(data["chf"])
        _amount(data.get("mm"), MAX_ROLL_MM, "Restlänge")
    elif kind == "sheets":
        _amount(data.get("count"), MAX_SHEETS, "Anzahl Blätter", whole=True, negative=bool(data.get("add")))
    elif kind == "sheet_counts":
        data = {**data, "counts": {fmt: {"count": n, "add": add} for fmt, n, add in _counts(data)}}
    elif kind != "remove":
        raise StockError("Unbekannte Änderung")
    clean = {k: data.get(k) for k in ("kind", "paper", "mm", "checked", "new_roll", "format", "count", "add", "counts", "by", *costs.FIELDS) if k in data}
    clean["requested_at"] = db.now_iso()
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    name = f"{REQUEST_PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}{secrets.token_hex(2)}.json"
    tmp = cfg.paths.control / (name + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cfg.paths.control / name)
    return clean


def pending(cfg: Config) -> list[dict]:
    out = []
    for f in sorted(cfg.paths.control.glob(f"{REQUEST_PREFIX}*.json")) if cfg.paths.control.is_dir() else []:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def take_requests(cfg: Config, conn: sqlite3.Connection) -> list[str]:
    """Apply the admin's stock changes (oldest first) and publish the result."""
    done = []
    files = sorted(cfg.paths.control.glob(f"{REQUEST_PREFIX}*.json")) if cfg.paths.control.is_dir() else []
    for f in files:
        try:
            done.append(apply(cfg, conn, json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError, KeyError) as exc:
            log.warning("Lager-Änderung %s verworfen: %s", f.name, exc)
        Path(f).unlink(missing_ok=True)
    if files:
        publish(cfg, conn)
    return done
