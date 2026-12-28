"""Interface for the printer PC: python -m autoprint ui

Three pages:
- /          overview: what the scheduler does, the paper stock, plus the manual steps of the
             command line (paper change, stock, release, mark printed, run, preview).
- /einlesen  import: photos from a stick, a card or another device become prints (ingest.py).
- /station   «Druckstation»: prints of events released online (manual.py). Shows what to load and
             exactly what will be printed, and prints only after someone confirms it here.

Standard library only, so the printer PC needs nothing beyond requirements.txt.

Access: with a password (python -m autoprint ui-password) everyone must log in, and the interface
may be opened from other devices (--host 0.0.0.0). Without a password it answers only on the
printer PC itself (127.0.0.1).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import cli, db, ingest, manual, planner, runner, stock
from .config import load

log = logging.getLogger("autoprint")
ROOT = Path(__file__).resolve().parents[1]
PAGE = Path(__file__).with_name("ui.html")
STATION_PAGE = Path(__file__).with_name("station.html")
INGEST_PAGE = Path(__file__).with_name("einlesen.html")
LOGO = ROOT / "shop" / "static" / "logo-mark.png"
SMALL_CSS = Path(__file__).with_name("klein.css")
LAGER_JS = ROOT / "shop" / "static" / "lager.js"    # the stock panel, shared with the admin
CROP_JS = ROOT / "shop" / "static" / "crop.js"      # crop editor, shared with the events page
# The scheduler runs every 15 minutes; much longer without a run means it is not running.
SCHEDULER_LATE_MINUTES = 40
LOG_LINES = 300
SESSION_HOURS = 12
COOKIE = "openprint_session"


class UiError(ValueError):
    pass


# ---------------------------------------------------------------- password and sessions

PBKDF2_ROUNDS = 240_000


def set_password(cfg, password: str) -> None:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    path = cfg.paths.ui_password
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}\n", encoding="ascii")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log.info("Passwort der Oberfläche gesetzt")


def check_password(cfg, password: str) -> bool:
    try:
        _, rounds, salt, digest = cfg.paths.ui_password.read_text(encoding="ascii").strip().split("$")
        test = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), bytes.fromhex(salt), int(rounds))
    except (OSError, ValueError):
        return False
    return hmac.compare_digest(test.hex(), digest)


def is_local(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%")[0]).is_loopback
    except ValueError:
        return False


class Sessions:
    """Logged-in browsers (in memory: a restart of the interface logs everyone out)."""

    def __init__(self):
        self.mu = threading.Lock()
        self.tokens: dict[str, float] = {}
        self.failures: dict[str, tuple[int, float]] = {}

    def create(self) -> str:
        token = secrets.token_urlsafe(32)
        with self.mu:
            self.tokens[token] = time.time() + SESSION_HOURS * 3600
        return token

    def valid(self, token: str | None) -> bool:
        now = time.time()
        with self.mu:
            for t in [t for t, until in self.tokens.items() if until < now]:
                del self.tokens[t]
            if token and token in self.tokens:
                self.tokens[token] = now + SESSION_HOURS * 3600      # stays logged in while in use
                return True
        return False

    def end(self, token: str | None) -> None:
        with self.mu:
            self.tokens.pop(token or "", None)

    def blocked(self, ip: str) -> float:
        """Seconds this address must still wait after too many wrong passwords."""
        with self.mu:
            n, until = self.failures.get(ip, (0, 0.0))
        return max(0.0, until - time.time()) if n >= 5 else 0.0

    def failed(self, ip: str) -> None:
        with self.mu:
            n, _ = self.failures.get(ip, (0, 0.0))
            self.failures[ip] = (n + 1, time.time() + 60)

    def succeeded(self, ip: str) -> None:
        with self.mu:
            self.failures.pop(ip, None)


# ---------------------------------------------------------------- jobs (run, print now, preview, station)

class Job:
    """One command line call in its own process, so it takes the same lock as the scheduler and a
    crash cannot take the interface down. One at a time."""

    KINDS = {"run": ["run"], "force": ["run", "--force"], "preview": ["preview"]}
    LABELS = {"run": "Lauf starten", "force": "Jetzt drucken", "preview": "Vorschau bauen"}

    def __init__(self):
        self.mu = threading.Lock()
        self.kind: str | None = None
        self.label: str | None = None
        self.ref: str | None = None          # station entry id, so its page shows the result
        self.started: str | None = None
        self.ended: str | None = None
        self.code: int | None = None
        self.output = ""
        self.proc: subprocess.Popen | None = None

    def running(self) -> bool:
        return self.proc is not None and self.code is None

    def start(self, config_path: Path, kind: str, args: list[str] | None = None, label: str | None = None,
              ref: str | None = None) -> None:
        if args is None:
            if kind not in self.KINDS:
                raise UiError("Unbekannte Aktion")
            args, label = self.KINDS[kind], self.LABELS[kind]
        with self.mu:
            if self.running():
                raise UiError(f"«{self.label}» läuft noch")
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows: no console window pops up
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "autoprint", "--config", str(config_path), *args],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags)
            self.kind, self.label, self.ref, self.code, self.output = kind, label, ref, None, ""
            self.started, self.ended = db.now_iso(), None
        log.info("Druck-PC-Oberfläche: «%s» gestartet", label)
        threading.Thread(target=self._collect, args=(self.proc,), daemon=True).start()

    def _collect(self, proc: subprocess.Popen) -> None:
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace")
            with self.mu:
                self.output = (self.output + line)[-20000:]
        code = proc.wait()
        with self.mu:
            self.code, self.ended = code, db.now_iso()

    def state(self) -> dict:
        with self.mu:
            return {"kind": self.kind, "label": self.label, "ref": self.ref, "running": self.running(),
                    "started": self.started, "ended": self.ended, "code": self.code, "output": self.output}


# ---------------------------------------------------------------- data for the overview

def _lock_active(cfg) -> bool:
    path = cfg.paths.lockfile
    return path.is_file() and not runner._lock_is_stale(path)


def _file_ok(path: str | None) -> bool:
    return bool(path) and Path(path).is_file()


def status(cfg, conn) -> dict:
    now = datetime.now(timezone.utc)
    paper = planner.loaded_paper(cfg, conn)
    counts: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT status, paper_id, COUNT(*) n FROM items GROUP BY status, paper_id"):
        counts.setdefault(r["paper_id"], {})[r["status"]] = r["n"]
    held = [dict(r) for r in conn.execute(
        "SELECT item_id, order_id, batch_id, paper_id, width_mm, height_mm, due, note FROM items"
        " WHERE status='held' ORDER BY batch_id, item_id")]
    batches = []
    for b in conn.execute("SELECT batch_id, paper_id, status, reason, length_mm, efficiency, created_at, sent_at,"
                          " error, pdf_path, preview_path FROM batches ORDER BY created_at DESC LIMIT 12"):
        n = conn.execute("SELECT COUNT(*) FROM items WHERE batch_id=?", (b["batch_id"],)).fetchone()[0]
        batches.append({**{k: b[k] for k in b.keys() if not k.endswith("_path")}, "items": n,
                        "pdf": _file_ok(b["pdf_path"]), "preview": _file_ok(b["preview_path"])})
    last_tick = db.get_meta(conn, "last_tick_at")
    late = (not last_tick or (now - db.parse_iso(last_tick)).total_seconds() > SCHEDULER_LATE_MINUTES * 60)
    next_run = planner.next_run_at(cfg, conn)
    t = cfg.triggers
    return {
        "now": now.isoformat(timespec="seconds"),
        "printer": {"id": cfg.model.id, "name": cfg.model.name} if cfg.model else None,
        "backend": cfg.printer.backend,
        "loaded_paper": paper,
        "paper_names": {p.id: p.name for p in cfg.papers.values()},
        "papers": [{"id": p.id, "name": p.name, "roll_width_mm": p.roll_width_mm}
                   for p in cfg.papers.values() if p.roll],          # what can be loaded as a roll
        "counts": counts,
        "held": held,
        "batches": batches,
        "last_print_at": db.get_meta(conn, "last_print_at"),
        "last_tick_at": last_tick,
        "last_run_message": db.get_meta(conn, "last_run_message"),
        "scheduler_late": late,
        "lock_active": _lock_active(cfg),
        "print_planned_at": db.get_meta(conn, "print_planned_at"),
        "next_check": planner.next_check(cfg, now).isoformat(timespec="seconds"),
        "next_run_at": next_run.isoformat(timespec="seconds") if next_run else None,
        "requests": {
            "print_now": runner.pending_request(cfg),
            "orders": runner.pending_order_requests(cfg),
            "dates": runner.pending_date_requests(cfg),
            "reprints": sum(len(r.get("item_ids", [])) for r in runner.pending_reprints(cfg)),
        },
        "paper_change": [{"paper_id": c["paper_id"], "due": c["due"]} for c in planner.paper_change_needed(cfg, conn)],
        "triggers": {"print_interval_days": t.print_interval_days, "check_times": t.check_times,
                     "final_check_minutes": t.final_check_minutes, "due_margin_days": t.due_margin_days,
                     "maintenance": t.maintenance, "from_admin": bool(cfg.trigger_overrides)},
        "latest_preview": latest_preview(cfg),
        "station_waiting": manual.waiting_count(cfg),
        "stock": stock.overview(cfg, conn),
    }


def latest_preview(cfg, prefix: str = "vorschau_") -> dict | None:
    """The newest trial layout (render.build writes batches/<name>/<name>.pdf and <name>_preview.png)."""
    folder = cfg.paths.batches
    if not folder.is_dir():
        return None
    pngs = sorted(folder.glob(f"{prefix}*/*_preview.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not pngs:
        return None
    png = pngs[0]
    name = png.parent.name
    pdf = png.parent / f"{name}.pdf"
    return {"name": name, "png": f"/vorschau/{quote(name)}/{quote(png.name)}",
            "pdf": f"/vorschau/{quote(name)}/{quote(pdf.name)}" if pdf.is_file() else None,
            "at": datetime.fromtimestamp(png.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")}


def log_tail(cfg, lines: int = LOG_LINES) -> list[str]:
    path = cfg.paths.log
    if not path.is_file():
        return []
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 200_000))
        text = f.read().decode("utf-8", errors="replace")
    return text.splitlines()[-lines:]


# ---------------------------------------------------------------- actions

def set_paper(cfg, conn, paper: str, roll_m=None, new_roll: bool = False, chf=None, keep_old: bool = False) -> str:
    """Roll change. roll_m: remaining length of the roll put in (from the printer's display or new)."""
    if paper not in cfg.papers or not cfg.papers[paper].roll:
        raise UiError("Unbekanntes Rollenpapier")
    extra = ""
    if new_roll and (roll_m in (None, "") or chf in (None, "")):
        raise UiError("Neue Rolle: bitte Länge und Einkaufspreis angeben (CHF ohne MWST)")
    if roll_m not in (None, ""):
        try:
            extra = " · " + stock.set_roll(cfg, conn, paper, float(roll_m) * 1000, "Druck-PC", new_roll=new_roll,
                                             chf=chf if new_roll else None, keep_old=keep_old)
        except (stock.StockError, ValueError) as exc:
            raise UiError(str(exc)) from None
    db.set_meta(conn, "loaded_paper", paper)
    log.info("Druck-PC-Oberfläche: eingelegtes Papier %s", paper)
    stock.publish(cfg, conn)
    return f"Eingelegtes Papier: {cfg.papers[paper].name}{extra}"


def change_stock(cfg, conn, body: dict) -> dict:
    try:
        msg = stock.apply(cfg, conn, {**body, "mm": float(body["m"]) * 1000 if body.get("m") not in (None, "") else None,
                                      "by": "Druck-PC"})
    except (stock.StockError, ValueError, KeyError) as exc:
        raise UiError(str(exc)) from None
    stock.publish(cfg, conn)
    return {"ok": True, "message": msg, "stock": stock.overview(cfg, conn)}


def release(cfg, conn, ident: str) -> str:
    n = cli.release_held(conn, ident)
    if not n:
        raise UiError("Nichts zurückgestellt unter dieser Nummer")
    log.info("Druck-PC-Oberfläche: %s freigegeben (%d Drucke)", ident, n)
    return f"{n} Druck(e) wieder in der Warteschlange."


def mark_printed(cfg, conn, batch_id: str) -> str:
    row = conn.execute("SELECT status FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
    if not row:
        raise UiError("Batch nicht gefunden")
    if row["status"] != "unknown":
        raise UiError("Nur Batches mit unklarem Status können bestätigt werden")
    runner.mark_printed(conn, batch_id)
    log.info("Druck-PC-Oberfläche: Batch %s als gedruckt bestätigt", batch_id)
    return f"Batch {batch_id} als gedruckt markiert."


# ---------------------------------------------------------------- HTTP

SAFE_NAME = re.compile(r"^vorschau_[\w\-]+$")
SAFE_FILE = re.compile(r"^vorschau_[\w\-]+(_preview\.png|\.pdf)$")
OPEN_PATHS = {"/login", "/logo.png", "/api/login"}

LOGIN_PAGE = """<!DOCTYPE html>
<html lang="de-CH"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Anmelden · Druck-PC</title><link rel="icon" href="/logo.png">
<style>
body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #faf8f4; color: #1c1c1a;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
form { background: #fff; border: 1px solid #e4e1da; border-radius: 12px; padding: 28px; width: min(340px, 90vw); }
h1 { font-family: "Iowan Old Style", Palatino, Georgia, serif; font-weight: 500; display: flex; gap: 10px; align-items: center; margin: 0 0 18px; }
img { width: 48px; height: 40px; }
input, button { width: 100%; font: inherit; padding: 10px 12px; border-radius: 8px; box-sizing: border-box; }
input { border: 1px solid #e4e1da; margin: 6px 0 14px; }
button { border: 0; background: #2f4a3f; color: #fff; font-weight: 600; border-radius: 999px; cursor: pointer; }
p { color: #b3261e; font-size: 14px; min-height: 1.4em; margin: 10px 0 0; }
label { font-size: 13px; color: #6d6b66; }
</style></head><body>
<form id="f"><h1><img src="/logo.png" alt="" onerror="this.remove()">Druck-PC</h1>
<label>Passwort<input type="password" id="pw" autocomplete="current-password" autofocus required></label>
<button>Anmelden</button><p id="msg"></p></form>
<script>
document.getElementById("f").onsubmit = async (e) => {
  e.preventDefault();
  const res = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password: document.getElementById("pw").value }) });
  const d = await res.json().catch(() => ({}));
  if (res.ok) { const n = new URLSearchParams(location.search).get("next") || "/"; location.href = n.startsWith("/") && !n.startsWith("//") ? n : "/"; }
  else document.getElementById("msg").textContent = d.error || "Anmelden fehlgeschlagen";
};
</script></body></html>"""

NO_PASSWORD_PAGE = """<!DOCTYPE html><html lang="de-CH"><head><meta charset="utf-8"><title>Druck-PC</title></head>
<body style="font-family:system-ui,sans-serif;max-width:560px;margin:60px auto;line-height:1.5">
<h1>Kein Zugriff</h1><p>Für die Oberfläche ist noch kein Passwort gesetzt. Ohne Passwort geht sie nur am
Druck-PC selbst. Am Druck-PC: <code>python -m autoprint ui-password</code></p></body></html>"""


class Handler(BaseHTTPRequestHandler):
    config_path: Path
    job: Job
    sessions: Sessions

    def log_message(self, fmt, *args):     # no access log in the console
        pass

    # helpers
    def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, code: int = 200, headers: dict | None = None) -> None:
        self._send(code, json.dumps(data, default=str).encode("utf-8"), "application/json; charset=utf-8", headers)

    def _html(self, text: str, code: int = 200) -> None:
        self._send(code, text.encode("utf-8"), "text/html; charset=utf-8")

    def _file(self, path: Path, ctype: str) -> None:
        if not path.is_file():
            return self._json({"error": "Datei nicht gefunden"}, 404)
        self._send(200, path.read_bytes(), ctype)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            raise UiError("Anfrage zu gross")
        try:
            data = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            raise UiError("Ungültige Anfrage") from None
        if not isinstance(data, dict):
            raise UiError("Ungültige Anfrage")
        return data

    def _same_origin(self) -> bool:
        """Refuse changes sent by other web pages."""
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host")

    def _token(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        return cookie[COOKIE].value if COOKIE in cookie else None

    def _cfg(self):
        return load(self.config_path)          # re-read: changes from the admin show at once

    def _with_db(self, fn):
        cfg = self._cfg()
        conn = db.connect(cfg.paths.db)
        try:
            return fn(cfg, conn)
        finally:
            conn.close()

    def _allowed(self, path: str) -> bool:
        """Login gate. Sends the refusal itself and returns False."""
        if path in OPEN_PATHS:
            return True
        cfg = self._cfg()
        if not cfg.paths.ui_password.is_file():
            if is_local(self.client_address[0]):
                return True
            if path.startswith("/api/"):
                self._json({"error": "Kein Passwort gesetzt: nur am Druck-PC selbst erreichbar"}, 403)
            else:
                self._html(NO_PASSWORD_PAGE, 403)
            return False
        if self.sessions.valid(self._token()):
            return True
        if path.startswith("/api/") or self.command != "GET":
            self._json({"error": "Bitte anmelden", "login": True}, 401)
        else:
            self._send(303, b"", "text/plain", {"Location": "/login?next=" + quote(self.path)})
        return False

    def _route(self):
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        return url, parts

    # GET
    def do_GET(self):
        url, parts = self._route()
        if not self._allowed(url.path):
            return
        try:
            if not parts:
                return self._file(PAGE, "text/html; charset=utf-8")
            if parts == ["station"]:
                return self._file(STATION_PAGE, "text/html; charset=utf-8")
            if parts == ["einlesen"]:
                return self._file(INGEST_PAGE, "text/html; charset=utf-8")
            if parts == ["api", "einlesen"]:
                cfg = self._cfg()
                return self._json({**ingest.options(cfg), "files": ingest.files(cfg), "waiting": ingest.waiting(cfg),
                                   "job": self.job.state(), "auth": self._auth_state()})
            if len(parts) == 2 and parts[0] == "einlesen-thumb":
                px = ingest.LARGE_PX if "gross" in parse_qs(url.query) else ingest.THUMB_PX
                return self._file(ingest.thumb(self._cfg(), parts[1], px), "image/jpeg")
            if parts == ["crop.js"]:
                return self._file(CROP_JS, "text/javascript; charset=utf-8")
            if parts == ["lager.js"]:
                return self._file(LAGER_JS, "text/javascript; charset=utf-8")
            if parts == ["klein.css"]:                      # small screens, shared by the three pages
                return self._file(SMALL_CSS, "text/css; charset=utf-8")
            if parts == ["login"]:
                return self._html(LOGIN_PAGE)
            if parts == ["logo.png"]:
                return self._file(LOGO, "image/png")
            if parts == ["api", "status"]:
                return self._json({**self._with_db(status), "job": self.job.state(), "auth": self._auth_state()})
            if parts == ["api", "plan"]:
                return self._json({"lines": self._with_db(lambda c, conn: cli.next_run_lines(c, conn))})
            if parts == ["api", "log"]:
                n = int(parse_qs(url.query).get("n", [LOG_LINES])[0])
                return self._json({"lines": log_tail(self._cfg(), max(10, min(n, 2000)))})
            if parts == ["api", "job"]:
                return self._json(self.job.state())
            if len(parts) == 3 and parts[0] == "batch" and parts[2] in ("pdf", "preview"):
                return self._batch_file(parts[1], parts[2])
            if len(parts) == 3 and parts[0] == "vorschau" and SAFE_NAME.match(parts[1]) \
                    and SAFE_FILE.match(parts[2]) and parts[2].startswith(parts[1]):
                kind = "application/pdf" if parts[2].endswith(".pdf") else "image/png"
                return self._file(self._cfg().paths.batches / parts[1] / parts[2], kind)
            if parts == ["api", "station"]:
                return self._json(self._station())
            if parts == ["api", "stock"]:
                return self._json(self._with_db(stock.overview))
            if len(parts) == 3 and parts[0] == "station-thumb":
                if parts[1] == manual.SHOP_JOB:
                    path = self._with_db(lambda c, conn: manual.shop_thumb(c, conn, parts[2]))
                    return self._file(path, "image/jpeg")
                return self._file(manual.thumb_path(self._cfg(), parts[1], parts[2]), "image/jpeg")
            return self._json({"error": "Nicht gefunden"}, 404)
        except (UiError, manual.ManualError, ingest.IngestError) as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:     # noqa: BLE001 - show it on the page, keep serving
            log.exception("Druck-PC-Oberfläche")
            return self._json({"error": str(exc)}, 500)

    def _auth_state(self) -> dict:
        return {"password": self._cfg().paths.ui_password.is_file(), "local": is_local(self.client_address[0])}

    def _station(self) -> dict:
        def build(cfg, conn):
            data = manual.station_view(cfg, conn)
            data["stock"] = stock.overview(cfg, conn)
            data["papers"] = [{"id": p.id, "name": p.name, "roll_width_mm": p.roll_width_mm} for p in cfg.papers.values()]
            data["auth"] = self._auth_state()
            return data
        data = self._with_db(build)
        data["job"] = self.job.state()
        return data

    def _batch_file(self, batch_id: str, which: str):
        def find(cfg, conn):
            return conn.execute("SELECT pdf_path, preview_path FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        row = self._with_db(find)
        if not row:
            return self._json({"error": "Batch nicht gefunden"}, 404)
        if which == "pdf":
            return self._file(Path(row["pdf_path"] or ""), "application/pdf")
        return self._file(Path(row["preview_path"] or ""), "image/png")

    # POST / PUT / DELETE
    def _change(self, handler):
        url, parts = self._route()
        if not self._same_origin():
            return self._json({"error": "Nicht erlaubt"}, HTTPStatus.FORBIDDEN)
        if not self._allowed(url.path):
            return
        try:
            return handler(url, parts)
        except (UiError, manual.ManualError, ingest.IngestError) as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:     # noqa: BLE001
            log.exception("Druck-PC-Oberfläche")
            return self._json({"error": str(exc)}, 500)

    def do_POST(self):
        self._change(self._post)

    def do_PUT(self):
        self._change(self._put)

    def do_DELETE(self):
        self._change(self._delete)

    def _post(self, url, parts):
        body = self._body()
        if parts == ["api", "login"]:
            return self._login(body)
        if parts == ["api", "logout"]:
            self.sessions.end(self._token())
            return self._json({"ok": True}, headers={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if parts == ["api", "paper"]:
            msg = self._with_db(lambda c, conn: set_paper(c, conn, str(body.get("paper", "")), body.get("roll_m"),
                                                          bool(body.get("new_roll")), body.get("chf"), bool(body.get("keep_old"))))
        elif parts == ["api", "stock"]:
            return self._json(self._with_db(lambda c, conn: change_stock(c, conn, body)))
        elif parts == ["api", "release"]:
            msg = self._with_db(lambda c, conn: release(c, conn, str(body.get("id", ""))))
        elif parts == ["api", "mark-printed"]:
            msg = self._with_db(lambda c, conn: mark_printed(c, conn, str(body.get("batch_id", ""))))
        elif parts == ["api", "einlesen"]:
            names = body.get("names") if isinstance(body.get("names"), list) else []
            return self._json(self._with_db(lambda c, conn: ingest.enqueue(c, conn, names, body)))
        elif parts == ["api", "einlesen", "entfernen"]:
            names = body.get("names") if isinstance(body.get("names"), list) else []
            msg = f"{ingest.remove(self._cfg(), names)} Foto(s) gelöscht"
        elif parts == ["api", "job"]:
            self.job.start(self.config_path, str(body.get("kind", "")))
            return self._json({"ok": True, "job": self.job.state()})
        elif len(parts) == 4 and parts[:2] == ["api", "station"]:
            msg = self._station_action(parts[2], parts[3], body)
        else:
            return self._json({"error": "Nicht gefunden"}, 404)
        return self._json({"ok": True, "message": msg})

    def _station_action(self, entry_id: str, action: str, body: dict) -> str:
        if not manual.ENTRY_ID.match(entry_id):
            raise UiError("Unbekannter Auftrag")
        if action == "confirm":
            e = self._with_db(lambda c, conn: manual.confirm(c, conn, entry_id, str(body.get("by") or "")))
            try:
                self.job.start(self.config_path, "station", ["print-station", entry_id],
                               f"Druckstation: {e['job_name']} ({e['page']['label']})", ref=entry_id)
            except UiError:
                manual.unconfirm(self._cfg(), entry_id)       # something else runs: stays waiting
                raise
            return "Wird gedruckt"
        if action in ("first", "later", "cancel", "retry", "done"):
            return self._with_db(lambda c, conn: manual.station_action(c, conn, entry_id, action))
        raise UiError("Unbekannte Aktion")

    def _login(self, body: dict):
        cfg = self._cfg()
        ip = self.client_address[0]
        wait = self.sessions.blocked(ip)
        if wait:
            return self._json({"error": f"Zu viele Versuche. Bitte {wait:.0f} Sekunden warten."}, 429)
        if not cfg.paths.ui_password.is_file():
            return self._json({"error": "Kein Passwort gesetzt (python -m autoprint ui-password)"}, 400)
        if not check_password(cfg, str(body.get("password", ""))):
            self.sessions.failed(ip)
            log.warning("Druck-PC-Oberfläche: falsches Passwort von %s", ip)
            time.sleep(1)
            return self._json({"error": "Falsches Passwort"}, 401)
        self.sessions.succeeded(ip)
        token = self.sessions.create()
        log.info("Druck-PC-Oberfläche: Anmeldung von %s", ip)
        return self._json({"ok": True}, headers={
            "Set-Cookie": f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_HOURS * 3600}"})

    def _put(self, url, parts):
        if parts == ["api", "einlesen"]:                 # one photo as the plain request body
            name = parse_qs(url.query).get("name", [""])[0]
            length = int(self.headers.get("Content-Length") or 0)
            return self._json({"name": ingest.save_upload(self._cfg(), name, self.rfile, length)})
        return self._json({"error": "Nicht gefunden"}, 404)

    def _delete(self, url, parts):
        return self._json({"error": "Nicht gefunden"}, 404)


def make_server(config_path: Path, host: str = "127.0.0.1", port: int = 8700) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"config_path": Path(config_path).resolve(), "job": Job(),
                                                "sessions": Sessions()})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(config_path: Path, host: str, port: int, open_browser: bool) -> int:
    try:
        server = make_server(config_path, host, port)
    except OSError as exc:
        url = f"http://127.0.0.1:{port}/"
        print(f"Port {port} ist belegt ({exc}). Läuft die Oberfläche schon? Dann: {url}")
        if open_browser:
            webbrowser.open(url)
        return 1
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/"
    print(f"Druck-PC-Oberfläche: {url}  (beenden mit Ctrl+C)")
    if not is_local(host) and host != "localhost":
        if load(config_path).paths.ui_password.is_file():
            print("Im Netzwerk erreichbar: Anmeldung mit dem Passwort nötig.")
        else:
            print("Im Netzwerk erreichbar, aber ohne Passwort: andere Geräte werden abgewiesen."
                  " Passwort setzen: python -m autoprint ui-password")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
