"""Largest print size per paper («Obergrenze»), the same for every way in: shop, guests, events and
the import at the printer PC.

A size is [short, long] in mm; a print may lie either way. Three limits apply, the smallest wins:
- what the roll (or the largest sheet) and the longest sheet of the printer allow (physical),
- the admin's limit per paper, written online to steuerung/grenzen.json and read by config.load,
- for an event its own limit (job submit.limits).
The print intake does not check the admin's limit: an order paid before it was lowered is printed.
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config

FILE = "grenzen.json"
MIN_MM = 50            # smallest free size
SLACK_MM = 1.0


def clean(size) -> list[float] | None:
    """[a, b] from a page or a file → [short, long]; None = no limit. ValueError if it is neither."""
    if size in (None, "", []):
        return None
    try:
        a, b = sorted(round(float(v), 1) for v in size)
    except (TypeError, ValueError):
        raise ValueError("Obergrenze: bitte zwei Zahlen") from None
    if not (math.isfinite(a) and math.isfinite(b)) or a < MIN_MM or b > 20_000:
        raise ValueError(f"Obergrenze: mindestens {MIN_MM / 10:g} × {MIN_MM / 10:g} cm")
    return [a, b]


def read(control: Path) -> dict[str, list[float]]:
    path = control / FILE
    if not path.is_file():
        return {}
    out = {}
    try:
        for pid, size in json.loads(path.read_text(encoding="utf-8")).items():
            if clean(size):
                out[pid] = clean(size)
    except (OSError, ValueError, AttributeError) as exc:
        logging.getLogger("autoprint").warning("%s ignoriert: %s", path, exc)
        return {}
    return out


def write(cfg: Config, sizes: dict) -> None:
    """Take the admin's limits: {paper: [a, b] or None}; papers not named keep theirs."""
    new = {**cfg.print_limits, **{pid: clean(s) for pid, s in sizes.items() if pid in cfg.papers}}
    new = {pid: s for pid, s in new.items() if s}
    if new == cfg.print_limits:
        return
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    tmp = cfg.paths.control / (FILE + ".tmp")
    tmp.write_text(json.dumps(new, indent=1), encoding="utf-8")
    os.replace(tmp, cfg.paths.control / FILE)
    cfg.print_limits = new


def physical(cfg: Config, paper_id: str) -> list[float]:
    p, lay = cfg.papers[paper_id], cfg.layout
    if p.roll:
        return sorted([p.roll_width_mm - 2 * lay.side_margin_mm, lay.max_length_mm - lay.lead_margin_mm - lay.trail_margin_mm])
    spec = cfg.model.sheets if cfg.model else None
    return sorted([spec.width_max_mm, spec.length_max_mm]) if spec else [0.0, 0.0]


def largest(cfg: Config, paper_id: str, event=None) -> list[float]:
    sizes = [s for s in (physical(cfg, paper_id), cfg.print_limits.get(paper_id), event) if s]
    return [min(s[0] for s in sizes), min(s[1] for s in sizes)]


def problem(cfg: Config, paper_id: str, w: float, h: float, event=None) -> str | None:
    """Why this size is too large, or None."""
    a, b = largest(cfg, paper_id, event)
    if min(w, h) <= a + SLACK_MM and max(w, h) <= b + SLACK_MM:
        return None
    return f"Zu gross: {cfg.papers[paper_id].name} gibt es bis {a / 10:g} × {b / 10:g} cm"
