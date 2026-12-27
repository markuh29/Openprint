"""Decide when to print and which items go into the batch.

Automatic printing happens in print runs every `print_interval_days` (default 7) at the check time.
At each run all queued prints are spread over the coming runs up to their pickup dates, so that
every run is as well used as possible, the current one most of all (distribute.py); run 0 is
printed. Prints without a date and those that cannot wait for the next run go now. If possible
every run gets something (ink must not dry in the nozzles); a run with nothing prints a colour strip. Between runs, the daily check prints only if
a pickup date would otherwise be missed. «Print now» (manual or for one order) prints at once.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from . import db
from .config import Config
from .distribute import Item, distribute
from .nesting import DoesNotFit, Packing, Rect, pack


@dataclass
class Plan:
    paper_id: str
    item_ids: list[str]
    packing: Packing
    length_mm: float          # sheet length incl. lead/trail margins and minimum length
    efficiency: float         # print area / paper area
    should_print: bool
    reason: str
    left_over: int            # queued items that must be printed but did not fit into this batch
    deferred: int = 0         # items with a later pickup date kept for a later run
    forecast: list = None     # mode "run": planned runs [{run, at, items, efficiency}], run 0 = now


def sheet_length(cfg: Config, packing: Packing) -> float:
    lay = cfg.layout
    return max(lay.lead_margin_mm + packing.height + lay.trail_margin_mm, lay.min_length_mm)


SEARCH_ITERATIONS = 300


def pack_items(cfg: Config, paper_id: str, rows: list[sqlite3.Row], search: int = 0) -> Packing:
    paper = cfg.paper(paper_id)
    usable = paper.roll_width_mm - 2 * cfg.layout.side_margin_mm
    rects = [Rect(r["item_id"], r["width_mm"], r["height_mm"]) for r in rows]
    return pack(rects, usable, cfg.layout.gutter_mm, cfg.layout.allow_rotation, search)


MAX_RUNS = 26              # plan at most half a year of weekly runs ahead


def deadline(cfg: Config, row: sqlite3.Row) -> datetime | None:
    """Latest moment an item must be printed: its pickup date minus the buffer. None = no date."""
    if not row["due"]:
        return None
    due = datetime.combine(date.fromisoformat(row["due"]), time(0), timezone.utc)
    return due - timedelta(days=cfg.triggers.due_margin_days)


def idle_days(conn: sqlite3.Connection, now: datetime | None = None) -> float | None:
    """Days since the last print (or since the first run, if nothing was printed yet)."""
    now = now or datetime.now(timezone.utc)
    since = db.get_meta(conn, "last_print_at") or db.get_meta(conn, "first_run_at")
    return (now - db.parse_iso(since)).total_seconds() / 86400 if since else None


def loaded_paper(cfg: Config, conn: sqlite3.Connection) -> str:
    paper = db.get_meta(conn, "loaded_paper")
    return paper if paper in cfg.papers else cfg.printer.default_paper   # another printer: other papers


# ---------------------------------------------------------------- check times and print runs

TICK = timedelta(minutes=15)   # how often the scheduler calls `run`


def _times_on(day: date, check_times: list[str], tz) -> list[datetime]:
    return [datetime.combine(day, time(int(t[:2]), int(t[3:])), tz) for t in check_times]


def next_check(cfg: Config, after: datetime) -> datetime:
    """The next check time after `after` (local check times; every tick if none are set)."""
    if not cfg.triggers.check_times:
        return after + TICK
    local = after.astimezone()
    for offset in range(0, 3):
        for t in _times_on(local.date() + timedelta(days=offset), cfg.triggers.check_times, local.tzinfo):
            if t > local:
                return t.astimezone(timezone.utc)
    return after + timedelta(days=1)


def last_scheduled_check(cfg: Config, now: datetime) -> datetime | None:
    """The latest check time at or before `now`."""
    if not cfg.triggers.check_times:
        return now
    local = now.astimezone()
    for offset in range(0, 3):
        times = [t for t in _times_on(local.date() - timedelta(days=offset), cfg.triggers.check_times, local.tzinfo)
                 if t <= local]
        if times:
            return max(times).astimezone(timezone.utc)
    return None


def run_time_after(cfg: Config, last_run: datetime) -> datetime:
    """When the run after `last_run` is due: print_interval_days later, at the first check time of that day."""
    if not cfg.triggers.check_times:
        return last_run + timedelta(days=cfg.triggers.print_interval_days)
    local = last_run.astimezone()
    day = (local + timedelta(days=cfg.triggers.print_interval_days)).date()
    first = min(cfg.triggers.check_times)
    return datetime.combine(day, time(int(first[:2]), int(first[3:])), local.tzinfo).astimezone(timezone.utc)


def next_run_at(cfg: Config, conn: sqlite3.Connection) -> datetime | None:
    """The next scheduled print run; None before the very first run."""
    last = db.get_meta(conn, "last_run_at")
    return run_time_after(cfg, db.parse_iso(last)) if last else None


# ---------------------------------------------------------------- choosing the prints

def _fit(cfg: Config, paper_id: str, rows: list) -> tuple[list, Packing]:
    """Most urgent first; an item is skipped only if it does not fit into the maximum length."""
    selected: list = []
    packing = Packing(placements=[], height=0.0)
    for row in rows:
        try:
            trial = pack_items(cfg, paper_id, selected + [row])
            if sheet_length(cfg, trial) > cfg.layout.max_length_mm:
                trial = pack_items(cfg, paper_id, selected + [row], search=SEARCH_ITERATIONS)
        except DoesNotFit:
            continue
        if sheet_length(cfg, trial) <= cfg.layout.max_length_mm:
            selected.append(row)
            packing = trial
    return selected, packing


def _best(cfg: Config, paper_id: str, selected: list, packing: Packing) -> Packing:
    return min(packing, pack_items(cfg, paper_id, selected, search=SEARCH_ITERATIONS), key=lambda p: p.height)


def plan(cfg: Config, conn: sqlite3.Connection, now: datetime | None = None, mode: str = "all",
         next_run: datetime | None = None, priority_orders: tuple | list | set = ()) -> Plan | None:
    """The next batch for the loaded paper.

    mode "all":    everything queued (manual «print now»); `priority_orders` go first.
    mode "run":    a scheduled print run; `next_run` = when the following run will print.
    mode "safety": between runs; only what would miss its pickup date before `next_run`.
    """
    now = now or datetime.now(timezone.utc)
    paper_id = loaded_paper(cfg, conn)
    if not paper_id:
        return None
    paper = cfg.paper(paper_id)
    priority = set(priority_orders)
    far = datetime.max.replace(tzinfo=timezone.utc)
    rows = conn.execute(
        "SELECT * FROM items WHERE status='queued' AND paper_id=? ORDER BY created_at, item_id", (paper_id,)
    ).fetchall()
    rows.sort(key=lambda r: (r["order_id"] not in priority, deadline(cfg, r) or far))  # stable sort
    if not rows:
        return None
    next_run = next_run or now

    deferred = 0
    forecast: list[dict] = []
    if mode == "all":
        selected, packing = _fit(cfg, paper_id, rows)
        must = rows
        forced = sorted({r["order_id"] for r in selected if r["order_id"] in priority})
        reason = f"Sofort drucken: Bestellung {', '.join(forced)}" if forced else "manuell"
    elif mode == "safety":
        must = [r for r in rows if r["due"] and deadline(cfg, r) < next_run]
        if not must:
            return None
        selected, packing = _fit(cfg, paper_id, must)
        reason = f"Abholtermin {min(r['due'] for r in must)} vor dem nächsten Drucklauf"
    elif mode == "run":
        # spread everything over the coming runs (see distribute.py) and print run 0 now
        interval = timedelta(days=max(cfg.triggers.print_interval_days, 0))
        latest = {}
        for r in rows:
            late = deadline(cfg, r)
            if late is None or late < next_run or not interval:
                latest[r["item_id"]] = 0
            else:
                latest[r["item_id"]] = min(MAX_RUNS - 1, 1 + int((late - next_run) / interval))
        runs = max(latest.values()) + 1
        lay = cfg.layout
        dist = distribute(
            [Item(r["item_id"], r["width_mm"], r["height_mm"], latest[r["item_id"]], rank)
             for rank, r in enumerate(rows)], runs,
            paper.roll_width_mm - 2 * lay.side_margin_mm, paper.roll_width_mm, lay.gutter_mm,
            lay.allow_rotation, lambda packing: sheet_length(cfg, packing))
        now_ids = set(dist.runs[0])
        must = [r for r in rows if r["item_id"] in now_ids]
        if not must:
            return None
        selected, packing = _fit(cfg, paper_id, must)
        due_now = sum(1 for r in must if latest[r["item_id"]] == 0)
        planned_later = len(rows) - len(must)
        reason = f"Drucklauf: {len(must)} " + ("Druck" if len(must) == 1 else "Drucke") + (f" ({due_now} fällig)" if due_now else "")
        if planned_later:
            busy = sum(1 for ids in dist.runs[1:] if ids)
            reason += f", {planned_later} " + ("auf den nächsten Lauf" if busy == 1 else f"auf {busy} spätere Läufe") + " verplant"
        deferred = planned_later
        forecast = [{"run": k, "at": (now if k == 0 else next_run + (k - 1) * interval).isoformat(timespec="minutes"),
                     "items": ids, "efficiency": round(dist.efficiency[k], 3)}
                    for k, ids in enumerate(dist.runs)]
    else:
        raise ValueError(mode)

    if not selected:
        return None
    packing = _best(cfg, paper_id, selected, packing)
    length = sheet_length(cfg, packing)
    efficiency = packing.item_area / (paper.roll_width_mm * length)
    chosen = {r["item_id"] for r in selected}
    left_over = len([r for r in must if r["item_id"] not in chosen])
    if left_over:
        reason += f" · Batch voll, {left_over} folgen im nächsten Batch"
    return Plan(paper_id=paper_id, item_ids=[r["item_id"] for r in selected], packing=packing,
                length_mm=length, efficiency=efficiency, should_print=True, reason=reason,
                left_over=left_over, deferred=deferred, forecast=forecast)


def plan_for_items(cfg: Config, conn: sqlite3.Connection, item_ids: list[str], reason: str) -> Plan | None:
    """A batch of exactly these prints (for the preview of a later, planned run)."""
    paper_id = loaded_paper(cfg, conn)
    if not paper_id or not item_ids:
        return None
    rows = conn.execute(f"SELECT * FROM items WHERE item_id IN ({','.join('?' * len(item_ids))})"
                        " ORDER BY due IS NULL, due, ingested_at", item_ids).fetchall()
    selected, packing = _fit(cfg, paper_id, rows)
    if not selected:
        return None
    packing = _best(cfg, paper_id, selected, packing)
    length = sheet_length(cfg, packing)
    paper = cfg.paper(paper_id)
    return Plan(paper_id=paper_id, item_ids=[r["item_id"] for r in selected], packing=packing, length_mm=length,
                efficiency=packing.item_area / (paper.roll_width_mm * length), should_print=False, reason=reason,
                left_over=len(rows) - len(selected))


DATE_FILE_SEARCH = 100   # packing search for a whole pickup date on one sheet (may be many prints)


def plan_for_date(cfg: Config, conn: sqlite3.Connection, due: str) -> Plan | None:
    """All queued prints on the loaded paper for this pickup date, on ONE sheet: no split into
    batches and no maximum length (the admin's «Druckfile für Abholtermin»)."""
    paper_id = loaded_paper(cfg, conn)
    if not paper_id:
        return None
    rows = conn.execute("SELECT * FROM items WHERE status='queued' AND paper_id=? AND due=?"
                        " ORDER BY ingested_at, item_id", (paper_id, due)).fetchall()
    if not rows:
        return None
    packing = pack_items(cfg, paper_id, rows, search=DATE_FILE_SEARCH)
    length = sheet_length(cfg, packing)
    paper = cfg.paper(paper_id)
    return Plan(paper_id=paper_id, item_ids=[r["item_id"] for r in rows], packing=packing, length_mm=length,
                efficiency=packing.item_area / (paper.roll_width_mm * length), should_print=True,
                reason=f"Abholtermin {date.fromisoformat(due).strftime('%d.%m.%Y')}: alle {len(rows)} Drucke"
                       " in einem Druckfile", left_over=0)


def pending_dates(cfg: Config, conn: sqlite3.Connection) -> list[dict]:
    """Pickup dates with queued prints: how many on the loaded paper, how many on others."""
    paper_id = loaded_paper(cfg, conn)
    rows = conn.execute("SELECT due, SUM(paper_id = ?) AS here, SUM(paper_id != ?) AS other FROM items"
                        " WHERE status='queued' AND due IS NOT NULL GROUP BY due ORDER BY due",
                        (paper_id, paper_id)).fetchall()
    return [{"due": r["due"], "loaded": r["here"] or 0, "other": r["other"] or 0} for r in rows]


def simulated_run_time(cfg: Config, conn: sqlite3.Connection, now: datetime | None = None) -> datetime:
    """When the next scheduled print run is (never in the past)."""
    now = now or datetime.now(timezone.utc)
    # before the very first check the rhythm has not started: that check starts it, the first run follows later
    return max(next_run_at(cfg, conn) or run_time_after(cfg, now), now)


def preview_plan(cfg: Config, conn: sqlite3.Connection, now: datetime | None = None) -> tuple[Plan | None, datetime]:
    """What the next print run will print, as if it ran now with today's queue, and when it is.

    Planned exactly as runner.run_once plans it at that time, so the test page's simulated run
    (run_once with now = this run time) prints the same sheet."""
    run_at = simulated_run_time(cfg, conn, now)
    following = run_time_after(cfg, run_at) + timedelta(minutes=cfg.triggers.final_check_minutes)
    return plan(cfg, conn, run_at, mode="run", next_run=following), run_at


def paper_change_needed(cfg: Config, conn: sqlite3.Connection, now: datetime | None = None) -> list[dict]:
    """Prints on another paper that must be done at the next run: change the roll before it."""
    now = now or datetime.now(timezone.utc)
    upcoming = next_run_at(cfg, conn) or now
    horizon = max(upcoming, now) + timedelta(days=cfg.triggers.print_interval_days)
    rows = conn.execute("SELECT * FROM items WHERE status='queued' AND paper_id<>? AND due IS NOT NULL",
                        (loaded_paper(cfg, conn),)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        late = deadline(cfg, r)
        if late < horizon:
            seen = out.setdefault(r["paper_id"], {"paper_id": r["paper_id"], "due": r["due"], "print_by": late})
            if late < seen["print_by"]:
                seen.update(due=r["due"], print_by=late)
    return sorted(out.values(), key=lambda x: x["print_by"])


def forced_on_other_paper(cfg: Config, conn: sqlite3.Connection, orders) -> list[dict]:
    """Orders marked «print now» whose prints need a paper that is not loaded."""
    if not orders:
        return []
    marks = ",".join("?" * len(orders))
    rows = conn.execute(f"SELECT DISTINCT order_id, paper_id FROM items WHERE status='queued' AND paper_id<>?"
                        f" AND order_id IN ({marks}) ORDER BY order_id", (loaded_paper(cfg, conn), *orders))
    return [dict(r) for r in rows]


def waiting_for_other_paper(cfg: Config, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT paper_id, COUNT(*) AS n, MIN(created_at) AS oldest, MIN(due) AS next_due FROM items"
        " WHERE status='queued' AND paper_id<>? GROUP BY paper_id ORDER BY oldest",
        (loaded_paper(cfg, conn),),
    ).fetchall()
