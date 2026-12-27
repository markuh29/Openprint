"""Cost control in the online admin («Kosten»): what a print costs in paper and ink, and what is left
of its price. The purchases and unit prices belong to the printer PC (autoprint/costs.py); they
come with the stock overview. All money in rappen; costs and margins without VAT."""
from __future__ import annotations

import csv
import io
import sqlite3
from collections import defaultdict

from flask import Blueprint, Response, current_app, jsonify, request

from autoprint import costs, db as print_db, limits, manual
from autoprint.config import Config, load

from . import store

bp = Blueprint("costs", __name__)


def _net(cents: float, vat: float) -> float:
    return cents * 100 / (100 + vat) if vat else cents


def calculation(cfg: Config, prices: dict, paper: str, w: float, h: float, border: float = 0.0, sale_prices: list | None = None) -> dict:
    """Cost, selling price and margin of one print. sale_prices: instead of the saved ones (preview)."""
    c = costs.print_cost(cfg, prices, paper, w, h, border)
    s = store.settings(cfg)
    if sale_prices is None:
        sale_prices = next(p["prices"] for p in store.shop_papers(cfg) if p["id"] == paper)
    entered = store.price_cents(sale_prices, w, h, s["round_to_chf"]) if sale_prices else None
    sale = None if entered is None else store.gross_cents(cfg, entered)
    net = None if sale is None else _net(sale, s["vat_percent"])
    margin = None if net is None or c["cents"] is None else net - c["cents"]
    return {"w": w, "h": h, **c, "list_cents": entered, "sale_cents": sale, "net_cents": net, "margin_cents": margin,
            "margin_percent": round(100 * margin / net, 1) if margin is not None and net else None}


def paper_table(cfg: Config, prices: dict, p: dict, sale_prices: list | None = None) -> dict:
    """The rows of a paper: the shop's sizes and every size with its own price."""
    own = {(a, b): chf for a, b, chf in (p["prices"] if sale_prices is None else sale_prices)}
    sizes = {tuple(x) for x in store.settings(cfg, with_prices=False)["sizes"] if not limits.problem(cfg, p["id"], *x)} | set(own)
    return {"id": p["id"], "name": p["name"], "roll": p["roll"], "largest": p["largest"], "in_shop": p["active"],
            "fill": prices["papers"].get(p["id"], {}).get("fill"),
            "rows": [{**calculation(cfg, prices, p["id"], *x, sale_prices=sale_prices), "own_chf": own.get(x),
                      "too_large": bool(limits.problem(cfg, p["id"], *x))} for x in sorted(sizes, key=lambda x: (x[0] * x[1], x))]}


@bp.post("/api/admin/prices")
def set_prices():
    """{paper, prices: [[w, h, CHF], …], preview}: the selling prices of a paper; preview only calculates."""
    c = load(current_app.config["AUTOPRINT_CONFIG"])
    body = request.get_json(silent=True) or {}
    pid, preview = str(body.get("paper") or ""), bool(body.get("preview"))
    paper = next((p for p in store.shop_papers(c) if p["id"] == pid), None)
    if paper is None:
        return jsonify({"error": "Unbekanntes Papier"}), 400
    rows = store.clean_prices(body.get("prices"), paper["name"])
    if not preview:
        store.set_prices(c, pid, rows)
        paper = next(p for p in store.shop_papers(c) if p["id"] == pid)
    unit = (store.stock_overview(c) or {}).get("costs") or costs.NO_PRICES
    return jsonify(paper_table(c, unit, paper, rows))


@bp.get("/api/admin/costs")
def overview():
    """The calculation for every paper and size. ?paper=&w=&h=&border= (mm): one print only."""
    c = load(current_app.config["AUTOPRINT_CONFIG"])
    st = store.stock_overview(c)
    prices = (st or {}).get("costs")
    if not prices:
        return jsonify({"error": "Noch keine Angaben vom Drucker-PC. Er schreibt sie bei jedem Lauf."}), 409
    if "w" in request.args:
        paper = request.args.get("paper", "")
        try:
            w, h, border = (float(request.args.get(k) or 0) for k in ("w", "h", "border"))
        except ValueError:
            return jsonify({"error": "Bitte Zahlen eingeben"}), 400
        if paper not in c.papers or not (20 <= min(w, h) and max(w, h) <= 20_000):
            return jsonify({"error": "Bitte Papier und Grösse angeben"}), 400
        if too_big := limits.problem(c, paper, w, h):
            return jsonify({"error": too_big}), 400
        return jsonify(calculation(c, prices, paper, w, h, max(border, 0)))
    s = store.settings(c)
    papers = [paper_table(c, prices, p) for p in store.shop_papers(c) if p["use"] != "off"]
    conn = store.connect(c)
    try:
        book = paper_book(c, conn, prices)
    finally:
        conn.close()
    st = {**st, "costs": {k: v for k, v in prices.items() if k not in ("book", "others")}}
    return jsonify({"papers": papers, "book": book, "vat_percent": s["vat_percent"], "borders_mm": s["borders_mm"], "stock": st})


# ---------------------------------------------------------------- what really came in

def _line_income(conn: sqlite3.Connection) -> dict[str, float]:
    """Per order line («<order>-<line>») what one of its prints brought in, without VAT, after discounts."""
    out = {}
    for r in conn.execute("SELECT l.order_no, l.line_no, l.unit_cents, o.subtotal_cents, o.discount_cents, o.total_cents, o.vat_cents FROM order_lines l"
                          " JOIN orders o ON o.order_no = l.order_no WHERE o.paid_at IS NOT NULL AND o.status <> 'cancelled'"):
        paid = r["unit_cents"] * (1 - r["discount_cents"] / r["subtotal_cents"]) if r["subtotal_cents"] else 0
        out[f"{r['order_no']}-{r['line_no']}"] = paid * (1 - r["vat_cents"] / r["total_cents"]) if r["total_cents"] else 0.0
    return out


def money_of(saved, vat: float) -> dict:
    """The stored money of an event or import. net_cents None: nobody said yet what came in."""
    hand, guest = (saved["hand_cents"], saved["guest_cents"]) if saved else (None, None)
    gross = None if hand is None and guest is None else (hand or 0) + (guest or 0)
    return {"hand_cents": hand, "guest_cents": guest, "gross_cents": gross, "net_cents": None if gross is None else _net(gross, vat),
            "expense_cents": saved["expense_cents"] if saved else 0}


def save_money(conn: sqlite3.Connection, order_id: str, name: str, **values) -> None:
    """Change hand_cents, guest_cents or expense_cents of an event or import."""
    conn.execute("INSERT INTO other_money(order_id, name, updated_at) VALUES(?,?,?) ON CONFLICT(order_id)"
                 " DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at", (order_id, name, print_db.now_iso()))
    for key, value in values.items():
        assert key in ("hand_cents", "guest_cents", "expense_cents")
        conn.execute(f"UPDATE other_money SET {key}=? WHERE order_id=?", (value, order_id))


def entered(body: dict) -> dict:
    """{chf, expense} from a page → values for save_money; only what is in it. Empty = not known / none."""
    def read(key, what, empty):
        return empty if body[key] in (None, "") else costs.cents(body[key], what)
    return {**({"hand_cents": read("chf", "Einnahmen", None)} if "chf" in body else {}),
            **({"expense_cents": read("expense", "Ausgaben", 0)} if "expense" in body else {})}


# ---------------------------------------------------------------- events: what guests pay, and the settlement

def event_price(cfg: Config, job: dict, unit: dict | None, paper: str, w: float, h: float, border: float = 0.0, member: bool = False) -> int | None:
    """What one print costs a guest, with VAT: nothing for community members or if the event is free,
    else between its cost (margin 0) and the normal price (margin 100), never below the cost.
    None: neither a purchase price nor a selling price is known."""
    s = job["submit"]
    if member or not s["pay"]:
        return 0
    cost = costs.print_cost(cfg, unit or costs.NO_PRICES, paper, w, h, border)["cents"]
    prices = next((p["prices"] for p in store.shop_papers(cfg) if p["id"] == paper), None)
    normal = store.price_cents(prices, w, h, store.settings(cfg)["round_to_chf"]) if prices else None
    if cost is None and normal is None:
        return None
    cost = normal if cost is None else cost
    normal = cost if normal is None else max(normal, cost)
    return store.gross_cents(cfg, cost + (normal - cost) * s["margin"] / 100)


def event_money(cfg: Config, conn: sqlite3.Connection, view: dict, st: dict | None) -> dict:
    """The settlement of an event: what every guest owes and has paid, income, expenses, result."""
    job, unit = view["job"], (st or {}).get("costs") or costs.NO_PRICES
    oid, vat = f"manuell-{job['id']}", store.settings(cfg)["vat_percent"]
    guests, missing = [], 0
    for sub in job["submissions"]:
        due = prints = 0
        for p in job["photos"]:
            r = p.get("request")
            if p.get("submission") != sub["id"] or not r or manual.ask_state(job, r) in ("open", "no"):
                continue
            # handed in before prices existed: free; no price known then: the one of today
            cents = r.get("price_cents", 0)
            if cents is None and r["paper"] in cfg.papers:
                cents = event_price(cfg, job, unit, r["paper"], r["w"], r["h"], r.get("border_mm") or 0, bool(sub.get("member")))
            missing += cents is None
            prints += r["copies"]
            due += (cents or 0) * r["copies"]
        paid = sub.get("paid_cents") or 0
        guests.append({"id": sub["id"], "name": sub["name"], "member": bool(sub.get("member")), "prints": prints, "due_cents": due,
                       "paid_cents": paid, "open_cents": due - paid})
    done = next((o for o in unit.get("others") or [] if o["order_id"] == oid), None)
    m = money_of(conn.execute("SELECT * FROM other_money WHERE order_id=?", (oid,)).fetchone(), vat)
    # what is laid out or waiting and not printed yet
    printed = {r.get("sheet_id") for r in view["releases"] if r["kind"] == "sheet" and r["status"] in ("gedruckt", "unklar")}
    todo = [(p["paper"], p, p["copies"]) for p in view["pool"] if p["state"] not in ("gedruckt", "unklar")]
    todo += [(s["medium"]["paper"], i, 1) for s in job["sheets"] if s["id"] not in printed for i in s["items"]]
    todo += [(x["request"]["paper"], x["request"], x["request"]["copies"]) for x in view["inbox"] if x["ask"] not in ("open", "no")]
    planned = 0.0
    for paper, i, n in todo:
        if paper in cfg.papers:
            planned += (costs.print_cost(cfg, unit, paper, i["w"], i["h"], i.get("border_mm") or 0)["cents"] or 0) * n
    cost = done["cost_cents"] if done else 0
    samples = []
    for p in store.shop_papers(cfg):
        if p["id"] in [x["id"] for x in view["papers"] if x["active"]]:
            rows = [{"w": w, "h": h, **{k: event_price(cfg, {"submit": {"pay": True, "margin": g}}, unit, p["id"], w, h)
                                       for k, g in (("cost_cents", 0), ("price_cents", job["submit"]["margin"]), ("normal_cents", 100))}}
                    for w, h in view["shop_sizes"] if not limits.problem(cfg, p["id"], w, h)]
            samples.append({"id": p["id"], "name": p["name"], "rows": rows})
    return {**m, "guests": guests, "due_cents": sum(g["due_cents"] for g in guests), "open_cents": sum(g["open_cents"] for g in guests),
            "without_price": missing, "prints": done["prints"] if done else 0, "unpriced": done["unpriced"] if done else 0,
            "paper_cents": done["paper_cents"] if done else 0, "ink_cents": done["ink_cents"] if done else 0,
            "planned_prints": sum(n for _, _, n in todo), "planned_cents": planned, "samples": samples,
            "result_cents": (m["net_cents"] or 0) - cost - m["expense_cents"], "vat_percent": vat}


def keep_guest_money(conn: sqlite3.Connection, job: dict) -> None:
    """Note in the shop database what the guests paid: the event itself is deleted some day."""
    if job["submit"]["pay"] is not None:
        save_money(conn, f"manuell-{job['id']}", job["name"], guest_cents=sum(s.get("paid_cents") or 0 for s in job["submissions"]))


def other_income(cfg: Config, conn: sqlite3.Connection, others: list[dict]) -> list[dict]:
    """Events and imports with their income (from guests and by hand), expenses and value by the price list."""
    entered = {r["order_id"]: r for r in conn.execute("SELECT * FROM other_money")}
    names = {f"manuell-{j['id']}": j["name"] for j in manual.list_jobs(cfg)}
    vat, out = store.settings(cfg)["vat_percent"], []
    for o in others:
        saved = entered.get(o["order_id"])
        name = names.get(o["order_id"]) or (saved["name"] if saved else "") or (
            "Gelöschter Anlass" if o["order_id"].startswith("manuell-") else "Am Druck-PC eingelesen")
        value = 0
        for paper, w, h, n in o["sizes"]:
            try:
                value += store.unit_cents(cfg, paper, w, h) * n
            except (store.ShopError, KeyError):      # no price for it: no value rather than a wrong one
                value = None
                break
        m = money_of(saved, vat)
        out.append({**{k: o[k] for k in ("order_id", "at", "prints", "area_mm2", "cost_cents", "unpriced")}, "name": name, "list_cents": value, **m,
                    "profit_cents": None if m["net_cents"] is None else m["net_cents"] - o["cost_cents"] - m["expense_cents"]})
    return out


def paper_book(cfg: Config, conn: sqlite3.Connection, unit: dict) -> dict:
    """The paper book of the printer PC with income and profit per roll and pack of sheets."""
    line = _line_income(conn)
    others = other_income(cfg, conn, unit.get("others") or [])
    per_mm2 = {o["order_id"]: o["net_cents"] / o["area_mm2"] for o in others if o["net_cents"] is not None and o["area_mm2"]}
    lots = []
    for r in unit.get("book") or []:
        batches, unknown = [], 0
        for b in r["batches"]:
            income = sum(line.get(k, 0) * n for k, n in b["sold"].items()) + sum(per_mm2.get(k, 0) * a for k, a in b["other"].items())
            open_ = any(k not in per_mm2 for k, a in b["other"].items() if a)
            unknown += open_
            batches.append({**{k: b[k] for k in ("batch", "at", "amount", "cents", "ink_cents", "prints")}, "income_cents": income, "income_open": open_})
        income = sum(b["income_cents"] for b in batches)
        lots.append({**r, "batches": batches, "income_cents": income, "income_open": unknown,
                     "profit_cents": income - r["used_cents"] - r["waste_cents"] - r["ink_cents"]})
    return {"lots": lots, "others": others}


@bp.post("/api/admin/income")
def set_income():
    """{order_id, chf}: what an event or an import brought in besides guest payments, with VAT. Empty: not known."""
    c = load(current_app.config["AUTOPRINT_CONFIG"])
    body = request.get_json(silent=True) or {}
    unit = (store.stock_overview(c) or {}).get("costs") or {}
    conn = store.connect(c)
    try:
        o = next((o for o in other_income(c, conn, unit.get("others") or []) if o["order_id"] == body.get("order_id")), None)
        if o is None:
            return jsonify({"error": "Diesen Anlass gibt es nicht im Druckbuch"}), 400
        try:
            values = entered(body)
        except costs.CostError as exc:
            return jsonify({"error": str(exc)}), 400
        save_money(conn, o["order_id"], o["name"], **values)
    finally:
        conn.close()
    return jsonify({"message": "Einnahmen gespeichert"})


BOOK_HEAD = ["Nr.", "Art", "Gekauft", "Papier", "Format", "Lieferant", "Notiz", "Stand", "Menge", "Einheit", "EKP CHF ohne MWST", "CHF pro Einheit",
             "Verbraucht", "Verbraucht CHF", "Abfall", "Abfall CHF", "Rest", "Rest CHF", "Drucke", "Druckfläche m²", "Tinte CHF",
             "Einnahmen CHF ohne MWST", "Gewinn CHF", "Bogen ohne Einnahmen"]
STATE = {"active": "im Drucker", "spare": "im Regal", "open": "an Lager", "used": "fertig"}


def book_rows(lots: list[dict]) -> list[list]:
    def chf(cents):
        return f"{cents / 100:.2f}"

    def text(t):                                     # a spreadsheet would run it as a formula
        return "'" + t if t[:1] in ("=", "+", "-", "@") else t
    out = [BOOK_HEAD]
    for r in lots:
        roll = r["kind"] == "roll"
        n = (lambda x: f"{x / 1000:.2f}") if roll else (lambda x: f"{x:g}")      # noqa: E731
        out.append([r["id"], "Rolle" if roll else "Blattware", r["bought_on"], text(r["name"]), r["format"], text(r["supplier"]), text(r["note"]),
                    STATE[r["state"]], n(r["amount"]), "m" if roll else "Blatt", chf(r["price_cents"]), f"{r['price_cents'] / r['amount'] * (1000 if roll else 1) / 100:.4f}",
                    n(r["used"]), chf(r["used_cents"]), n(r["waste"]), chf(r["waste_cents"]), n(r["remaining"]), chf(r["left_cents"]),
                    r["prints"], f"{r['area_mm2'] / 1e6:.2f}", chf(r["ink_cents"]), chf(r["income_cents"]), chf(r["profit_cents"]), r["income_open"]])
    return out


@bp.get("/api/admin/paper-book.csv")
def paper_book_csv():
    c = load(current_app.config["AUTOPRINT_CONFIG"])
    conn = store.connect(c)
    try:
        lots = paper_book(c, conn, (store.stock_overview(c) or {}).get("costs") or {})["lots"]
    finally:
        conn.close()
    buf = io.StringIO()
    csv.writer(buf, delimiter=";").writerows(book_rows(lots))
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": 'attachment; filename="papierbuch.csv"'})


def revenue(conn: sqlite3.Connection) -> dict[str, dict]:
    """Per month what customers paid for prints (without VAT and postage), by day of payment."""
    out: dict[str, dict] = defaultdict(lambda: {"orders": 0, "gross_cents": 0, "net_cents": 0.0})
    for o in conn.execute("SELECT paid_at, total_cents, shipping_cents, vat_cents FROM orders"
                          " WHERE paid_at IS NOT NULL AND status <> 'cancelled'"):
        m = out[print_db.parse_iso(o["paid_at"]).astimezone().strftime("%Y-%m")]
        prints = o["total_cents"] - o["shipping_cents"]
        m["orders"] += 1
        m["gross_cents"] += prints
        m["net_cents"] += prints * (1 - o["vat_cents"] / o["total_cents"]) if o["total_cents"] else 0
    return dict(out)
