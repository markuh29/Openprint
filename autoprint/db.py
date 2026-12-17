"""SQLite state: print items, batches and a small key/value store.

Item status:   queued -> batched -> printed
               held   (needs a human: see `autoprint release`)
Batch status:  built -> sending -> sent
               failed / unknown (send failed or crashed while sending: never resent automatically)
               discarded (built but never sent; its items went back to the queue)
"""
from __future__ import annotations

import sqlite3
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

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


MIGRATIONS = [
    ("items", "border_mm", "ALTER TABLE items ADD COLUMN border_mm REAL NOT NULL DEFAULT 0"),
    ("items", "crop", "ALTER TABLE items ADD COLUMN crop TEXT"),  # JSON {x,y,w,h}, fractions of the image
    ("items", "due", "ALTER TABLE items ADD COLUMN due TEXT"),    # YYYY-MM-DD: must be printed before this day
    ("items", "label", "ALTER TABLE items ADD COLUMN label TEXT"),  # printed next to the crop marks (customer)
    ("items", "reprint_of", "ALTER TABLE items ADD COLUMN reprint_of TEXT"),  # reprint: item_id of the first print
    ("items", "reprint_from", "ALTER TABLE items ADD COLUMN reprint_from TEXT"),  # reprint: the misprint it replaces
    ("batches", "layout", "ALTER TABLE batches ADD COLUMN layout TEXT"),  # JSON: where each print sits (mm)
    ("batches", "medium", "ALTER TABLE batches ADD COLUMN medium TEXT"),  # roll | sheet:<format> (print book)
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit; use explicit transactions
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.executescript(SCHEMA)
    for table, column, sql in MIGRATIONS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(sql)
    # reprints made before reprint_from existed: the source is in their note «Nachdruck von <id>[: reason]»
    conn.execute("""UPDATE items SET reprint_from = CASE WHEN instr(substr(note, 15), ':') > 0
                        THEN substr(note, 15, instr(substr(note, 15), ':') - 1) ELSE substr(note, 15) END
                    WHERE reprint_of IS NOT NULL AND reprint_from IS NULL AND note LIKE 'Nachdruck von %'""")
    return conn


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
