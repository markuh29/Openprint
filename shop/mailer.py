"""E-mails of the shop: an outbox in shop.sqlite, sent over SMTP by a background thread.

- Callers only queue a mail (a row in `mails`), so a slow or broken mail server never holds up an
  order. deliver() sends what is due and tries again later when the server cannot be reached.
- Without [email] host in config.toml nothing is sent (test mode): the mail is only recorded and can
  be read in the admin under «E-Mails».
- The password comes from the environment variable OPENPRINT_SMTP_PASSWORD, never from config.toml.
- Links always start with [email] shop_url, never with the address of the request: that one is chosen
  by the sender of the request, who could have password links point to their own server.
- Mails may hold secret links, so the text is deleted once a mail is sent.
"""
from __future__ import annotations

import logging
import os
import smtplib
import sqlite3
import ssl
import threading
import time
from datetime import date
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from autoprint import db as print_db
from autoprint.config import Config

from . import store

log = logging.getLogger("autoprint")
RETRY_MINUTES = (1, 5, 30, 120, 360, 720, 1440)      # then it counts as failed; the admin can try again
CLAIM_SECONDS = 600                                  # a mail left «sending» by a crash is sent again
KEEP_DAYS = 90
KINDS = {"confirm": "Adresse bestätigen", "password": "Passwort", "invite": "Einladung", "order": "Bestellbestätigung",
         "ready": "Abholbereit", "moved": "Abholtermin geändert"}
_wake = threading.Event()


# ---------------------------------------------------------------- settings

def _settings(cfg: Config) -> dict:
    s = cfg.raw.get("email", {})
    return {"host": str(s.get("host") or "").strip(), "port": int(s.get("port") or 587),
            "user": str(s.get("user") or "").strip(), "sender": str(s.get("sender") or "").strip(),
            "shop_url": str(s.get("shop_url") or "").strip().rstrip("/"),
            "password": os.environ.get("OPENPRINT_SMTP_PASSWORD", "")}


def status(cfg: Config) -> dict:
    """mode: test (nothing is sent) | smtp | incomplete (mails wait until the settings are complete)."""
    s = _settings(cfg)
    if not s["host"]:
        return {"mode": "test", "problem": None}
    missing = [text for ok, text in (
        (store.EMAIL.match(s["sender"]), "sender (Absender-Adresse)"),
        (s["shop_url"].startswith(("https://", "http://")), "shop_url (Adresse des Shops, mit https://)"),
        (not s["user"] or s["password"], "die Umgebungsvariable OPENPRINT_SMTP_PASSWORD")) if not ok]
    if missing:
        return {"mode": "incomplete", "problem": "Es fehlt: " + ", ".join(missing)}
    return {"mode": "smtp", "problem": None, "sender": s["sender"], "host": s["host"]}


def active(cfg: Config) -> bool:
    return status(cfg)["mode"] == "smtp"


def link(cfg: Config, path: str) -> str:
    base = _settings(cfg)["shop_url"] or f"http://127.0.0.1:{os.environ.get('PORT', '8600')}"
    return f"{base}/#/{path}"


# ---------------------------------------------------------------- outbox

def queue(cfg: Config, conn: sqlite3.Connection, kind: str, to: str, subject: str, body: str) -> None:
    mode = status(cfg)["mode"]
    body = f"{body.strip()}\n\nFreundliche Grüsse\n{store.settings(cfg, with_prices=False)['name']}\n"
    conn.execute("INSERT INTO mails(kind, to_addr, subject, body, status, created_at, next_try) VALUES(?,?,?,?,?,?,?)",
                 (kind, to, subject, body, "test" if mode == "test" else "waiting", print_db.now_iso(), time.time()))
    _wake.set()


def recent(conn: sqlite3.Connection, kind: str, to: str, minutes: int = 60) -> int:
    """Mails of this kind to this address lately, so nobody can flood someone's mailbox."""
    return conn.execute("SELECT COUNT(*) FROM mails WHERE kind=? AND to_addr=? AND next_try IS NOT NULL"
                        " AND julianday(created_at) > julianday('now', ?)",
                        (kind, to, f"-{int(minutes)} minutes")).fetchone()[0]


def send(cfg: Config, to: str, subject: str, body: str) -> None:
    """Send one mail now, always encrypted. Raises on any problem."""
    s = _settings(cfg)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = Address(store.settings(cfg, with_prices=False)["name"], addr_spec=s["sender"])
    msg["To"] = Address(addr_spec=to)                 # refuses anything but exactly one address
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=s["sender"].split("@")[1])
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    tls = ssl.create_default_context()
    if s["port"] == 465:
        smtp = smtplib.SMTP_SSL(s["host"], s["port"], timeout=20, context=tls)
    else:
        smtp = smtplib.SMTP(s["host"], s["port"], timeout=20)
    try:
        if s["port"] != 465:
            smtp.starttls(context=tls)
        if s["user"]:
            smtp.login(s["user"], s["password"])
        smtp.send_message(msg, s["sender"], [to])
    finally:
        smtp.close()                                 # no QUIT: a problem after sending must not send it twice


def _permanent(exc: Exception) -> bool:
    """Trying again would not help: the address or the mail itself is refused."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _ in exc.recipients.values())
    if isinstance(exc, smtplib.SMTPDataError):
        return exc.smtp_code >= 500
    return isinstance(exc, ValueError) and not isinstance(exc, OSError)


def explain(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "Der Mailserver lehnt Benutzer oder Passwort ab"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "Der Mailserver lehnt die Empfänger-Adresse ab"
    if isinstance(exc, ssl.SSLError):
        return f"Keine sichere Verbindung zum Mailserver ({exc.reason or exc})"
    if isinstance(exc, OSError) and not isinstance(exc, smtplib.SMTPException):
        return f"Mailserver nicht erreichbar ({exc})"
    return f"{type(exc).__name__}: {exc}"[:300]


def deliver(cfg: Config, conn: sqlite3.Connection, limit: int = 20) -> int:
    """Send the mails that are due; returns how many went out."""
    if not active(cfg):
        return 0
    now, sent = time.time(), 0
    conn.execute("UPDATE mails SET status='waiting' WHERE status='sending' AND next_try<?", (now - CLAIM_SECONDS,))
    rows = conn.execute("SELECT * FROM mails WHERE status='waiting' AND next_try<=? ORDER BY id LIMIT ?",
                        (now, limit)).fetchall()
    for m in rows:
        # claimed first, so two shop processes never send the same mail
        if not conn.execute("UPDATE mails SET status='sending', next_try=? WHERE id=? AND status='waiting'",
                            (time.time(), m["id"])).rowcount:
            continue
        try:
            send(cfg, m["to_addr"], m["subject"], m["body"])
        except Exception as exc:
            tries = m["tries"] + 1
            failed = _permanent(exc) or tries > len(RETRY_MINUTES)
            wait = 0 if failed else RETRY_MINUTES[tries - 1] * 60
            conn.execute("UPDATE mails SET status=?, tries=?, next_try=?, error=? WHERE id=?",
                         ("failed" if failed else "waiting", tries, time.time() + wait, explain(exc), m["id"]))
            log.warning("E-Mail %s (%s) nicht gesendet: %s", m["id"], m["kind"], explain(exc))
            if not _permanent(exc):
                break                                # the server has a problem: leave the others for later
        else:
            conn.execute("UPDATE mails SET status='sent', sent_at=?, tries=tries+1, error=NULL, body='' WHERE id=?",
                         (print_db.now_iso(), m["id"]))
            sent += 1
    conn.execute("DELETE FROM mails WHERE julianday(created_at) < julianday('now', ?)", (f"-{KEEP_DAYS} days",))
    return sent


def retry(cfg: Config, conn: sqlite3.Connection, mail_id: int) -> None:
    if not conn.execute("UPDATE mails SET status='waiting', tries=0, next_try=? WHERE id=?"
                        " AND status IN ('failed', 'waiting')", (time.time(), mail_id)).rowcount:
        raise store.ShopError("Diese E-Mail wartet nicht mehr")
    _wake.set()


def overview(cfg: Config, conn: sqlite3.Connection) -> dict:
    """For the admin. The text only of mails that were never meant to leave (test mode)."""
    rows = conn.execute("SELECT * FROM mails ORDER BY id DESC LIMIT 200").fetchall()
    return {**status(cfg), "mails": [
        {k: m[k] for k in ("id", "to_addr", "subject", "status", "error", "created_at", "sent_at")}
        | {"kind": KINDS.get(m["kind"], m["kind"]), "body": m["body"] if m["status"] == "test" else None}
        for m in rows]}


def start(load_config) -> None:
    """Background thread of the shop server."""
    def loop() -> None:
        while True:
            _wake.wait(30)
            _wake.clear()
            try:
                cfg = load_config()
                if active(cfg):
                    conn = store.connect(cfg)
                    try:
                        while deliver(cfg, conn):
                            pass
                    finally:
                        conn.close()
            except Exception:
                log.exception("E-Mail-Versand")
    threading.Thread(target=loop, name="mailer", daemon=True).start()


# ---------------------------------------------------------------- the mails

MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember")


def _money(cents: int, currency: str) -> str:
    return f"{currency} {cents / 100:.2f}"


def _when(order: dict) -> str | None:
    if not order["pickup_date"]:
        return None
    d = date.fromisoformat(order["pickup_date"])
    window = (order["pickup_window"] or "").replace("-", "–")
    return f"{store.WEEKDAY_DE[d.weekday()]}, {d.day}. {MONTHS[d.month - 1]} {d.year}" + (f", {window} Uhr" if window else "")


def confirm(cfg: Config, conn: sqlite3.Connection, user, token: str) -> None:
    queue(cfg, conn, "confirm", user["email"], "Bitte bestätige deine E-Mail-Adresse", f"""Hallo {user['name']}

Mit diesem Link bestätigst du die E-Mail-Adresse deines Kontos:
{link(cfg, f'bestaetigen/{token}')}

Du hast kein Konto erstellt? Dann ignoriere diese E-Mail.""")


def password(cfg: Config, conn: sqlite3.Connection, user, token: str, hours: int) -> None:
    queue(cfg, conn, "password", user["email"], "Neues Passwort setzen", f"""Hallo {user['name']}

Mit diesem Link setzt du ein neues Passwort. Er gilt {hours} Stunden und nur einmal:
{link(cfg, f'passwort/{token}')}

Du hast das nicht verlangt? Dann ignoriere diese E-Mail, dein Passwort bleibt gleich.""")


def invite(cfg: Config, conn: sqlite3.Connection, user, token: str, days: int) -> None:
    queue(cfg, conn, "invite", user["email"], "Dein Konto ist bereit", f"""Hallo {user['name']}

Wir haben ein Konto für dich angelegt. Mit diesem Link setzt du dein Passwort. Er gilt {days} Tage und nur einmal:
{link(cfg, f'passwort/{token}')}""")


def order(cfg: Config, conn: sqlite3.Connection, kind: str, order_no: str) -> None:
    """kind: order (paid) | ready | moved. A mail problem never stops an order: it is only logged."""
    try:
        o = store.order_view(cfg, conn, store.get_order(conn, order_no))
        when, cur = _when(o), o["currency"]
        text = [f"Hallo {o['customer']['name']}", ""]
        if kind == "order":
            subject = f"Deine Bestellung {order_no}"
            text += [f"Vielen Dank für deine Bestellung {order_no}.", ""]
            text += [f"{l['copies']} × {l['width_mm'] / 10:g} × {l['height_mm'] / 10:g} cm, {l['paper_name']}: "
                     f"{_money(l['copies'] * l['unit_cents'], cur)}" for l in o["lines"]]
            if o["discount_cents"]:
                text.append(f"Vorteile: −{_money(o['discount_cents'], cur)}")
            if o["shipping_cents"]:
                text.append(f"{o['shipping_name']}: {_money(o['shipping_cents'], cur)}")
            vat = f" (inkl. {o['vat_percent']:g} % MWST)" if o["vat_percent"] else ""
            text += [f"Total: {_money(o['total_cents'], cur)}{vat}", "",
                     f"Abholtermin: {when or 'folgt, wir melden uns per E-Mail'}", o["pickup_info"],
                     "Du bekommst eine E-Mail, sobald alles abholbereit ist."]
        elif kind == "ready":
            subject = f"Abholbereit: Bestellung {order_no}"
            text += [f"Deine Bestellung {order_no} ist abholbereit.", "",
                     f"Abholtermin: {when or 'folgt, wir melden uns per E-Mail'}", o["pickup_info"]]
        else:
            subject = f"Neuer Abholtermin: Bestellung {order_no}"
            text += [f"Neuer Abholtermin für deine Bestellung {order_no}: {when}" if when else
                     f"Der Abholtermin deiner Bestellung {order_no} ist wieder offen. Wir melden uns mit einem neuen.",
                     o["pickup_info"], "", "Passt dir das nicht? Dann antworte auf diese E-Mail."]
        text += ["", "Stand deiner Bestellung:", link(cfg, f"bestellung/{order_no}/{o['token']}")]
        queue(cfg, conn, kind, o["customer"]["email"], subject, "\n".join(text))
    except Exception:
        log.exception("E-Mail zu Bestellung %s", order_no)
