"""Accounts of the shop: login, roles (customer, community member, admin) and their benefits.

- Everyone can register and is then a customer. Only an admin gives out the other roles.
- Benefits belong to a role and are set in the admin: a discount and free prints per month.
  The server applies them when it prices a cart (store.quote).
- An address proves who someone is only after a link sent to it was used (email_confirmed_at). Then
  the orders placed with it without a login join the account; before, only with their secret link
  (claim). When e-mails are sent (mailer.active), customers get their benefits only from then on, so
  nobody collects free prints with made-up addresses.
- One-time links set a (new) password: mailed by the shop, or handed out by an admin.
- The admin is open as long as there is neither OPENPRINT_ADMIN_PASSWORD nor an admin account with
  a password (local prototype). `python -m shop admin <e-mail>` creates or rescues an admin.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from werkzeug.security import check_password_hash, generate_password_hash

from autoprint import db as print_db
from autoprint.config import Config

from . import mailer, store
from .store import ShopError

log = logging.getLogger("autoprint")
ROLES = {"customer": "Kunde/Kundin", "community": "Community-Mitglied", "admin": "Admin"}
MIN_PASSWORD = 8
LINK_DAYS = 7
FORGOT_HOURS = 2
ADDRESS = ("street", "zip", "city", "country", "phone")
NO_BENEFIT = {"discount_percent": 0.0, "free_prints": 0, "free_max_chf": 0.0,
              "free_min_size": None, "free_max_size": None}      # size range, see store.size_in_range


# ---------------------------------------------------------------- users

def _email(value) -> str:
    email = str(value or "").strip().lower()[:200]
    if not store.EMAIL.match(email):
        raise ShopError("Bitte eine gültige E-Mail-Adresse angeben")
    return email


def _name(value) -> str:
    name = " ".join(str(value or "").split())[:80]
    if not name:
        raise ShopError("Bitte einen Namen angeben")
    return name


def _hash(password) -> str:
    password = str(password or "")
    if not MIN_PASSWORD <= len(password) <= 200:
        raise ShopError(f"Das Passwort braucht mindestens {MIN_PASSWORD} Zeichen")
    return generate_password_hash(password)


def _role(value) -> str:
    if value not in ROLES:
        raise ShopError("Unbekannte Stufe")
    return value


def get(conn: sqlite3.Connection, user_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None:
        raise ShopError("Konto nicht gefunden")
    return row


def create(conn: sqlite3.Connection, email, name, password=None, role: str = "customer") -> sqlite3.Row:
    email, name, role = _email(email), _name(name), _role(role)
    hashed = _hash(password) if password is not None else None
    try:
        cur = conn.execute("INSERT INTO users(email, name, password, role, created_at) VALUES(?,?,?,?,?)",
                           (email, name, hashed, role, print_db.now_iso()))
    except sqlite3.IntegrityError:
        raise ShopError("Mit dieser E-Mail-Adresse gibt es schon ein Konto") from None
    return get(conn, cur.lastrowid)


_DUMMY = generate_password_hash(secrets.token_hex(16))


def login(conn: sqlite3.Connection, email, password) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM users WHERE email=?", (str(email or "").strip().lower(),)).fetchone()
    # same work for unknown addresses, so the time does not tell which accounts exist
    ok = check_password_hash(row["password"] if row and row["password"] else _DUMMY, str(password or ""))
    if not (ok and row and row["password"] and row["active"]):
        return None
    conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (print_db.now_iso(), row["id"]))
    if row["email_confirmed_at"]:
        _collect_orders(conn, row)
    return row


def set_password(conn: sqlite3.Connection, user_id: int, password) -> None:
    """Also ends every other session of this account and uses up open links."""
    conn.execute("UPDATE users SET password=?, session=session+1, link_hash=NULL, link_until=NULL,"
                 " link_mailed=0 WHERE id=?",
                 (_hash(password), user_id))


def change_password(conn: sqlite3.Connection, user: sqlite3.Row, old, new) -> None:
    if not check_password_hash(user["password"] or _DUMMY, str(old or "")):
        raise ShopError("Das bisherige Passwort stimmt nicht")
    set_password(conn, user["id"], new)


def _collect_orders(conn: sqlite3.Connection, user: sqlite3.Row) -> None:
    conn.execute("UPDATE orders SET user_id=? WHERE user_id IS NULL AND lower(email)=?", (user["id"], user["email"]))


def confirm(conn: sqlite3.Connection, user_id: int, email: str) -> None:
    """The person has read a mail sent to this address."""
    user = conn.execute("SELECT * FROM users WHERE id=? AND email=? AND active=1", (user_id, email)).fetchone()
    if user is None:
        raise ShopError("Dieses Konto gibt es nicht mehr")
    conn.execute("UPDATE users SET email_confirmed_at=COALESCE(email_confirmed_at, ?) WHERE id=?",
                 (print_db.now_iso(), user_id))
    _collect_orders(conn, user)


def forgot(cfg: Config, conn: sqlite3.Connection, email) -> None:
    """Mail a link for a new password. Says nothing about whether the account exists."""
    user = conn.execute("SELECT * FROM users WHERE email=? AND active=1", (_email(email),)).fetchone()
    if user and mailer.recent(conn, "password", user["email"]) < 3:
        mailer.password(cfg, conn, user, new_link(conn, user["id"], FORGOT_HOURS, mailed=True), FORGOT_HOURS)


def invite(cfg: Config, conn: sqlite3.Connection, user: sqlite3.Row) -> None:
    mailer.invite(cfg, conn, user, new_link(conn, user["id"], mailed=True), LINK_DAYS)


def new_link(conn: sqlite3.Connection, user_id: int, hours: int = LINK_DAYS * 24, mailed: bool = False) -> str:
    """One-time secret to set a password. Only its hash is stored. mailed: it goes only to the
    account's address, so using it confirms that address."""
    get(conn, user_id)
    token = secrets.token_urlsafe(24)
    conn.execute("UPDATE users SET link_hash=?, link_until=?, link_mailed=? WHERE id=?",
                 (hashlib.sha256(token.encode()).hexdigest(), time.time() + hours * 3600, int(mailed), user_id))
    return token


def use_link(conn: sqlite3.Connection, token, password) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE link_hash=? AND link_until>? AND active=1",
                       (hashlib.sha256(str(token or "").encode()).hexdigest(), time.time())).fetchone()
    if row is None:
        raise ShopError("Dieser Link ist abgelaufen oder schon benutzt. Bitte einen neuen verlangen.")
    set_password(conn, row["id"], password)
    if row["link_mailed"]:
        confirm(conn, row["id"], row["email"])
    return get(conn, row["id"])


def update_profile(conn: sqlite3.Connection, user_id: int, data: dict) -> None:
    address = {k: str(data.get(k) or "").strip()[:200] for k in ADDRESS}
    conn.execute("UPDATE users SET name=?, address=? WHERE id=?",
                 (_name(data.get("name")), json.dumps(address, ensure_ascii=False), user_id))


def view(user: sqlite3.Row) -> dict:
    return {"id": user["id"], "email": user["email"], "name": user["name"], "role": user["role"],
            "role_name": ROLES[user["role"]], "address": json.loads(user["address"] or "{}"),
            "confirmed": bool(user["email_confirmed_at"])}


# ---------------------------------------------------------------- admins

def admin_exists(conn: sqlite3.Connection) -> bool:
    """An admin who can log in. From then on the admin pages need a login."""
    return conn.execute("SELECT 1 FROM users WHERE role='admin' AND active=1 AND password IS NOT NULL"
                        " LIMIT 1").fetchone() is not None


def admin_list(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT u.*, COUNT(o.order_no) AS orders, COALESCE(SUM(o.total_cents), 0) AS spent,"
        " COALESCE(SUM(o.discount_cents), 0) AS saved FROM users u"
        " LEFT JOIN orders o ON o.user_id = u.id AND o.status IN ('paid', 'ready', 'picked_up')"
        " GROUP BY u.id ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'community' THEN 1 ELSE 2 END,"
        " u.name COLLATE NOCASE")
    return [{**view(u), "active": bool(u["active"]), "has_password": bool(u["password"]),
             "created_at": u["created_at"], "last_login_at": u["last_login_at"], "orders": u["orders"],
             "spent_cents": u["spent"], "saved_cents": u["saved"]} for u in rows]


def _keep_an_admin(conn: sqlite3.Connection, user: sqlite3.Row) -> None:
    """Without this, removing the last admin would open the admin pages to everyone."""
    if user["role"] == "admin" and user["active"] and user["password"] and not conn.execute(
            "SELECT 1 FROM users WHERE role='admin' AND active=1 AND password IS NOT NULL AND id<>?",
            (user["id"],)).fetchone():
        raise ShopError("Das ist der letzte Admin. Zuerst jemand anderen zum Admin machen.")


def _not_myself(user_id: int, me: int | None) -> None:
    """Nobody shuts themselves out by a wrong click; another admin can still do it."""
    if me is not None and user_id == me:
        raise ShopError("Das ist dein eigenes Konto: Du würdest dich aussperren. Das kann nur ein anderer Admin tun.")


def admin_update(conn: sqlite3.Connection, user_id: int, data: dict, by: str, me: int | None = None,
                 open_admin: bool = False) -> None:
    """me: the account of whoever does it. open_admin: the admin pages are still open without a login;
    then the first account that can log in as admin closes them, so it has to be one's own."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        user = get(conn, user_id)
        role = _role(data.get("role", user["role"]))
        active = bool(data.get("active", user["active"]))
        if role != "admin" or not active:
            _keep_an_admin(conn, user)
            if user["role"] == "admin":
                _not_myself(user_id, me)
        elif open_admin and user["password"] and user_id != me:
            raise ShopError("Damit bräuchte der Admin ab sofort eine Anmeldung, und du wärst ausgesperrt. Melde dich"
                            " zuerst im Shop mit diesem Konto an, dann geht es.")
        # the role is looked up on every request, so a change counts at once; locking ends all logins
        changed = role != user["role"] or active != bool(user["active"])
        conn.execute("UPDATE users SET role=?, active=?, session=session+? WHERE id=?",
                     (role, active, int(changed and not active), user_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if changed:
        log.info("Konto %s: Stufe %s, %s (durch %s)", user_id, role, "aktiv" if active else "gesperrt", by)


def admin_delete(conn: sqlite3.Connection, user_id: int, by: str, me: int | None = None) -> None:
    """Remove the account. Its orders stay (accounting) but no longer belong to anyone."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        user = get(conn, user_id)
        _keep_an_admin(conn, user)
        if user["role"] == "admin":
            _not_myself(user_id, me)
        conn.execute("UPDATE orders SET user_id=NULL WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log.info("Konto %s gelöscht (durch %s)", user_id, by)


# ---------------------------------------------------------------- benefits

def benefits(conn: sqlite3.Connection) -> dict[str, dict]:
    row = conn.execute("SELECT value FROM settings WHERE key='benefits'").fetchone()
    saved = json.loads(row["value"]) if row else {}
    return {role: {**NO_BENEFIT, **saved.get(role, {})} for role in ROLES}


def set_benefits(conn: sqlite3.Connection, data: dict) -> dict[str, dict]:
    clean = {}
    for role, label in ROLES.items():
        d = data.get(role) if isinstance(data, dict) else None
        try:
            b = {"discount_percent": round(float((d or {}).get("discount_percent") or 0), 1),
                 "free_prints": int((d or {}).get("free_prints") or 0),
                 "free_max_chf": round(float((d or {}).get("free_max_chf") or 0), 2)}
        except (TypeError, ValueError, AttributeError):
            raise ShopError(f"{label}: bitte Zahlen eingeben") from None
        if not (0 <= b["discount_percent"] <= 100 and 0 <= b["free_prints"] <= 1000 and 0 <= b["free_max_chf"] <= 10000):
            raise ShopError(f"{label}: Rabatt 0 bis 100 %, Gratisdrucke 0 bis 1000")
        b["free_min_size"], b["free_max_size"] = store.parse_range(
            (d or {}).get("free_min_size"), (d or {}).get("free_max_size"), label)
        clean[role] = b
    conn.execute("INSERT INTO settings(key, value) VALUES('benefits', ?)"
                 " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(clean),))
    return clean


def _month_start() -> str:
    """Start of this month (local time) as stored in the database (UTC)."""
    first = datetime.now().astimezone().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return first.astimezone(timezone.utc).isoformat(timespec="seconds")


def benefit_for(cfg: Config, conn: sqlite3.Connection, user: sqlite3.Row | None) -> dict | None:
    """What this person gets now, for store.quote; None = list prices."""
    if user is None:
        return None
    if user["role"] == "customer" and not user["email_confirmed_at"] and mailer.active(cfg):
        return None
    b = benefits(conn)[user["role"]]
    used = conn.execute("SELECT COALESCE(SUM(free_prints), 0) FROM orders WHERE user_id=? AND created_at>=?"
                        " AND status<>'cancelled'", (user["id"], _month_start())).fetchone()[0]
    if not b["discount_percent"] and not b["free_prints"]:
        return None
    return {**b, "free_left": max(0, b["free_prints"] - used), "name": ROLES[user["role"]]}


# ---------------------------------------------------------------- orders of an account

def orders(cfg: Config, conn: sqlite3.Connection, user_id: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM orders WHERE user_id=? AND status<>'cancelled'"
                        " ORDER BY created_at DESC LIMIT 200", (user_id,)).fetchall()
    pconn = print_db.connect(cfg.paths.db)
    try:
        return [store.order_view(cfg, conn, o, pconn) for o in rows]
    finally:
        pconn.close()


def claim(conn: sqlite3.Connection, user_id: int, order_no: str, token: str) -> None:
    """Attach an order placed without a login; the secret link proves whose it is."""
    order = store.find_order(conn, order_no, token=token or "-")
    if order["user_id"] not in (None, user_id):
        raise ShopError("Diese Bestellung gehört schon zu einem anderen Konto")
    conn.execute("UPDATE orders SET user_id=? WHERE order_no=? AND user_id IS NULL", (user_id, order_no))
