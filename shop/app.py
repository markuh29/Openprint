"""Shop prototype: storefront (/), admin (/admin, /admin/anlaesse) and their JSON API.

Local development (binds to 127.0.0.1). The admin has no login until there is an admin account
(accounts.py) or the environment variable OPENPRINT_ADMIN_PASSWORD: then everything but the
storefront, the accounts and the guest page (/e/<code>) is for admins only. The print side cannot tell these orders from any other source: paid orders arrive in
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
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path

from itsdangerous import BadData, URLSafeTimedSerializer
from flask import Flask, Response, abort, g, jsonify, redirect, request, send_file, send_from_directory, session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from autoprint import backends, catalog, colorpipe, db, intake, limits, media, planner, quality, render, runner, stats  # noqa: E402
from autoprint import costs as print_costs  # noqa: E402
from autoprint.config import Layout, Triggers, load, printer_choices, write_printer_choice, write_trigger_overrides  # noqa: E402

from . import accounts, costs, events, mailer, payments, store  # noqa: E402

CONFIG_PATH = os.environ.get("AUTOPRINT_CONFIG", str(ROOT / "config.toml"))
PREVIEW_PX = 1600

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
app.config["AUTOPRINT_CONFIG"] = CONFIG_PATH
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.register_blueprint(events.bp)
app.register_blueprint(costs.bp)



def _secret_key() -> str:
    """Signs the login cookies. Kept in the local folder, so a restart does not log everyone out."""
    if os.environ.get("OPENPRINT_SECRET_KEY"):
        return os.environ["OPENPRINT_SECRET_KEY"]
    path = load(CONFIG_PATH).paths.db.parent / "shop_secret.key"
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return path.read_text(encoding="ascii").strip()


app.config["SECRET_KEY"] = _secret_key()

# ---------------------------------------------------------------- login and access
# Everything else is for admins only, as soon as there is an admin login (_admin_open).
PUBLIC_PREFIXES = ("/static/", "/api/config", "/api/upload", "/uploads/", "/api/quote", "/api/checkout",
                   "/api/orders/", "/shop-thumbs/", "/api/pickup/", "/e/", "/api/einreichen/", "/admin/login",
                   "/api/admin/login", "/api/account")
MAX_PER_HOUR = 10                                # new accounts, or password mails, per network address
CONFIRM_DAYS = 30
_failures: dict[str, tuple[int, float]] = {}
_asked: dict[tuple[str, str], list[float]] = {}


def _admin_password() -> str:
    return os.environ.get("OPENPRINT_ADMIN_PASSWORD", "")


@contextmanager
def shop_db():
    conn = store.connect(cfg())
    try:
        yield conn
    finally:
        conn.close()


def current_user():
    """The account logged in, or None. Read once per request, so a lock or a new role counts at once."""
    if "user" not in g:
        g.user = None
        if session.get("uid"):
            with shop_db() as conn:
                row = conn.execute("SELECT * FROM users WHERE id=? AND session=? AND active=1",
                                   (session["uid"], session.get("v"))).fetchone()
            g.user = row
    return g.user


def _admin_open() -> bool:
    """Local prototype: neither an admin password nor an admin account exists yet."""
    if _admin_password():
        return False
    with shop_db() as conn:
        return not accounts.admin_exists(conn)


def _dev() -> bool:
    """`python -m shop dev`: the admin without a login, for work on one's own computer. Only for a
    browser on this computer: a tunnel or proxy also connects from 127.0.0.1, but shows in the host
    name or the forwarding headers; a foreign website shows in Origin."""
    if not app.config.get("DEV_MODE") or request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    if any(h in request.headers for h in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Cf-Connecting-Ip")):
        return False
    if request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
        return False
    return request.headers.get("Origin") in (None, request.host_url.rstrip("/"))


def is_admin() -> bool:
    user = current_user()
    return bool(_dev() or (session.get("admin") and _admin_password()) or (user and user["role"] == "admin") or _admin_open())


def _admin_name() -> str:
    user = current_user()
    return user["name"] if user else "Admin"


def _my_id() -> int | None:
    user = current_user()
    return user["id"] if user else None


@app.before_request
def admin_gate():
    if request.path == "/" or request.path.startswith(PUBLIC_PREFIXES) or is_admin():
        return None
    if request.path.startswith("/api/") or request.method != "GET":
        return jsonify({"error": "Bitte als Admin anmelden", "login": True}), 401
    return redirect("/admin/login?next=" + request.path)


def _log_in(user) -> None:
    session.clear()
    session.permanent = True
    session["uid"], session["v"] = user["id"], user["session"]
    g.user = user


def _throttled(attempt):
    """Run a login attempt (returns True if it worked); five failures block the address for a minute."""
    ip = request.remote_addr or "?"
    n, until = _failures.get(ip, (0, 0.0))
    if n >= 5 and until > time.time():
        return error(f"Zu viele Versuche. Bitte {until - time.time():.0f} Sekunden warten.", 429)
    if not attempt():
        _failures[ip] = (n + 1, time.time() + 60)
        time.sleep(1)
        return error("E-Mail oder Passwort stimmt nicht", 401)
    _failures.pop(ip, None)
    return None


def _account_login(body: dict, role: str | None = None) -> bool:
    with shop_db() as conn:
        user = accounts.login(conn, body.get("email"), body.get("password"))
    if user is None or (role and user["role"] != role):
        return False
    _log_in(user)
    return True


@app.get("/admin/login")
def admin_login_page():
    return send_from_directory(app.static_folder, "login.html")


@app.post("/api/admin/login")
def admin_login():
    """An admin account (e-mail and password), or without an e-mail OPENPRINT_ADMIN_PASSWORD."""
    body = request.get_json(silent=True) or {}

    def attempt() -> bool:
        if body.get("email"):
            return _account_login(body, role="admin")
        if not _admin_password() or not hmac.compare_digest(str(body.get("password", "")).encode(),
                                                            _admin_password().encode()):
            return False
        session.clear()
        session["admin"] = True
        return True

    return _throttled(attempt) or jsonify({"ok": True})


@app.post("/api/admin/logout")
@app.post("/api/account/logout")
def logout():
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
        entry["largest"] = p["largest"]
        entry["usable_width_mm"] = min(entry["usable_width_mm"], p["largest"][0])
        if any(limits.problem(c, p["id"], *size) for size in s["sizes"]):
            entry["sizes"] = [n for n in entry.get("sizes", range(len(s["sizes"]))) if not limits.problem(c, p["id"], *s["sizes"][n])]
            if not entry["sizes"]:
                continue
        if p["min_size"] or p["max_size"]:          # the admin's size range for this paper
            sizes = [n for n in entry.get("sizes", range(len(s["sizes"])))
                     if store.size_in_range(*s["sizes"][n], p["min_size"], p["max_size"])]
            if not sizes:
                continue
            entry.update(sizes=sizes, min_size=p["min_size"], max_size=p["max_size"],
                         range_text=store.range_text(p["min_size"], p["max_size"]))
        entry["from_cents"] = min(entry["prices"][n] for n in entry.get("sizes", range(len(s["sizes"]))))
        papers.append(entry)
    return jsonify({
        "name": s["name"], "papers": papers, "sizes": s["sizes"],
        "formats": colorpipe.formats_text(), "extensions": colorpipe.extensions(),
        "borders_mm": s["borders_mm"],
        "quality": quality.rules(c), "countries": s["countries"],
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
    if not colorpipe.accepts(f.filename):
        return error(f"Nur {colorpipe.formats_text()}")
    upload_id = secrets.token_hex(8)
    folder = c.paths.uploads / upload_id
    folder.mkdir(parents=True)
    original = folder / f"original{ext}"
    f.save(original)
    try:
        img, info = colorpipe.preview(original, PREVIEW_PX)
        img.save(folder / "preview.jpg", "JPEG", quality=85)
    except Exception as exc:  # broken file, CMYK without profile, ...
        shutil.rmtree(folder, ignore_errors=True)
        return error(f"Bild nicht lesbar: {colorpipe.reason(exc)}")
    meta = {"filename": Path(f.filename).name, "ext": ext, "width_px": info.width, "height_px": info.height,
            "has_profile": info.has_profile, "color": info.color}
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
    benefit = None
    if current_user():
        with shop_db() as conn:
            benefit = accounts.benefit_for(cfg(), conn, current_user())
    return jsonify(store.quote(cfg(), body.get("lines", []), body.get("shipping_id"), benefit))


@app.post("/api/checkout")
def api_checkout():
    c = cfg()
    body = request.get_json(silent=True) or {}
    if not body.get("terms"):
        return error("Bitte die AGB akzeptieren")
    conn = store.connect(c)
    try:
        order = store.create_order(c, conn, body.get("lines"), body.get("customer"), body.get("shipping_id"),
                                   payment=payments.provider(c), pickup=body.get("pickup"), user=current_user())
        user = current_user()
        if user and not user["address"]:             # first order: remember the address for the next one
            accounts.update_profile(conn, user["id"], {**body["customer"], "name": user["name"]})
    finally:
        conn.close()
    url = f"#/bestellung/{order['order_no']}/{order['token']}" if order["paid"] else payments.start(c, order)
    return jsonify({**order, "pay_url": url})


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


# ---------------------------------------------------------------- accounts

def _account(conn) -> dict:
    user = current_user()
    if user is None:
        return {"user": None}
    user = accounts.get(conn, user["id"])
    return {"user": accounts.view(user), "benefit": accounts.benefit_for(cfg(), conn, user)}


def _need_user():
    if current_user() is None:
        abort(401)
    return current_user()


@app.errorhandler(401)
def not_logged_in(_exc):
    return error("Bitte anmelden", 401)


@app.get("/api/account")
def api_account():
    with shop_db() as conn:
        return jsonify(_account(conn))


def _too_often(what: str) -> bool:
    """Counts this request; True once a network address did it more than MAX_PER_HOUR times."""
    key, now = (what, request.remote_addr or "?"), time.time()
    _asked[key] = [*(t for t in _asked.get(key, []) if t > now - 3600), now][-MAX_PER_HOUR - 1:]
    return len(_asked[key]) > MAX_PER_HOUR


def _confirm_tokens() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="email-confirm")


def _mail_confirmation(conn, user) -> None:
    mailer.confirm(cfg(), conn, user, _confirm_tokens().dumps([user["id"], user["email"]]))


@app.post("/api/account/register")
def api_register():
    if _too_often("register"):
        return error("Zu viele neue Konten von dieser Adresse. Bitte später nochmals versuchen.", 429)
    body = request.get_json(silent=True) or {}
    with shop_db() as conn:
        user = accounts.create(conn, body.get("email"), body.get("name"), str(body.get("password") or ""))
        _mail_confirmation(conn, user)
        _log_in(user)
        return jsonify(_account(conn))


@app.post("/api/account/confirm")
def api_confirm():
    """The link from the confirmation mail."""
    try:
        user_id, email = _confirm_tokens().loads(str((request.get_json(silent=True) or {}).get("token") or ""),
                                                 max_age=CONFIRM_DAYS * 86400)
    except (BadData, ValueError, TypeError):
        return error("Dieser Link ist ungültig oder abgelaufen. Unter «Mein Konto» kannst du einen neuen verlangen.")
    with shop_db() as conn:
        accounts.confirm(conn, user_id, email)
        g.pop("user", None)                          # read again: confirmed now
        return jsonify(_account(conn))


@app.post("/api/account/confirm/send")
def api_confirm_send():
    user = _need_user()
    with shop_db() as conn:
        if mailer.recent(conn, "confirm", user["email"]) >= 3:
            return error("Wir haben dir schon mehrere E-Mails geschickt. Schau auch im Spam-Ordner nach.", 429)
        _mail_confirmation(conn, user)
    return jsonify({"ok": True, "test": mailer.status(cfg())["mode"] == "test"})


@app.post("/api/account/forgot")
def api_forgot():
    """The answer is the same whether or not the account exists."""
    if _too_often("forgot"):
        return error("Zu viele Anfragen. Bitte später nochmals versuchen.", 429)
    with shop_db() as conn:
        accounts.forgot(cfg(), conn, (request.get_json(silent=True) or {}).get("email"))
    return jsonify({"ok": True, "test": mailer.status(cfg())["mode"] == "test"})


@app.post("/api/account/login")
def api_login():
    refused = _throttled(lambda: _account_login(request.get_json(silent=True) or {}))
    if refused:
        return refused
    with shop_db() as conn:
        return jsonify(_account(conn))


@app.post("/api/account/set-password")
def api_set_password():
    """With a one-time link, mailed or from an admin (new account or forgotten password)."""
    body = request.get_json(silent=True) or {}
    with shop_db() as conn:
        _log_in(accounts.use_link(conn, body.get("token"), body.get("password")))
        return jsonify(_account(conn))


@app.post("/api/account/password")
def api_change_password():
    body = request.get_json(silent=True) or {}
    user = _need_user()
    with shop_db() as conn:
        accounts.change_password(conn, user, body.get("old"), body.get("new"))
        _log_in(accounts.get(conn, user["id"]))      # this browser stays logged in, the others do not
    return jsonify({"ok": True})


@app.post("/api/account/profile")
def api_profile():
    user = _need_user()
    with shop_db() as conn:
        accounts.update_profile(conn, user["id"], request.get_json(silent=True) or {})
        return jsonify(_account(conn))


@app.get("/api/account/orders")
def api_account_orders():
    user = _need_user()
    with shop_db() as conn:
        return jsonify({"orders": accounts.orders(cfg(), conn, user["id"])})


@app.post("/api/account/claim")
def api_claim():
    user, body = _need_user(), request.get_json(silent=True) or {}
    with shop_db() as conn:
        accounts.claim(conn, user["id"], str(body.get("order_no", "")), str(body.get("token", "")))
    return jsonify({"ok": True})


# ---------------------------------------------------------------- admin: people and benefits

@app.get("/admin/personen")
def admin_people():
    return send_from_directory(app.static_folder, "personen.html")


@app.get("/api/admin/me")
def api_admin_me():
    user = current_user()
    return jsonify({"name": _admin_name(), "id": user["id"] if user else None, "open": _admin_open(),
                    "dev": _dev()})


def _people(conn, **extra):
    return jsonify({"users": accounts.admin_list(conn), "roles": accounts.ROLES,
                    "benefits": accounts.benefits(conn), "open": _admin_open(),
                    "sizes": store.settings(cfg(), with_prices=False)["sizes"], **extra})


def _password_link(conn, user_id: int) -> str:
    return f"{request.host_url}#/passwort/{accounts.new_link(conn, user_id)}"


@app.get("/api/admin/users")
def api_users():
    with shop_db() as conn:
        return _people(conn)


@app.post("/api/admin/users")
def api_user_new():
    """Create an account for someone. The one-time link for the password goes out by e-mail; without
    e-mails the answer has it, to pass on."""
    body = request.get_json(silent=True) or {}
    with shop_db() as conn:
        user = accounts.create(conn, body.get("email"), body.get("name"), role=body.get("role") or "customer")
        if mailer.active(cfg()):
            accounts.invite(cfg(), conn, user)
            return _people(conn, mailed=user["email"])
        return _people(conn, link=_password_link(conn, user["id"]), link_for=user["name"])


@app.post("/api/admin/users/<int:user_id>")
def api_user_update(user_id):
    with shop_db() as conn:
        accounts.admin_update(conn, user_id, request.get_json(silent=True) or {}, _admin_name(),
                              me=_my_id(), open_admin=_admin_open() and not _dev())
        return _people(conn)


@app.delete("/api/admin/users/<int:user_id>")
def api_user_delete(user_id):
    with shop_db() as conn:
        accounts.admin_delete(conn, user_id, _admin_name(), me=_my_id())
        return _people(conn)


@app.post("/api/admin/users/<int:user_id>/link")
def api_user_link(user_id):
    with shop_db() as conn:
        return _people(conn, link=_password_link(conn, user_id), link_for=accounts.get(conn, user_id)["name"])


@app.post("/api/admin/benefits")
def api_benefits():
    with shop_db() as conn:
        accounts.set_benefits(conn, request.get_json(silent=True) or {})
        return _people(conn)


# ---------------------------------------------------------------- admin: e-mails

@app.get("/admin/emails")
def admin_mails():
    return send_from_directory(app.static_folder, "emails.html")


@app.get("/api/admin/mails")
def api_mails():
    with shop_db() as conn:
        return jsonify(mailer.overview(cfg(), conn))


@app.post("/api/admin/mails/<int:mail_id>/retry")
def api_mail_retry(mail_id):
    with shop_db() as conn:
        mailer.retry(cfg(), conn, mail_id)
        return jsonify(mailer.overview(cfg(), conn))


@app.post("/api/admin/mails/test")
def api_mail_test():
    """Send one mail right now, to see whether the settings work."""
    c, to = cfg(), str((request.get_json(silent=True) or {}).get("to") or "").strip()
    state = mailer.status(c)
    if state["mode"] != "smtp":
        return error(state["problem"] or "In config.toml ist unter [email] noch kein Mailserver eingetragen")
    if not store.EMAIL.match(to):
        return error("Bitte eine gültige E-Mail-Adresse angeben")
    try:
        mailer.send(c, to, "Test-E-Mail", "Diese E-Mail bestätigt, dass der Versand funktioniert.")
    except Exception as exc:
        return error(mailer.explain(exc), 502)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- admin API

@app.get("/api/admin/papers")
def api_admin_papers_get():
    c = cfg()
    m = c.model.media
    return jsonify({"papers": store.shop_papers(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"],
                    "media": {"ext": m.file_ext, "tool": m.file_tool, "types": m.types}})


@app.post("/api/admin/papers")
def api_admin_papers_set():
    c = cfg()
    papers = store.set_shop_papers(c, (request.get_json(silent=True) or {}).get("papers"))
    return jsonify({"papers": papers,
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.post("/api/admin/papers/new")
def admin_paper_new():
    """Add a paper (it starts as «nur intern»; ICC profile and prices afterwards)."""
    pid = store.save_online_paper(cfg(), request.get_json(silent=True) or {})
    c = cfg()                                       # re-read: the new paper is in it now
    return jsonify({"id": pid, "papers": store.shop_papers(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.get("/api/admin/papers/catalog")
def admin_paper_catalog():
    """Papers of the makers to choose from (printers/papierkatalog.toml)."""
    return jsonify({"papers": catalog.overview(cfg())})


@app.post("/api/admin/papers/catalog")
def admin_paper_catalog_add():
    try:
        ids = catalog.add(cfg(), (request.get_json(silent=True) or {}).get("papers"))
    except ValueError as exc:
        return error(str(exc))
    c = cfg()                                       # re-read: the new papers are in it now
    return jsonify({"ids": ids, "papers": store.shop_papers(c), "catalog": catalog.overview(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.put("/api/admin/papers/<paper_id>/details")
def admin_paper_details(paper_id):
    """Change roll width, printer queues etc. of a paper added in the admin."""
    store.save_online_paper(cfg(), request.get_json(silent=True) or {}, paper_id)
    c = cfg()
    return jsonify({"papers": store.shop_papers(c),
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
    return jsonify({"name": name, "papers": store.shop_papers(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


@app.delete("/api/admin/papers/<paper_id>/icc")
def api_admin_icc_remove(paper_id):
    c = cfg()
    store.remove_icc(c, paper_id)
    c = cfg()
    return jsonify({"papers": store.shop_papers(c),
                    "sizes": store.settings(c, with_prices=False)["sizes"]})


def _paper_media(paper_id: str):
    return jsonify({"media": media.info(cfg(), paper_id)})      # re-read: with the change


@app.put("/api/admin/papers/<paper_id>/media")
def api_admin_media_set(paper_id):
    """Paper properties: weight, thickness, media type … (a record, see autoprint/media.py)."""
    store.save_media(cfg(), paper_id, request.get_json(silent=True))
    return _paper_media(paper_id)


@app.post("/api/admin/papers/<paper_id>/media-file")
def api_admin_media_file_upload(paper_id):
    f = request.files.get("file")
    if not f:
        return error("Keine Datei")
    store.save_media_file(cfg(), paper_id, f.filename or "", f.read(media.MAX_FILE_BYTES + 1))
    return _paper_media(paper_id)


@app.get("/api/admin/papers/<paper_id>/media-file")
def api_admin_media_file_get(paper_id):
    c = cfg()
    path = media.file_path(c, paper_id) if paper_id in c.papers else None
    if path is None:
        return error("Keine Mediendatei", 404)
    return send_file(path, mimetype="application/octet-stream", as_attachment=True,
                     download_name=media.info(c, paper_id)["file"]["name"])


@app.delete("/api/admin/papers/<paper_id>/media-file")
def api_admin_media_file_remove(paper_id):
    store.remove_media_file(cfg(), paper_id)
    return _paper_media(paper_id)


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


@app.get("/api/admin/printer")
def api_printer_get():
    c = cfg()
    return jsonify({"model": c.model.id, "models": printer_choices(CONFIG_PATH, c.raw)})


@app.post("/api/admin/printer")
def api_printer_set():
    """Choose the printer model. Not while prints wait for a paper the other printer does not have."""
    c, wanted = cfg(), str((request.get_json(silent=True) or {}).get("model") or "")
    new = next((m for m in printer_choices(CONFIG_PATH, c.raw) if m["id"] == wanted), None)
    if new is None:
        return error("Unbekanntes Druckermodell")
    if new["problem"]:
        return error(new["problem"])
    papers = load(CONFIG_PATH, model_id=wanted).papers
    conn = db.connect(c.paths.db)
    try:
        waiting = [r[0] for r in conn.execute("SELECT DISTINCT paper_id FROM items WHERE status IN ('queued', 'station', 'batched', 'held')")]
    finally:
        conn.close()
    missing = [c.papers[p].name if p in c.papers else p for p in waiting if p not in papers]
    if missing:
        return error(f"Es warten noch Drucke auf Papier, das {new['name']} nicht hat: {', '.join(missing)}. Zuerst drucken.", 409)
    write_printer_choice(c, wanted)
    return api_printer_get()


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
    return [{**dict(r), "quality": quality.judge(c, r["source_dpi"], r["width_mm"], r["height_mm"])
             if r["source_dpi"] else None} for r in rows]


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
        months, others = stats.months(c, conn), print_costs.other_orders(conn)
    finally:
        conn.close()
    sconn = store.connect(c)
    try:
        income = costs.revenue(sconn)
        others = costs.other_income(c, sconn, others)
    finally:
        sconn.close()
    out = []
    for m in months:                                 # an event counts in the month of its last print
        mine = [o for o in others if stats._month(o["at"]) == m["month"]]
        out.append({**m, "income": income.get(m["month"]), "other_income_cents": sum(o["net_cents"] or 0 for o in mine),
                    "other_expense_cents": sum(o["expense_cents"] for o in mine), "other_open": sum(o["net_cents"] is None for o in mine)})
    return jsonify({"months": out})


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
        store.advance(c, conn, order_no, to)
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


def main(dev: bool = False) -> None:
    """dev: the admin needs no login on this computer (_dev). Never on a server."""
    app.config["DEV_MODE"] = dev
    port = int(os.environ.get("PORT", "8600"))
    print(f"Shop:  http://127.0.0.1:{port}\nAdmin: http://127.0.0.1:{port}/admin" + ("  (Dev-Modus: ohne Anmeldung)" if dev else ""))
    mailer.start(cfg)
    app.run(host="127.0.0.1", port=port, debug=False)
