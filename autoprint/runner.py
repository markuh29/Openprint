"""One scheduled run: recover, take in orders, decide, build, print.

Safe to start every few minutes (Windows Task Scheduler, cron, systemd timer).
A lock file keeps two runs from overlapping. A batch is never sent twice on its own:
if a run dies while sending, the batch becomes 'unknown' and its items wait for a human.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import backends, costs, db, intake, planner, render, stock
from .config import Config

log = logging.getLogger("autoprint")
STALE_LOCK_SECONDS = 6 * 3600


class Locked(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    """Is this process still running? (The lock file is local, so the pid is one of this machine.)"""
    if pid <= 0:
        return False
    if os.name == "nt":            # os.kill would end the process on Windows: ask instead
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return code.value == 259                                # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_is_stale(path: Path) -> bool:
    """Left behind by a run that ended without cleaning up (crash, power cut, killed process)."""
    try:
        if time.time() - path.stat().st_mtime >= STALE_LOCK_SECONDS:
            return True
        pid = int(path.read_text(encoding="ascii").strip() or 0)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False               # just being written: treat as busy
    return not _pid_alive(pid)


@contextmanager
def lock(cfg: Config):
    path = cfg.paths.lockfile
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if not _lock_is_stale(path):
            raise Locked(f"Ein anderer Lauf ist aktiv ({path})") from None
        log.warning("Alte Sperrdatei entfernt: %s", path)
        path.unlink(missing_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


def recover(conn: sqlite3.Connection) -> None:
    for b in conn.execute("SELECT batch_id, status FROM batches WHERE status IN ('building','built','sending')"):
        conn.execute("BEGIN")
        if b["status"] == "sending":
            conn.execute("UPDATE batches SET status='unknown', error='Abbruch während dem Senden' WHERE batch_id=?",
                         (b["batch_id"],))
            conn.execute("UPDATE items SET status='held', note='Batch-Status unklar: prüfen, ob gedruckt'"
                         " WHERE batch_id=? AND status='batched'", (b["batch_id"],))
            log.error("Batch %s: Abbruch während dem Senden. Bitte prüfen (mark-printed oder release).",
                      b["batch_id"])
        else:
            conn.execute("UPDATE batches SET status='discarded' WHERE batch_id=?", (b["batch_id"],))
            conn.execute("UPDATE items SET status='queued', batch_id=NULL WHERE batch_id=? AND status='batched'",
                         (b["batch_id"],))
            log.warning("Batch %s war nicht fertig und wurde verworfen.", b["batch_id"])
        conn.execute("COMMIT")


def new_batch_id(conn: sqlite3.Connection, paper_id: str, suffix: str = "") -> str:
    """A new batch id: time and paper, plus suffix (e.g. «_duesenpflege»); -2, -3 … if taken."""
    base = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{paper_id}"
    batch_id, n = base + suffix, 1
    while conn.execute("SELECT 1 FROM batches WHERE batch_id=?", (batch_id,)).fetchone():
        n += 1
        batch_id = f"{base}-{n}{suffix}"
    return batch_id


# ---------------------------------------------------------------- manual print request
# The admin (shop or Cloudflare Worker) cannot reach the printer PC directly, so it drops a small
# file into the shared folder; the next run prints the batch for the loaded paper whatever the
# efficiency. A request older than REQUEST_MAX_AGE_HOURS (printer PC was off) is dropped.

REQUEST_FILE = "jetzt_drucken.json"
REQUEST_MAX_AGE_HOURS = 24


def request_print(cfg: Config, by: str = "admin") -> dict:
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    data = {"requested_at": db.now_iso(), "by": str(by)[:80]}
    tmp = cfg.paths.control / (REQUEST_FILE + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, cfg.paths.control / REQUEST_FILE)
    return data


def pending_request(cfg: Config) -> dict | None:
    path = cfg.paths.control / REQUEST_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = (datetime.now(timezone.utc) - db.parse_iso(data["requested_at"])).total_seconds() / 3600
    except (ValueError, KeyError, TypeError):
        data, age = {"requested_at": None}, 0.0       # unreadable: treat as a fresh request
    if age > REQUEST_MAX_AGE_HOURS:
        log.warning("Druckanforderung vom %s ist älter als %d Stunden und wird ignoriert.",
                    data["requested_at"], REQUEST_MAX_AGE_HOURS)
        clear_request(cfg)
        return None
    return data


def clear_request(cfg: Config) -> None:
    (cfg.paths.control / REQUEST_FILE).unlink(missing_ok=True)


# ---------------------------------------------------------------- «print this order now»

ORDER_REQUEST_PREFIX = "bestellung_"
ORDER_REQUEST_MAX_DAYS = 14


def _order_request_path(cfg: Config, order_id: str):
    safe = "".join(ch for ch in str(order_id) if ch.isalnum() or ch in "-_")
    return cfg.paths.control / f"{ORDER_REQUEST_PREFIX}{safe}.json"


def request_order_print(cfg: Config, order_id: str, by: str = "admin") -> dict:
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    data = {"order_id": str(order_id), "requested_at": db.now_iso(), "by": str(by)[:80]}
    path = _order_request_path(cfg, order_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
    return data


def pending_order_requests(cfg: Config) -> list[str]:
    out = []
    if not cfg.paths.control.is_dir():
        return out
    for path in sorted(cfg.paths.control.glob(f"{ORDER_REQUEST_PREFIX}*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            age = (datetime.now(timezone.utc) - db.parse_iso(data["requested_at"])).total_seconds() / 86400
        except (ValueError, KeyError, TypeError, OSError):
            continue
        if age > ORDER_REQUEST_MAX_DAYS:
            log.warning("«Sofort drucken» für %s ist älter als %d Tage und wird gelöscht.",
                        data["order_id"], ORDER_REQUEST_MAX_DAYS)
            path.unlink(missing_ok=True)
            continue
        out.append(data["order_id"])
    return out


def clear_order_request(cfg: Config, order_id: str) -> None:
    _order_request_path(cfg, order_id).unlink(missing_ok=True)


def _clear_done_orders(cfg: Config, conn: sqlite3.Connection, orders: list[str]) -> list[str]:
    """An order request is done when the order's prints are all in a batch (none queued any more)."""
    left = []
    for order in orders:
        known = conn.execute("SELECT COUNT(*) FROM items WHERE order_id=?", (order,)).fetchone()[0]
        queued = conn.execute("SELECT COUNT(*) FROM items WHERE order_id=? AND status='queued'", (order,)).fetchone()[0]
        if known and not queued:
            clear_order_request(cfg, order)
            log.info("«Sofort drucken» für %s erledigt.", order)
        else:
            left.append(order)
    return left


# ---------------------------------------------------------------- «print file for a pickup date»
# All queued prints of one pickup date as ONE print file (not split into batches, no maximum length).

DATE_REQUEST_PREFIX = "termin_"
DATE_REQUEST_MAX_DAYS = 14


def _date_request_path(cfg: Config, due: str):
    return cfg.paths.control / f"{DATE_REQUEST_PREFIX}{date.fromisoformat(due).isoformat()}.json"


def request_date_print(cfg: Config, due: str, by: str = "admin") -> dict:
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    data = {"due": date.fromisoformat(due).isoformat(), "requested_at": db.now_iso(), "by": str(by)[:80]}
    path = _date_request_path(cfg, due)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
    return data


def pending_date_requests(cfg: Config) -> list[str]:
    out = []
    if not cfg.paths.control.is_dir():
        return out
    for path in sorted(cfg.paths.control.glob(f"{DATE_REQUEST_PREFIX}*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            due = date.fromisoformat(data["due"]).isoformat()
            age = (datetime.now(timezone.utc) - db.parse_iso(data["requested_at"])).total_seconds() / 86400
        except (ValueError, KeyError, TypeError, OSError):
            continue
        if age > DATE_REQUEST_MAX_DAYS:
            log.warning("Druckfile für den Abholtermin %s: Anforderung älter als %d Tage, gelöscht.",
                        due, DATE_REQUEST_MAX_DAYS)
            path.unlink(missing_ok=True)
            continue
        out.append(due)
    return out


def clear_date_request(cfg: Config, due: str) -> None:
    _date_request_path(cfg, due).unlink(missing_ok=True)


def _date_requests(cfg: Config, conn: sqlite3.Connection) -> str | None:
    """Print the first requested pickup date that has prints on the loaded paper."""
    for due in pending_date_requests(cfg):
        left = conn.execute("SELECT COUNT(*) FROM items WHERE status='queued' AND due=?", (due,)).fetchone()[0]
        if not left:
            clear_date_request(cfg, due)
            log.info("Druckfile für den Abholtermin %s: nichts mehr offen, erledigt.", due)
            continue
        plan = planner.plan_for_date(cfg, conn, due)
        if plan is None:
            log.warning("PAPIER WECHSELN: Druckfile für den Abholtermin %s braucht ein anderes Papier", due)
            continue
        message = _print(cfg, conn, plan, plan.reason)
        if not conn.execute("SELECT COUNT(*) FROM items WHERE status='queued' AND due=?", (due,)).fetchone()[0]:
            clear_date_request(cfg, due)
        return message
    return None


# ---------------------------------------------------------------- reprint after a misprint
# The admin picks prints of a batch; the printer PC adds a new print for each (same original,
# crop, border, pickup date), named <item>-n1, -n2, ... and labelled «Nachdruck» on the sheet.

REPRINT_PREFIX = "nachdruck_"


class ReprintError(ValueError):
    pass


def reprinted_as(conn: sqlite3.Connection, item_id: str) -> str | None:
    """The reprint already made for this print, if any: every print is reprinted at most once
    (if the reprint fails too, that reprint can be reprinted once in turn)."""
    row = conn.execute("SELECT item_id FROM items WHERE reprint_from=? ORDER BY item_id LIMIT 1", (item_id,)).fetchone()
    return row["item_id"] if row else None


def request_reprint(cfg: Config, item_ids: list[str], reason: str = "", now: bool = False,
                    by: str = "admin") -> dict:
    ids = list(dict.fromkeys(str(i) for i in item_ids if str(i).strip()))   # each one once
    if not ids:
        raise ReprintError("Keine Drucke ausgewählt")
    asked = {i for req in pending_reprints(cfg) for i in req.get("item_ids", [])}
    twice = [i for i in ids if i in asked]
    if twice:
        raise ReprintError(f"Nachdruck schon angefordert: {', '.join(twice)}")
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    data = {"item_ids": ids, "reason": str(reason).strip()[:200], "now": bool(now),
            "requested_at": db.now_iso(), "by": str(by)[:80]}
    path = cfg.paths.control / f"{REPRINT_PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
    return data


def pending_reprints(cfg: Config) -> list[dict]:
    out = []
    if cfg.paths.control.is_dir():
        for path in sorted(cfg.paths.control.glob(f"{REPRINT_PREFIX}*.json")):
            try:
                out.append({**json.loads(path.read_text(encoding="utf-8")), "file": path.name})
            except (ValueError, OSError):
                continue
    return out


def create_reprint(conn: sqlite3.Connection, item_id: str, reason: str = "") -> str:
    """A new queued print like `item_id` (which must have been printed). Returns the new item_id."""
    row = conn.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
    if row is None:
        raise ReprintError(f"{item_id}: unbekannter Druck")
    if row["status"] != "printed":
        raise ReprintError(f"{item_id}: ist noch nicht gedruckt")
    if not Path(row["image_path"]).is_file():
        raise ReprintError(f"{item_id}: Original schon gelöscht (Aufräumen), Nachdruck nur mit neuem Upload")
    done = reprinted_as(conn, item_id)
    if done:
        raise ReprintError(f"{item_id}: schon einmal nachgedruckt ({done})")
    base = row["reprint_of"] or item_id
    n = conn.execute("SELECT COUNT(*) FROM items WHERE reprint_of=?", (base,)).fetchone()[0] + 1
    new_id = f"{base}-n{n}"
    while conn.execute("SELECT 1 FROM items WHERE item_id=?", (new_id,)).fetchone():
        n += 1
        new_id = f"{base}-n{n}"
    values = dict(row)
    values.update(item_id=new_id, status="queued", batch_id=None, ingested_at=db.now_iso(), reprint_of=base,
                  reprint_from=item_id,
                  note=f"Nachdruck von {item_id}" + (f": {reason}" if reason else ""))
    cols = list(values)
    conn.execute(f"INSERT INTO items({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [values[c] for c in cols])
    return new_id


def take_reprint_requests(cfg: Config, conn: sqlite3.Connection) -> list[str]:
    """Turn reprint requests into queued prints. Returns the order ids to print at once."""
    urgent: list[str] = []
    for req in pending_reprints(cfg):
        made = []
        for iid in req.get("item_ids", []):
            try:
                conn.execute("BEGIN")
                new_id = create_reprint(conn, iid, req.get("reason", ""))
                conn.execute("COMMIT")
                made.append(new_id)
                log.info("Nachdruck %s für %s angelegt (%s)", new_id, iid, req.get("reason") or "ohne Grund")
            except ReprintError as exc:
                conn.execute("ROLLBACK")
                log.warning("Nachdruck nicht möglich: %s", exc)
        if req.get("now"):
            for new_id in made:
                order = conn.execute("SELECT order_id FROM items WHERE item_id=?", (new_id,)).fetchone()["order_id"]
                if order not in urgent:
                    urgent.append(order)
        (cfg.paths.control / req["file"]).unlink(missing_ok=True)
    for order in urgent:
        request_order_print(cfg, order, by="nachdruck")
    return urgent


# ---------------------------------------------------------------- one run

def _local_time(dt: datetime) -> str:
    local = dt.astimezone()
    today = datetime.now().astimezone().date()
    return local.strftime("%H:%M") if local.date() == today else local.strftime("%d.%m. %H:%M")


def run_once(cfg: Config, conn: sqlite3.Connection, force: bool = False, check_now: bool = False,
             skip_final_wait: bool = False, run_now: bool = False, now: datetime | None = None) -> str:
    """One scheduler tick (every 15 minutes is fine: outside the check time it only takes in new
    files and looks for requests in steuerung/).

    - «Jetzt drucken» (request file or force) and «sofort drucken» for an order are handled at once.
    - At the check time: on a run day (every print_interval_days) a print run; on other days a print
      only if a pickup date would be missed before the next run (see planner).
    - A decision to print waits final_check_minutes, takes in orders that arrived meanwhile and
      prints then. check_now / skip_final_wait / run_now are for the test page of the admin.
    - now: only for the test page, to simulate the next scheduled run (see planner.simulated_run_time).
    """
    recover(conn)
    now = now or datetime.now(timezone.utc)
    if not db.get_meta(conn, "first_run_at"):
        db.set_meta(conn, "first_run_at", db.now_iso())
    t = cfg.triggers

    for done in stock.take_requests(cfg, conn):      # stock changes from the admin first
        log.info("Lager: %s", done)
    got = intake.run(cfg, conn)
    take_reprint_requests(cfg, conn)
    from . import manual                              # releases of events for the «Druckstation»
    manual.take_requests(cfg)
    manual.take_shop_sheets(cfg, conn)               # shop orders on papers without roll: single sheets
    for iid in got.accepted:
        log.info("Neu in der Warteschlange: %s", iid)
    for name, reason in got.rejected:
        log.warning("Abgelehnt: %s (%s)", name, reason)
    for row in planner.waiting_for_other_paper(cfg, conn):
        log.info("Wartet auf Papier %s: %d Drucke, älteste seit %s", row["paper_id"], row["n"], row["oldest"])
    for need in planner.paper_change_needed(cfg, conn):
        log.warning("PAPIER WECHSELN: %s wird für den Abholtermin %s gebraucht", need["paper_id"], need["due"])

    orders = _clear_done_orders(cfg, conn, pending_order_requests(cfg))
    for w in planner.forced_on_other_paper(cfg, conn, orders):
        log.warning("PAPIER WECHSELN: Bestellung %s soll sofort gedruckt werden und braucht %s",
                    w["order_id"], w["paper_id"])

    # 1. «Jetzt drucken»
    request = pending_request(cfg)
    if force or request:
        if request:
            log.info("Druckanforderung vom %s (%s)", request.get("requested_at"), request.get("by", "?"))
        plan = planner.plan(cfg, conn, now, mode="all", priority_orders=orders)
        if plan is None:
            message = "Druckanforderung: nichts zu drucken für das eingelegte Papier."
        else:
            if plan.reason == "manuell" and request and not force:
                plan.reason = "manuell angefordert"
            message = _print(cfg, conn, plan, plan.reason)
        if request and not message.startswith(("Batch verworfen", WAITING)):
            clear_request(cfg)      # done, nothing to print, or failed: never print twice by accident
        _clear_done_orders(cfg, conn, orders)
        return message

    # 1b. «Druckfile für Abholtermin»: everything of that date in one file
    message = _date_requests(cfg, conn)
    if message:
        return message

    # 2. «sofort drucken» for an order whose prints are on the loaded paper
    if orders:
        plan = planner.plan(cfg, conn, now, mode="all", priority_orders=orders)
        if plan and plan.reason.startswith("Sofort drucken"):
            message = _print(cfg, conn, plan, plan.reason)
            _clear_done_orders(cfg, conn, orders)
            return message

    final = timedelta(minutes=t.final_check_minutes)

    # 2b. a print run that waits for paper (roll too short): goes on as soon as the stock allows
    waiting = db.get_meta(conn, "print_waiting_mode")
    if waiting:
        return _scheduled(cfg, conn, now, waiting, retry=True)

    # 3. a print decided at the last check, after the grace period for late orders
    planned = db.get_meta(conn, "print_planned_at")
    if planned:
        if now < db.parse_iso(planned) and not skip_final_wait:
            return f"Druck geplant um {_local_time(db.parse_iso(planned))}: späte Bestellungen kommen noch mit."
        mode = db.get_meta(conn, "print_planned_mode") or "run"
        conn.execute("DELETE FROM meta WHERE key IN ('print_planned_at', 'print_planned_mode')")
        return _scheduled(cfg, conn, now, mode)

    # 4. decide, but only at a check time
    last_check = db.get_meta(conn, "last_check_at")
    scheduled = planner.last_scheduled_check(cfg, now)
    if not check_now and last_check and (scheduled is None or db.parse_iso(last_check) >= scheduled):
        return f"Nächste Prüfung um {_local_time(planner.next_check(cfg, now))}."
    db.set_meta(conn, "last_check_at", now.isoformat(timespec="seconds"))
    if not db.get_meta(conn, "last_run_at"):
        # very first check: start the rhythm now; the first run comes print_interval_days later
        db.set_meta(conn, "last_run_at", now.isoformat(timespec="seconds"))
    next_run = planner.next_run_at(cfg, conn)

    if now >= next_run or run_now:
        mode = "run"
        if planner.plan(cfg, conn, now, mode="run", next_run=planner.run_time_after(cfg, now) + final) is None \
                and not t.maintenance:
            db.set_meta(conn, "last_run_at", now.isoformat(timespec="seconds"))
            return "Drucklauf: nichts zu drucken."
    else:
        mode = "safety"
        if planner.plan(cfg, conn, now, mode="safety", next_run=next_run + final) is None:
            return f"Kein Druck nötig. Nächster Drucklauf {_local_time(next_run)}."
    if final and not skip_final_wait:
        at = now + final
        db.set_meta(conn, "print_planned_at", at.isoformat(timespec="seconds"))
        db.set_meta(conn, "print_planned_mode", mode)
        what = "Drucklauf" if mode == "run" else "Druck wegen Abholtermin"
        return f"{what} um {_local_time(at)}. Bestellungen, die bis dahin eintreffen, kommen noch mit."
    return _scheduled(cfg, conn, now, mode)


MAX_BATCHES_PER_RUN = 5


def _scheduled(cfg: Config, conn: sqlite3.Connection, now: datetime, mode: str, retry: bool = False) -> str:
    """Carry out a print run (or a safety print). Must-prints that do not fit go into more batches.
    A run that waits for paper (roll too short) is tried again at every tick (retry)."""
    final = timedelta(minutes=cfg.triggers.final_check_minutes)
    if mode == "run" and not retry:
        db.set_meta(conn, "last_run_at", now.isoformat(timespec="seconds"))     # the rhythm continues from here
        following = planner.run_time_after(cfg, now) + final
    else:
        following = (planner.next_run_at(cfg, conn) or now) + final
    messages = []
    for _ in range(MAX_BATCHES_PER_RUN):
        plan = planner.plan(cfg, conn, now, mode=mode, next_run=following)
        if plan is None:
            break
        log.info("Plan: %d Drucke, %.0f mm, Ausnutzung %.0f%% (%s)",
                 len(plan.item_ids), plan.length_mm, plan.efficiency * 100, plan.reason)
        messages.append(_print(cfg, conn, plan, plan.reason))
        if not messages[-1].startswith("Batch") or not plan.left_over:
            break                       # only must-prints that did not fit go into a further batch
    if messages and messages[-1].startswith(WAITING):
        db.set_meta(conn, "print_waiting_mode", mode)
    else:
        conn.execute("DELETE FROM meta WHERE key='print_waiting_mode'")
    if messages:
        return " | ".join(messages)
    if retry:
        return "Nichts mehr zu drucken für das eingelegte Papier."
    if mode == "run" and cfg.triggers.maintenance:
        return _maintenance(cfg, conn, planner.idle_days(conn, now) or 0.0)
    return "Nichts zu drucken für das eingelegte Papier."


WAITING = "Wartet auf Papier"


def _print(cfg: Config, conn: sqlite3.Connection, plan: planner.Plan, manual_reason: str) -> str:
    short = stock.roll_check(cfg, conn, plan.paper_id, plan.length_mm)
    if short:                       # not enough left on the roll: wait, the prints stay queued
        stock.block(conn, plan.paper_id, short)
        return f"{WAITING}: {short}"
    batch_id = new_batch_id(conn, plan.paper_id)
    conn.execute("BEGIN")
    conn.execute("INSERT INTO batches(batch_id, paper_id, status, reason, length_mm, efficiency, created_at, medium)"
                 " VALUES(?,?,'building',?,?,?,?,'roll')",
                 (batch_id, plan.paper_id, plan.reason if plan.should_print else manual_reason,
                  plan.length_mm, plan.efficiency, db.now_iso()))
    conn.executemany("UPDATE items SET status='batched', batch_id=? WHERE item_id=? AND status='queued'",
                     [(batch_id, iid) for iid in plan.item_ids])
    conn.execute("COMMIT")

    try:
        files = render.build(cfg, conn, plan, batch_id)
    except render.RenderItemError as exc:
        conn.execute("BEGIN")
        conn.execute("UPDATE batches SET status='discarded', error=? WHERE batch_id=?", (str(exc), batch_id))
        conn.execute("UPDATE items SET status='queued', batch_id=NULL WHERE batch_id=? AND status='batched'",
                     (batch_id,))
        conn.execute("UPDATE items SET status='held', note=? WHERE item_id=?", (str(exc), exc.item_id))
        conn.execute("COMMIT")
        log.error("Druck %s zurückgestellt: %s", exc.item_id, exc)
        return f"Batch verworfen, {exc.item_id} zurückgestellt. Nächster Lauf versucht es ohne."

    conn.execute("UPDATE batches SET status='sending', pdf_path=?, preview_path=?, layout=? WHERE batch_id=?",
                 (str(files.pdf), str(files.preview), json.dumps(sheet_layout(cfg, plan)), batch_id))
    try:
        msg = backends.send(cfg, cfg.paper(plan.paper_id), files.pdf)
    except backends.SendFailed as exc:
        conn.execute("BEGIN")
        if exc.safe_to_retry:
            conn.execute("UPDATE batches SET status='failed', error=? WHERE batch_id=?", (str(exc), batch_id))
            conn.execute("UPDATE items SET status='queued', batch_id=NULL WHERE batch_id=?", (batch_id,))
        else:
            conn.execute("UPDATE batches SET status='unknown', error=? WHERE batch_id=?", (str(exc), batch_id))
            conn.execute("UPDATE items SET status='held', note='Senden unklar: prüfen, ob gedruckt'"
                         " WHERE batch_id=?", (batch_id,))
        conn.execute("COMMIT")
        if not exc.safe_to_retry:   # may have been printed: count it, the rest is rather too short than too long
            costs.book(cfg, conn, batch_id)
            stock.use_roll(conn, plan.paper_id, plan.length_mm, f"{batch_id} (unklar)")
        log.error("Batch %s nicht gedruckt: %s", batch_id, exc)
        return f"Fehler: {exc}"

    mark_printed(conn, batch_id)
    costs.book(cfg, conn, batch_id)
    stock.use_roll(conn, plan.paper_id, plan.length_mm, batch_id)
    log.info("Batch %s: %s", batch_id, msg)
    return f"Batch {batch_id}: {msg}"


def _maintenance(cfg: Config, conn: sqlite3.Connection, idle: float) -> str:
    """A print run with nothing to print: a colour strip keeps the nozzles from drying out."""
    paper_id = planner.loaded_paper(cfg, conn)
    if not paper_id:
        return "Nichts zu drucken (kein Papier eingelegt)."
    batch_id = new_batch_id(conn, paper_id, "_duesenpflege")
    reason = f"Düsenpflege: Drucklauf ohne Bestellungen, seit {idle:.1f} Tagen nicht gedruckt"
    short = stock.roll_check(cfg, conn, paper_id, cfg.layout.min_length_mm)
    if short:
        stock.block(conn, paper_id, short)
        return f"Düsenpflege übersprungen. {WAITING}: {short}"
    conn.execute("INSERT INTO batches(batch_id, paper_id, status, reason, length_mm, efficiency, created_at, medium)"
                 " VALUES(?,?,'building',?,?,0,?,'roll')",
                 (batch_id, paper_id, reason, cfg.layout.min_length_mm, db.now_iso()))
    files = render.build_maintenance(cfg, cfg.paper(paper_id), batch_id)
    conn.execute("UPDATE batches SET status='sending', pdf_path=?, preview_path=? WHERE batch_id=?",
                 (str(files.pdf), str(files.preview), batch_id))
    try:
        msg = backends.send(cfg, cfg.paper(paper_id), files.pdf)
    except backends.SendFailed as exc:
        status = "failed" if exc.safe_to_retry else "unknown"
        conn.execute("UPDATE batches SET status=?, error=? WHERE batch_id=?", (status, str(exc), batch_id))
        log.error("Düsenpflege %s nicht gedruckt: %s", batch_id, exc)
        return f"Fehler: {exc}"
    mark_printed(conn, batch_id)
    costs.book(cfg, conn, batch_id)
    stock.use_roll(conn, paper_id, cfg.layout.min_length_mm, batch_id)
    log.info("%s: %s", reason, msg)
    return f"Batch {batch_id} ({reason}): {msg}"


def sheet_layout(cfg: Config, plan: planner.Plan) -> dict:
    """Where each print sits on the sheet (trim box, mm from the top left of the page): lets the
    admin pick prints in the batch picture, e.g. for a reprint."""
    lay = cfg.layout
    return {"page_w": cfg.paper(plan.paper_id).roll_width_mm, "page_h": plan.length_mm,
            "items": [{"id": p.id, "x": round(lay.side_margin_mm + p.x, 1), "y": round(lay.lead_margin_mm + p.y, 1),
                       "w": p.w, "h": p.h} for p in plan.packing.placements]}


def mark_printed(conn: sqlite3.Connection, batch_id: str) -> None:
    now = db.now_iso()
    conn.execute("BEGIN")
    conn.execute("UPDATE batches SET status='sent', sent_at=?, error=NULL WHERE batch_id=?", (now, batch_id))
    conn.execute("UPDATE items SET status='printed' WHERE batch_id=? AND status IN ('batched','held')", (batch_id,))
    db.set_meta(conn, "last_print_at", now)
    conn.execute("COMMIT")
