"""Shop prototype: storefront (/), admin (/admin, /admin/anlaesse) and their JSON API.

Local development (binds to 127.0.0.1). The admin has no login unless the environment variable
OPENPRINT_ADMIN_PASSWORD is set: then everything but the storefront and the guest page (/e/<code>)
needs it. The print side cannot tell these orders from any other source: paid orders arrive in
the inbox as image + JSON.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import os
import secrets
import shutil
import sys
import time
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory, session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from autoprint import backends, colorpipe, db, intake, planner, render, runner, stats  # noqa: E402
from autoprint.config import Layout, Paper, Triggers, load, write_trigger_overrides  # noqa: E402

from . import events, payments, store  # noqa: E402

CONFIG_PATH = os.environ.get("AUTOPRINT_CONFIG", str(ROOT / "config.toml"))
ALLOWED = {".jpg", ".jpeg", ".tif", ".tiff", ".png"}
PREVIEW_PX = 1600

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
app.config["AUTOPRINT_CONFIG"] = CONFIG_PATH
app.config["SECRET_KEY"] = os.environ.get("OPENPRINT_SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.register_blueprint(events.bp)

# ---------------------------------------------------------------- admin login (optional)
# Without OPENPRINT_ADMIN_PASSWORD the admin is open (local prototype). With it, only these are public:
PUBLIC_PREFIXES = ("/static/", "/api/config", "/api/upload", "/uploads/", "/api/quote", "/api/checkout",
                   "/api/orders/", "/shop-thumbs/", "/api/pickup/", "/e/", "/api/einreichen/", "/admin/login",
                   "/api/admin/login")
_failures: dict[str, tuple[int, float]] = {}


def _admin_password() -> str:
    return os.environ.get("OPENPRINT_ADMIN_PASSWORD", "")


@app.before_request
def admin_gate():
    if not _admin_password() or request.path == "/" or request.path.startswith(PUBLIC_PREFIXES):
        return None
    if session.get("admin"):
        return None
    if request.path.startswith("/api/") or request.method != "GET":
        return jsonify({"error": "Bitte anmelden", "login": True}), 401
    return redirect("/admin/login?next=" + request.path)


@app.get("/admin/login")
def admin_login_page():
    return send_from_directory(app.static_folder, "login.html")


@app.post("/api/admin/login")
def admin_login():
    ip = request.remote_addr or "?"
    n, until = _failures.get(ip, (0, 0.0))
    if n >= 5 and until > time.time():
        return error(f"Zu viele Versuche. Bitte {until - time.time():.0f} Sekunden warten.", 429)
    password = str((request.get_json(silent=True) or {}).get("password", ""))
    if not _admin_password() or not hmac.compare_digest(password.encode(), _admin_password().encode()):
        _failures[ip] = (n + 1, time.time() + 60)
        time.sleep(1)
        return error("Falsches Passwort", 401)
    _failures.pop(ip, None)
    session.clear()
    session["admin"] = True
    return jsonify({"ok": True})


@app.post("/api/admin/logout")
def admin_logout():
    session.clear()
    return jsonify({"ok": True})


def cfg():
    return load(CONFIG_PATH)  # re-read on every request: edit config.toml without restarting


def error(message: str, status: int = 400):
    return jsonify({"error": message}), status


@app.errorhandler(store.ShopError)
def shop_error(exc):
    return error(str(exc))


# ---------------------------------------------------------------- pages

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/admin")
def admin():
    return send_from_directory(app.static_folder, "admin.html")


# ---------------------------------------------------------------- storefront API

@app.get("/api/config")
def api_config():
    c = cfg()
    s = store.settings(c)
    papers, overview = [], None
    for p in store.shop_papers(c):
        if not p["active"]:
            continue
        entry = {"id": p["id"], "name": p["name"], "description": p["description"],
                 "usable_width_mm": p["roll_width_mm"] - 2 * c.layout.side_margin_mm,
                 "prices": [store.unit_cents(c, p["id"], *size) for size in s["sizes"]]}
        if not p["roll"]:                           # single sheets: only sizes with a sheet in stock
            overview = overview if overview is not None else store.stock_overview(c)
            sizes = store.sheet_sizes(c, p["id"], s["sizes"], overview)
            if not sizes:
                continue
            entry.update(sizes=sizes, sheet=True, usable_width_mm=max(s["sizes"][n][0] for n in sizes))
        entry["from_cents"] = min(entry["prices"][n] for n in entry.get("sizes", range(len(s["sizes"]))))
        papers.append(entry)
    return jsonify({
        "name": s["name"], "papers": papers, "sizes": s["sizes"],
        "borders_mm": s["borders_mm"],
        "warn_dpi": s["warn_dpi"], "min_dpi": c.layout.min_effective_dpi, "countries": s["countries"],
        "max_length_mm": c.layout.max_length_mm - c.layout.lead_margin_mm - c.layout.trail_margin_mm,
        "currency": s["currency"], "vat_percent": s["vat_percent"], "shipping": store.shipping_options(c, 0),
        "pickup_info": s["pickup_info"],
        "print_interval_days": c.triggers.print_interval_days, "backend": c.printer.backend,
    })


@app.post("/api/upload")
def api_upload():
    c = cfg()
    f = request.files.get("file")
    if not f or not f.filename:
        return error("Keine Datei")
    ext = Path(f.filename).suffix.lower()
    if ext not in ALLOWED:
        return error("Nur JPEG, TIFF oder PNG")
    upload_id = secrets.token_hex(8)
    folder = c.paths.uploads / upload_id
    folder.mkdir(parents=True)
    original = folder / f"original{ext}"
    f.save(original)
    try:
        img, icc = colorpipe.load(original)
        width, height = img.size
        img.thumbnail((PREVIEW_PX, PREVIEW_PX))
        img = colorpipe.to_paper(img, icc, Paper(id="srgb", name="sRGB", roll_width_mm=0))  # for the screen
        img.save(folder / "preview.jpg", "JPEG", quality=85)
    except Exception as exc:  # broken file, CMYK without profile, ...
        shutil.rmtree(folder, ignore_errors=True)
        return error(f"Bild nicht lesbar: {exc}")
    meta = {"filename": Path(f.filename).name, "ext": ext, "width_px": width, "height_px": height,
            "has_profile": bool(icc)}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return jsonify({"upload_id": upload_id, "preview_url": f"/uploads/{upload_id}/preview.jpg", **meta})


@app.get("/uploads/<upload_id>/preview.jpg")
def upload_preview(upload_id):
    if not store.UPLOAD_ID.match(upload_id):
        abort(404)
    return send_from_directory(cfg().paths.uploads / upload_id, "preview.jpg")


@app.post("/api/quote")
def api_quote():
    body = request.get_json(silent=True) or {}
    return jsonify(store.quote(cfg(), body.get("lines", []), body.get("shipping_id")))


@app.post("/api/checkout")
def api_checkout():
    c = cfg()
    body = request.get_json(silent=True) or {}
    if not body.get("terms"):
        return error("Bitte die AGB akzeptieren")
    conn = store.connect(c)
    try:
        order = store.create_order(c, conn, body.get("lines"), body.get("customer"), body.get("shipping_id"),
                                   payment=payments.provider(c), pickup=body.get("pickup"))
    finally:
        conn.close()
    return jsonify({**order, "pay_url": payments.start(c, order)})


@app.post("/api/orders/<order_no>/pay")
def api_pay(order_no):
    """Test payment only. A real provider confirms payments through a webhook instead."""
    c = cfg()
    body = request.get_json(silent=True) or {}
    conn = store.connect(c)
    try:
        order = store.find_order(conn, order_no, token=str(body.get("token", "")))
        if order["payment"] != "test":
            return error("Nur für Testzahlungen", 403)
        store.pay(c, conn, order_no, bool(body.get("success")))
        return jsonify(store.order_view(c, conn, store.find_order(conn, order_no, token=body.get("token"))))
    finally:
        conn.close()


@app.get("/api/orders/<order_no>")
def api_order(order_no):
    c = cfg()
    conn = store.connect(c)
    try:
        order = store.find_order(conn, order_no, email=request.args.get("email"), token=request.args.get("token"))
        return jsonify(store.order_view(c, conn, order))
    finally:
        conn.close()


@app.get("/shop-thumbs/<order_no>/<token>/<int:line_no>.jpg")
def order_thumb(order_no, token, line_no):
    c = cfg()
    conn = store.connect(c)
    try:
        path = store.thumb_path(c, conn, order_no, token, line_no)
    except store.ShopError:
        abort(404)
    finally:
        conn.close()
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="image/jpeg")


@app.get("/api/pickup/dates")
def api_pickup_dates():
    c = cfg()
    conn = store.connect(c)
    try:
        return jsonify({"dates": store.pickup_dates(conn), "info": store.settings(c)["pickup_info"]})
    finally:
        conn.close()


# ---------------------------------------------------------------- admin API (no login: local only!)

@app.get("/api/admin/papers")
def api_admin_papers_get():
    c = cfg()
    return jsonify({"papers": store.shop_papers(c), "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.post("/api/admin/papers")
def api_admin_papers_set():
    c = cfg()
    papers = store.set_shop_papers(c, (request.get_json(silent=True) or {}).get("papers"))
    return jsonify({"papers": papers, "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.post("/api/admin/papers/new")
def admin_paper_new():
    """Add a paper (it starts as «nur intern»; ICC profile and prices afterwards)."""
    pid = store.save_online_paper(cfg(), request.get_json(silent=True) or {})
    c = cfg()                                       # re-read: the new paper is in it now
    return jsonify({"id": pid, "papers": store.shop_papers(c), "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.put("/api/admin/papers/<paper_id>/details")
def admin_paper_details(paper_id):
    """Change roll width, printer queues etc. of a paper added in the admin."""
    store.save_online_paper(cfg(), request.get_json(silent=True) or {}, paper_id)
    c = cfg()
    return jsonify({"papers": store.shop_papers(c), "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.post("/api/admin/papers/<paper_id>/icc")
def api_admin_icc_upload(paper_id):
    f = request.files.get("file")
    if not f:
        return error("Keine Datei")
    if Path(f.filename or "").suffix.lower() not in (".icc", ".icm"):
        return error("Bitte eine .icc- oder .icm-Datei wählen")
    c = cfg()
    name = store.upload_icc(c, paper_id, f.read(colorpipe.MAX_PROFILE_BYTES + 1))
    c = cfg()
    return jsonify({"name": name, "papers": store.shop_papers(c), "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.delete("/api/admin/papers/<paper_id>/icc")
def api_admin_icc_remove(paper_id):
    c = cfg()
    store.remove_icc(c, paper_id)
    c = cfg()
    return jsonify({"papers": store.shop_papers(c), "points": store.price_points(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.get("/api/admin/print-settings")
def api_print_settings_get():
    return jsonify(_print_settings(cfg()))


@app.post("/api/admin/print-settings")
def api_print_settings_set():
    c = cfg()
    try:
        write_trigger_overrides(c, request.get_json(silent=True) or {})
    except ValueError as exc:
        return error(str(exc))
    return jsonify(_print_settings(cfg()))


def _print_settings(c) -> dict:
    t = c.triggers
    defaults = asdict(Triggers(**c.raw.get("triggers", {})))   # config.toml, without the admin's changes
    defaults["gutter_mm"] = Layout(**c.raw.get("layout", {})).gutter_mm
    conn = db.connect(c.paths.db)
    try:
        last = db.get_meta(conn, "last_print_at")
        planned = db.get_meta(conn, "print_planned_at")
        next_run = planner.next_run_at(c, conn)
    finally:
        conn.close()
    return {"values": {**asdict(t), "gutter_mm": c.layout.gutter_mm}, "defaults": defaults, "changed": sorted(c.trigger_overrides),
            "last_print_at": last, "planned_at": planned,
            "next_run_at": next_run.isoformat(timespec="minutes") if next_run else None}


def _pickup_admin(conn) -> dict:
    return {"days": store.pickup_days(conn), "lead_days": store.get_pickup(conn)["lead_days"],
            "bookable": [d["date"] for d in store.pickup_dates(conn)], "bookings": store.bookings(conn)}


@app.get("/api/admin/pickup")
def api_admin_pickup_get():
    conn = store.connect(cfg())
    try:
        return jsonify(_pickup_admin(conn))
    finally:
        conn.close()


@app.post("/api/admin/pickup")
def api_admin_pickup_set():
    conn = store.connect(cfg())
    try:
        store.set_pickup(conn, request.get_json(silent=True))
        return jsonify(_pickup_admin(conn))
    finally:
        conn.close()


@app.post("/api/admin/orders/<order_no>/pickup")
def api_admin_order_pickup(order_no):
    c = cfg()
    conn = store.connect(c)
    try:
        return jsonify(store.set_order_pickup(c, conn, order_no, (request.get_json(silent=True) or {}).get("pickup")))
    finally:
        conn.close()

def _sorting_list(c, items: list[str]) -> list[dict]:
    """Which prints of this batch belong to which order, and is the order complete afterwards?"""
    pconn = db.connect(c.paths.db)
    try:
        groups: dict[str, list[str]] = {}
        for iid in items:
            row = pconn.execute("SELECT order_id FROM items WHERE item_id=?", (iid,)).fetchone()
            groups.setdefault(row["order_id"] if row else "?", []).append(iid)
        out = []
        for order_id, ids in groups.items():
            others = pconn.execute(
                f"SELECT item_id, status, paper_id FROM items WHERE order_id=? AND item_id NOT IN"
                f" ({','.join('?' * len(ids))})", (order_id, *ids)).fetchall()
            missing = [r["item_id"] for r in others if r["status"] != "printed"]
            out.append({"order_id": order_id, "items": ids, "complete": not missing, "missing": missing})
        return out
    finally:
        pconn.close()


def _queue(c, conn) -> list[dict]:
    """The prints still to do: not printed yet, or printed for an order not picked up yet. Picked-up
    orders are in «Abgeschlossen», event prints on the events page."""
    sconn = store.connect(c)
    try:
        active = store.active_order_numbers(sconn)
    finally:
        sconn.close()
    marks = ",".join("?" * len(active))
    rows = conn.execute("SELECT item_id, order_id, paper_id, width_mm, height_mm, border_mm, fit, status,"
                        " source_dpi, batch_id, note FROM items WHERE status != 'printed'"
                        + (f" OR order_id IN ({marks})" if active else "")
                        + " ORDER BY ingested_at DESC LIMIT 300", active).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/admin/orders")
def api_admin_orders():
    c = cfg()
    conn = store.connect(c)
    try:
        return jsonify(store.admin_orders(c, conn))
    finally:
        conn.close()


@app.get("/admin/abgeschlossen")
def admin_done():
    return send_from_directory(app.static_folder, "abgeschlossen.html")


@app.get("/api/admin/orders/done")
def api_admin_orders_done():
    """Picked-up and cancelled orders: «Abgeschlossen»."""
    c = cfg()
    a = request.args
    try:
        offset = int(a.get("offset") or 0)
    except ValueError:
        offset = 0
    conn = store.connect(c)
    try:
        return jsonify(store.done_orders(c, conn, a.get("month", ""), a.get("q", ""), offset))
    finally:
        conn.close()


@app.get("/api/admin/print-book")
def api_print_book():
    """What was printed per month: sizes, papers, roll or sheet, material used."""
    c = cfg()
    conn = db.connect(c.paths.db)
    try:
        return jsonify({"months": stats.months(c, conn)})
    finally:
        conn.close()


@app.get("/api/admin/print-book.csv")
def api_print_book_csv():
    c = cfg()
    month = request.args.get("month", "")
    conn = db.connect(c.paths.db)
    try:
        rows = stats.csv_rows(c, conn, month or None)
    finally:
        conn.close()
    buf = io.StringIO()
    csv.writer(buf, delimiter=";").writerows(rows)
    name = f"druckbuch-{month or 'alle'}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/admin/orders/<order_no>/status")
def api_admin_status(order_no):
    """Manual steps: ready (cut and packed, customer may come) and picked_up."""
    c = cfg()
    to = (request.get_json(silent=True) or {}).get("status")
    conn = store.connect(c)
    try:
        store.advance(conn, order_no, to)
        return jsonify({"ok": True})
    finally:
        conn.close()


@app.get("/api/queue")
def api_queue():
    c = cfg()
    conn = db.connect(c.paths.db)
    try:
        inbox = sorted(p.name for p in c.paths.inbox.glob("*.json")) if c.paths.inbox.is_dir() else []
        rejected = sorted(p.name for p in c.paths.rejected.glob("*.reason.txt")) if c.paths.rejected.is_dir() else []
        return jsonify({"items": _queue(c, conn), "inbox": inbox, "rejected": rejected,
                        "print_request": runner.pending_request(c), "backend": c.printer.backend,
                        "order_requests": runner.pending_order_requests(c),
                        "forced_other_paper": planner.forced_on_other_paper(c, conn, runner.pending_order_requests(c)),
                        "loaded_paper": planner.loaded_paper(c, conn),
                        "printer": {"id": c.model.id, "name": c.model.name} if c.model else None,
                        "papers": [{"id": p.id, "name": p.name} for p in c.papers.values() if p.roll]})
    finally:
        conn.close()


@app.post("/api/loaded-paper")
def api_loaded_paper():
    c = cfg()
    paper = (request.get_json(silent=True) or {}).get("paper")
    if paper not in c.papers:
        return error("Unbekanntes Papier")
    if not c.papers[paper].roll:
        return error(f"{c.papers[paper].name} gibt es nur als Einzelblatt")
    conn = db.connect(c.paths.db)
    try:
        db.set_meta(conn, "loaded_paper", paper)
    finally:
        conn.close()
    return jsonify({"loaded_paper": paper})


@app.post("/api/layout")
def api_layout():
    """Take in the inbox and lay out the next batch as a trial (nothing is marked printed)."""
    c = cfg()
    conn = db.connect(c.paths.db)
    try:
        with runner.lock(c):
            got = intake.run(c, conn)
            plan, run_at = planner.preview_plan(c, conn)
            result = {"accepted": got.accepted, "rejected": [{"file": n, "reason": r} for n, r in got.rejected],
                      "loaded_paper": planner.loaded_paper(c, conn),
                      "waiting_other_paper": [dict(r) for r in planner.waiting_for_other_paper(c, conn)],
                      "paper_change": [{"paper_id": x["paper_id"], "due": x["due"]}
                                       for x in planner.paper_change_needed(c, conn)]}
            if plan:
                stamp = "vorschau_" + datetime.now().strftime("%Y%m%d-%H%M%S")
                try:
                    files = render.build(c, conn, plan, stamp)
                    # one sheet for every later run that is already planned
                    forecast = []
                    for f in plan.forecast or [{"run": 0, "items": plan.item_ids, "efficiency": plan.efficiency}]:
                        entry = {"at": f["at"] if f["run"] else run_at.isoformat(timespec="minutes"),
                                 "count": len(f["items"]), "efficiency": f["efficiency"], "items": f["items"]}
                        if f["run"] == 0:
                            entry.update(_sheet(stamp, files, plan))
                        elif f["items"]:
                            later = planner.plan_for_items(c, conn, f["items"], f"geplanter Drucklauf {f['run'] + 1}")
                            if later:
                                bid = f"{stamp}_lauf{f['run'] + 1}"
                                entry.update(_sheet(bid, render.build(c, conn, later, bid), later))
                        forecast.append(entry)
                except render.RenderItemError as exc:
                    return error(f"Bild von {exc.item_id} lässt sich nicht verarbeiten: {exc}")
                result["plan"] = {
                    "items": plan.item_ids, "length_mm": round(plan.length_mm), "efficiency": plan.efficiency,
                    "reason": plan.reason, "left_over": plan.left_over, "deferred": plan.deferred,
                    "run_at": run_at.isoformat(timespec="minutes"), "forecast": forecast,
                }
                batch_id = stamp
                result["sorting"] = _sorting_list(c, plan.item_ids)
                result["preview_url"] = f"/batches/{batch_id}/{files.preview.name}"
                result["pdf_url"] = f"/batches/{batch_id}/{files.pdf.name}"
            result["items"] = _queue(c, conn)
            return jsonify(result)
    except runner.Locked as exc:
        return error(str(exc), 409)
    finally:
        conn.close()


def _sheet(batch_id: str, files, plan) -> dict:
    return {"preview_url": f"/batches/{batch_id}/{files.preview.name}", "pdf_url": f"/batches/{batch_id}/{files.pdf.name}",
            "length_mm": round(plan.length_mm), "sheet_items": plan.item_ids, "left_over": plan.left_over}


BATCH_STATUS = {"building": "wird gebaut", "sending": "wird gesendet", "sent": "gedruckt", "failed": "fehlgeschlagen",
                "unknown": "unklar", "discarded": "verworfen"}


@app.post("/api/admin/reprint")
def api_admin_reprint():
    """Reprint after a misprint: the printer PC adds a new print for each chosen one (same original,
    crop and pickup date). now = print it right away instead of in the next print run."""
    c = cfg()
    body = request.get_json(silent=True) or {}
    ids = list(dict.fromkeys(str(i) for i in body.get("item_ids") or []))
    conn = db.connect(c.paths.db)
    try:
        for iid in ids:            # check here too, so the admin gets the reason at once
            row = conn.execute("SELECT status, image_path FROM items WHERE item_id=?", (iid,)).fetchone()
            if row is None or row["status"] != "printed":
                return error(f"{iid}: nur gedruckte Drucke lassen sich nachdrucken")
            if not Path(row["image_path"]).is_file():
                return error(f"{iid}: Original schon gelöscht (Aufräumen), Nachdruck nur mit neuem Upload")
            done = runner.reprinted_as(conn, iid)
            if done:
                return error(f"{iid}: schon einmal nachgedruckt ({done}). Misslingt auch der Nachdruck, "
                             f"im Batch des Nachdrucks {done} wählen.")
        try:
            runner.request_reprint(c, ids, body.get("reason", ""), bool(body.get("now")))
        except runner.ReprintError as exc:
            return error(str(exc))
        if c.printer.backend != "dryrun":
            return jsonify({"message": f"Nachdruck von {len(ids)} Drucken angefordert: Der Drucker-PC übernimmt ihn"
                            " beim nächsten Lauf" + (" und druckt sofort." if body.get("now") else
                                                     " und druckt ihn im nächsten Drucklauf.")})
        with runner.lock(c):                 # test mode: the printer PC's part right away
            runner.take_reprint_requests(c, conn)
    except runner.Locked as exc:
        return error(str(exc), 409)
    finally:
        conn.close()
    if body.get("now"):
        return _run(c, False)
    return jsonify({"message": f"Nachdruck von {len(ids)} Drucken angelegt: kommt in den nächsten Drucklauf."})


@app.get("/api/admin/batches")
def api_admin_batches():
    """Every batch the print PC has built, newest first, with its files while they still exist."""
    c = cfg()
    conn = db.connect(c.paths.db)
    try:
        rows = conn.execute(
            "SELECT b.*, (SELECT COUNT(*) FROM items i WHERE i.batch_id = b.batch_id) AS n,"
            " (SELECT GROUP_CONCAT(DISTINCT i.order_id) FROM items i WHERE i.batch_id = b.batch_id) AS orders"
            " FROM batches b ORDER BY b.created_at DESC, b.rowid DESC LIMIT 200").fetchall()
        requested = {i for req in runner.pending_reprints(c) for i in req.get("item_ids", [])}
        out = []
        for r in rows:
            files = {}
            for key, col in (("preview_url", "preview_path"), ("pdf_url", "pdf_path")):
                if r[col] and (c.paths.batches / r["batch_id"] / Path(r[col]).name).is_file():
                    files[key] = f"/batches/{r['batch_id']}/{Path(r[col]).name}"
            paper = c.papers.get(r["paper_id"])
            layout = json.loads(r["layout"]) if r["layout"] else None
            if layout is None and r["pdf_path"] and r["status"] == "sent":
                # built before the layout was stored: read it back from the PDF once
                pdf = c.paths.batches / r["batch_id"] / Path(r["pdf_path"]).name
                ids = {x["item_id"] for x in conn.execute("SELECT item_id FROM items WHERE batch_id=?", (r["batch_id"],))}
                layout = render.layout_from_pdf(pdf, ids) if pdf.is_file() else None
                if layout:
                    conn.execute("UPDATE batches SET layout=? WHERE batch_id=?", (json.dumps(layout), r["batch_id"]))
            prints = []
            for it in conn.execute("SELECT item_id, label, width_mm, height_mm, status, reprint_of FROM items"
                                   " WHERE batch_id=? ORDER BY item_id", (r["batch_id"],)):
                again = [x["item_id"] for x in conn.execute(
                    "SELECT item_id FROM items WHERE reprint_from=? ORDER BY item_id", (it["item_id"],))]
                prints.append({"id": it["item_id"], "label": it["label"], "w": it["width_mm"], "h": it["height_mm"],
                               "status": it["status"], "reprint": bool(it["reprint_of"]), "reprinted": again,
                               "requested": it["item_id"] in requested})
            out.append({"batch_id": r["batch_id"], "paper": paper.name if paper else r["paper_id"],
                        "layout": layout, "prints": prints,
                        "status": r["status"], "status_text": BATCH_STATUS.get(r["status"], r["status"]),
                        "reason": r["reason"], "length_mm": round(r["length_mm"] or 0), "efficiency": r["efficiency"],
                        "created_at": r["created_at"], "sent_at": r["sent_at"], "error": r["error"],
                        "items": r["n"], "orders": sorted(filter(None, (r["orders"] or "").split(","))), **files})
        return jsonify(out)
    finally:
        conn.close()


@app.post("/api/run")
def api_run():
    """What the scheduler does every 15 minutes. Only allowed while the backend is dryrun."""
    c = cfg()
    if c.printer.backend != "dryrun":
        return error("Nur im Testmodus (backend = dryrun) erlaubt", 403)
    return _run(c, bool((request.get_json(silent=True) or {}).get("force")), as_check=True)


@app.post("/api/print-request")
def api_print_request():
    """«Jetzt drucken»: the next run on the printer PC prints whatever the efficiency.
    In test mode (dryrun) the run happens right away, so the result can be seen."""
    c = cfg()
    req = runner.request_print(c, by="admin")
    if c.printer.backend == "dryrun":
        return _run(c, False)
    return jsonify({"requested": req, "message": "Druck angefordert: Der Drucker-PC druckt beim nächsten Lauf"
                    " (spätestens in 15 Minuten), auch bei schlechter Ausnutzung."})


@app.post("/api/admin/orders/<order_no>/print-now")
def api_order_print_now(order_no):
    """«Sofort drucken»: the order's prints go first onto the next sheet, which is printed at once."""
    c = cfg()
    conn = store.connect(c)
    try:
        order = store.get_order(conn, order_no)
        if order["status"] != "paid":
            return error("Nur bezahlte Bestellungen, die noch nicht abholbereit sind")
    finally:
        conn.close()
    runner.request_order_print(c, order_no)
    if c.printer.backend == "dryrun":
        return _run(c, False)
    return jsonify({"message": f"Bestellung {order_no} wird beim nächsten Lauf des Drucker-PCs gedruckt"
                    " (spätestens in 15 Minuten). Liegt ein anderes Papier, steht «Papier wechseln» in der Druckerei."})


@app.delete("/api/admin/orders/<order_no>/print-now")
def api_order_print_now_cancel(order_no):
    runner.clear_order_request(cfg(), order_no)
    return jsonify({"ok": True})


# ---------- «Druckfile für Abholtermin»: all open prints of one pickup date in ONE file ----------

def _due_arg(due: str) -> str:
    try:
        return date.fromisoformat(due).isoformat()
    except ValueError:
        abort(400)


@app.get("/api/admin/date-files")
def api_date_files():
    c = cfg()
    conn = db.connect(c.paths.db)
    try:
        requested = set(runner.pending_date_requests(c))
        dates = [{**d, "requested": d["due"] in requested} for d in planner.pending_dates(c, conn)]
        return jsonify({"dates": dates, "requested": sorted(requested), "loaded_paper": planner.loaded_paper(c, conn),
                        "max_length_mm": c.layout.max_length_mm})
    finally:
        conn.close()


@app.post("/api/admin/date-files/<due>/preview")
def api_date_file_preview(due):
    """Build the print file for this pickup date as a trial (nothing is marked printed)."""
    c = cfg()
    due = _due_arg(due)
    conn = db.connect(c.paths.db)
    try:
        with runner.lock(c):
            intake.run(c, conn)
            plan = planner.plan_for_date(c, conn, due)
            other = next((d["other"] for d in planner.pending_dates(c, conn) if d["due"] == due), 0)
            if plan is None:
                return error(f"Keine offenen Drucke für den {due} auf dem eingelegten Papier"
                             + (f" ({other} auf anderem Papier)" if other else ""))
            batch_id = f"vorschau_termin_{due}_" + datetime.now().strftime("%H%M%S")
            try:
                files = render.build(c, conn, plan, batch_id)
            except render.RenderItemError as exc:
                return error(f"Bild von {exc.item_id} lässt sich nicht verarbeiten: {exc}")
            return jsonify({"due": due, "count": len(plan.item_ids), "other": other, "reason": plan.reason,
                            "length_mm": round(plan.length_mm), "efficiency": plan.efficiency,
                            "too_long": plan.length_mm > c.layout.max_length_mm, "max_length_mm": c.layout.max_length_mm,
                            "sorting": _sorting_list(c, plan.item_ids),
                            "preview_url": f"/batches/{batch_id}/{files.preview.name}",
                            "pdf_url": f"/batches/{batch_id}/{files.pdf.name}"})
    except runner.Locked as exc:
        return error(str(exc), 409)
    finally:
        conn.close()


@app.post("/api/admin/date-files/<due>/print")
def api_date_file_print(due):
    """The printer PC prints this date's file on its next run (in test mode: right away)."""
    c = cfg()
    due = _due_arg(due)
    runner.request_date_print(c, due)
    if c.printer.backend == "dryrun":
        return _run(c, False)
    return jsonify({"message": f"Druckfile für den {due} angefordert: Der Drucker-PC druckt es beim nächsten Lauf"
                    " (spätestens in 15 Minuten) als einen Druck. Liegt ein anderes Papier, wartet es darauf."})


@app.delete("/api/admin/date-files/<due>/print")
def api_date_file_print_cancel(due):
    runner.clear_date_request(cfg(), _due_arg(due))
    return jsonify({"ok": True})


@app.delete("/api/print-request")
def api_print_request_cancel():
    runner.clear_request(cfg())
    return jsonify({"requested": None})


def _run(c, force: bool, as_check: bool = False):
    """Test page: «Zeitplaner-Lauf» simulates the next scheduled print run: the clock is set to its
    time, so it prints exactly what «PDF-Layout bauen» showed, and the next click is the run after."""
    conn = db.connect(c.paths.db)
    try:
        with runner.lock(c):
            when = planner.simulated_run_time(c, conn) if as_check else None
            message = runner.run_once(c, conn, force=force, check_now=as_check, skip_final_wait=as_check,
                                      run_now=as_check, now=when)
            if when:
                message = f"Simuliert: Drucklauf vom {when.astimezone().strftime('%d.%m.%Y %H:%M')}. {message}"
            out = {"message": message}
            last = conn.execute("SELECT * FROM batches ORDER BY created_at DESC LIMIT 1").fetchone()
            if last and last["preview_path"] and "Batch " in message:
                items = [r["item_id"] for r in conn.execute("SELECT item_id FROM items WHERE batch_id=?",
                                                              (last["batch_id"],))]
                out["sorting"] = _sorting_list(c, items)
                out["preview_url"] = f"/batches/{last['batch_id']}/{Path(last['preview_path']).name}"
                out["pdf_url"] = f"/batches/{last['batch_id']}/{Path(last['pdf_path']).name}"
            out["items"] = _queue(c, conn)
            return jsonify(out)
    except (runner.Locked, backends.SendFailed) as exc:
        return error(str(exc), 409)
    finally:
        conn.close()


@app.get("/batches/<path:name>")
def batch_file(name):
    return send_from_directory(cfg().paths.batches, name)


def main() -> None:
    port = int(os.environ.get("PORT", "8600"))
    print(f"Shop:  http://127.0.0.1:{port}\nAdmin: http://127.0.0.1:{port}/admin")
    app.run(host="127.0.0.1", port=port, debug=False)
