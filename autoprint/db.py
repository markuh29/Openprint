"""SQLite state: print items, batches and a small key/value store.

Item status:   queued -> batched -> printed
               held   (needs a human: see `autoprint release`)
Batch status:  built -> sending -> sent
               failed / unknown (send failed or crashed while sending: never resent automatically)
               discarded (built but never sent; its items went back to the queue)
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    item_id      TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL,
    paper_id     TEXT NOT NULL,
    width_mm     REAL NOT NULL,
    height_mm    REAL NOT NULL,
    fit          TEXT NOT NULL DEFAULT 'fill',
    image_path   TEXT NOT NULL,
    source_dpi   REAL,
    status       TEXT NOT NULL DEFAULT 'queued',
    batch_id     TEXT,
    created_at   TEXT NOT NULL,
    ingested_at  TEXT NOT NULL,
    note         TEXT
);
CREATE INDEX IF NOT EXISTS items_status ON items(status, paper_id);

CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT PRIMARY KEY,
    paper_id     TEXT NOT NULL,
    status       TEXT NOT NULL,
    reason       TEXT,
    length_mm    REAL,
    efficiency   REAL,
    pdf_path     TEXT,
    preview_path TEXT,
    created_at   TEXT NOT NULL,
    sent_at      TEXT,
    error        TEXT
);

CREATE TABLE IF NOT EXISTS stock (            -- paper stock, see stock.py
    paper_id     TEXT NOT NULL,
    format       TEXT NOT NULL,                  -- '' = the roll (amount in mm), else a sheet format (count)
    amount       REAL NOT NULL,
    checked_mm   REAL,                           -- roll rest measured by someone: allows the reserve once
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (paper_id, format)
);

CREATE TABLE IF NOT EXISTS stock_log (
    at           TEXT NOT NULL,
    paper_id     TEXT NOT NULL,
    format       TEXT NOT NULL,
    change       REAL NOT NULL,
    amount       REAL NOT NULL,
    reason       TEXT,
    by           TEXT
);

CREATE TABLE IF NOT EXISTS purchases (        -- what paper and ink cost, see costs.py
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,                  -- roll | sheet | ink
    paper_id     TEXT NOT NULL DEFAULT '',
    format       TEXT NOT NULL DEFAULT '',       -- sheets: the stock key of the format
    amount       REAL NOT NULL,                  -- bought: mm of roll, sheets, ml
    remaining    REAL NOT NULL,
    price_cents  INTEGER NOT NULL,               -- for the whole amount, without VAT
    supplier     TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    bought_on    TEXT NOT NULL,
    at           TEXT NOT NULL,
    by           TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL,                  -- roll: spare | active | used; sheet, ink: open | used
    opened_at    TEXT,
    finished_at  TEXT,
    waste        REAL NOT NULL DEFAULT 0         -- roll: mm left when it was finished
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


MIGRATIONS = [
    ("purchases", "pack", "ALTER TABLE purchases ADD COLUMN pack INTEGER"),   # sheets per box
    ("items", "border_mm", "ALTER TABLE items ADD COLUMN border_mm REAL NOT NULL DEFAULT 0"),
    ("items", "crop", "ALTER TABLE items ADD COLUMN crop TEXT"),  # JSON {x,y,w,h}, fractions of the image
    ("items", "due", "ALTER TABLE items ADD COLUMN due TEXT"),    # YYYY-MM-DD: must be printed before this day
    ("items", "label", "ALTER TABLE items ADD COLUMN label TEXT"),  # printed next to the crop marks (customer)
    ("items", "reprint_of", "ALTER TABLE items ADD COLUMN reprint_of TEXT"),  # reprint: item_id of the first print
    ("items", "reprint_from", "ALTER TABLE items ADD COLUMN reprint_from TEXT"),  # reprint: the misprint it replaces
    ("batches", "layout", "ALTER TABLE batches ADD COLUMN layout TEXT"),  # JSON: where each print sits (mm)
    ("batches", "medium", "ALTER TABLE batches ADD COLUMN medium TEXT"),  # roll | sheet:<format> (print book)
    ("batches", "paper_cents", "ALTER TABLE batches ADD COLUMN paper_cents REAL"),  # cost when printed; NULL = unknown
    ("batches", "ink_cents", "ALTER TABLE batches ADD COLUMN ink_cents REAL"),
    ("batches", "ink_ml", "ALTER TABLE batches ADD COLUMN ink_ml REAL"),
    ("batches", "lot_id", "ALTER TABLE batches ADD COLUMN lot_id INTEGER"),  # purchases.id of the roll it was printed on
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


INDEXES = """
CREATE INDEX IF NOT EXISTS items_order ON items(order_id);
CREATE INDEX IF NOT EXISTS items_batch ON items(batch_id);
CREATE INDEX IF NOT EXISTS items_reprint_of ON items(reprint_of);
CREATE INDEX IF NOT EXISTS items_reprint_from ON items(reprint_from);
"""
prepare_lock = threading.RLock()  # the first requests of a page come at the same time
_prepared: set[tuple] = set()   # files whose schema this process has already checked


def file_key(path: Path) -> tuple:
    st = path.stat()
    return str(path), st.st_dev, st.st_ino      # a deleted and recreated file is checked again


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit; use explicit transactions
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=FULL")
    key = file_key(path)
    if key not in _prepared:
        with prepare_lock:
            if key not in _prepared:
                use_wal(conn)
                _prepare(conn)
                _prepared.add(key)
    return conn


def use_wal(conn: sqlite3.Connection) -> None:
    """The mode is stored in the file. SQLite does not wait for others when switching, so try again."""
    for attempt in range(50):
        try:
            if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or attempt == 49:
                raise
        time.sleep(0.1)


def add_columns(conn: sqlite3.Connection, migrations: list[tuple]) -> None:
    for table, column, sql in migrations:
        if column in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            continue
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:       # another process (scheduler, shop) was faster
            if "duplicate column" not in str(exc):
                raise


def _prepare(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    add_columns(conn, MIGRATIONS)
    conn.executescript(INDEXES)
    # reprints made before reprint_from existed: the source is in their note «Nachdruck von <id>[: reason]»
    conn.execute("""UPDATE items SET reprint_from = CASE WHEN instr(substr(note, 15), ':') > 0
                        THEN substr(note, 15, instr(substr(note, 15), ':') - 1) ELSE substr(note, 15) END
                    WHERE reprint_of IS NOT NULL AND reprint_from IS NULL AND note LIKE 'Nachdruck von %'""")


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
