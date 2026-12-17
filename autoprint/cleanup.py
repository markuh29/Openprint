"""Delete old files from the shared folder so Google Drive does not fill up.

Also deletes old manual jobs in the local folder (manual.cleanup).
Never deleted: anything of a batch that is not finished ('unknown' needs a human),
originals of items that are not printed yet, and anything outside the configured folders.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import Config

log = logging.getLogger("autoprint")
DAY = 86400


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return path.resolve() != root.resolve()
    except ValueError:
        return False


def _remove(path: Path, root: Path, dry: bool, removed: list[str]) -> None:
    if not path.exists() or not _inside(path, root):
        return
    removed.append(str(path))
    if dry:
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def _age_days(when: str | None, now: datetime) -> float:
    return (now - db.parse_iso(when)).total_seconds() / DAY if when else 0.0


def run(cfg: Config, conn: sqlite3.Connection, dry: bool = False, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    c, paths = cfg.cleanup, cfg.paths
    removed: list[str] = []

    # Batches with a database entry
    known = set()
    for b in conn.execute("SELECT batch_id, status, created_at, sent_at FROM batches"):
        known.add(b["batch_id"])
        if c.batches_days and b["status"] in ("sent", "failed", "discarded") \
                and _age_days(b["sent_at"] or b["created_at"], now) > c.batches_days:
            _remove(paths.batches / b["batch_id"], paths.batches, dry, removed)

    # Trial layouts (preview command, shop) have no database entry: go by file age
    if c.previews_days and paths.batches.is_dir():
        for folder in paths.batches.iterdir():
            if folder.name.startswith("vorschau_") and folder.name not in known \
                    and time.time() - folder.stat().st_mtime > c.previews_days * DAY:
                _remove(folder, paths.batches, dry, removed)

    # Originals: one folder per order item; copies share it. Only if every row using it is printed.
    if c.originals_days:
        folders: dict[Path, list[sqlite3.Row]] = {}
        for r in conn.execute("SELECT i.item_id, i.status, i.image_path, b.sent_at FROM items i"
                              " LEFT JOIN batches b ON b.batch_id = i.batch_id"):
            folders.setdefault(Path(r["image_path"]).parent, []).append(r)
        for folder, rows in folders.items():
            if all(r["status"] == "printed" and _age_days(r["sent_at"], now) > c.originals_days for r in rows):
                before = len(removed)
                _remove(folder, paths.store, dry, removed)
                if len(removed) > before and not dry:
                    conn.executemany("UPDATE items SET note='Original gelöscht' WHERE item_id=?",
                                     [(r["item_id"],) for r in rows])

    for root, days in ((paths.rejected, c.rejected_days), (paths.uploads, c.uploads_days)):
        if days and root.is_dir():
            for entry in root.iterdir():
                if time.time() - entry.stat().st_mtime > days * DAY:
                    _remove(entry, root, dry, removed)

    from . import manual                       # manual jobs on the printer PC (local folder)
    manual.cleanup(cfg, conn, dry, removed)

    for path in removed:
        log.info("%s %s", "Würde löschen:" if dry else "Gelöscht:", path)
    return removed
