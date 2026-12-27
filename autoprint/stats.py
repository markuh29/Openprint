"""Print book («Druckbuch»): what was printed per month, for the admin's «Abgeschlossen» tab.

Counts every print that came out (shop orders, reprints, event prints), by size, paper and medium
(roll or single sheet), and what was used: roll length per paper, sheets per format. Months are
local time, by when the batch was sent to the printer.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from . import db, stock
from .config import Config


def _month(iso: str) -> str:
    return db.parse_iso(iso).astimezone().strftime("%Y-%m")


def _origin(order_id: str) -> str:
    return "events" if order_id.startswith("manuell-") else "local" if order_id.startswith("lokal-") else "shop"


def size_label(w: float, h: float) -> str:
    a, b = sorted([w, h])
    return f"{a / 10:g} × {b / 10:g} cm"


def months(cfg: Config, conn: sqlite3.Connection) -> list[dict]:
    """One entry per month with prints, newest first."""
    book: dict[str, dict] = {}

    def month(key: str) -> dict:
        if key not in book:
            book[key] = {"month": key, "prints": 0, "shop": 0, "events": 0, "local": 0, "reprints": 0, "area_mm2": 0.0,
                         "roll": 0, "sheet": 0, "sizes": defaultdict(lambda: {"roll": 0, "sheet": 0}),
                         "papers": defaultdict(lambda: {"roll": 0, "sheet": 0}),
                         "roll_mm": defaultdict(float), "maintenance_mm": 0.0,
                         "sheets_used": defaultdict(int),
                         # rappen: what the paper and the ink of these batches cost (costs.book)
                         "paper_cents": 0.0, "ink_cents": 0.0, "ink_ml": 0.0, "maintenance_cents": 0.0,
                         "cost": {"shop": 0.0, "events": 0.0, "local": 0.0}, "unpriced": 0, "no_ink": 0}
        return book[key]

    rows = conn.execute("SELECT i.order_id, i.paper_id, i.width_mm, i.height_mm, i.reprint_of,"
                        " b.medium, COALESCE(b.sent_at, b.created_at) AS at"
                        " FROM items i JOIN batches b ON b.batch_id = i.batch_id WHERE i.status = 'printed'")
    for r in rows:
        m = month(_month(r["at"]))
        kind = "sheet" if (r["medium"] or "").startswith("sheet") else "roll"
        m["prints"] += 1
        m[kind] += 1
        m[_origin(r["order_id"])] += 1
        m["reprints"] += 1 if r["reprint_of"] else 0
        m["area_mm2"] += r["width_mm"] * r["height_mm"]
        m["sizes"][tuple(sorted([r["width_mm"], r["height_mm"]]))][kind] += 1
        m["papers"][r["paper_id"]][kind] += 1
    shares: dict[str, dict] = defaultdict(lambda: defaultdict(float))     # batch -> printed area per origin
    for r in conn.execute("SELECT batch_id, order_id, width_mm * height_mm AS area FROM items WHERE batch_id IS NOT NULL"):
        shares[r["batch_id"]][_origin(r["order_id"])] += r["area"]
    for b in conn.execute("SELECT batch_id, paper_id, medium, length_mm, paper_cents, ink_cents, ink_ml, COALESCE(sent_at, created_at) AS at"
                          " FROM batches WHERE status = 'sent'"):
        m = month(_month(b["at"]))
        medium = b["medium"] or "roll"
        cents = (b["paper_cents"] or 0) + (b["ink_cents"] or 0)
        m["paper_cents"] += b["paper_cents"] or 0
        m["ink_cents"] += b["ink_cents"] or 0
        m["ink_ml"] += b["ink_ml"] or 0
        m["unpriced"] += b["paper_cents"] is None
        area = sum(shares[b["batch_id"]].values()) if b["batch_id"] in shares else 0
        if area:
            m["no_ink"] += b["ink_cents"] is None
            for origin, part in shares[b["batch_id"]].items():
                m["cost"][origin] += cents * part / area
        else:
            m["maintenance_cents"] += cents
        if medium.startswith("sheet:"):
            m["sheets_used"][(b["paper_id"], medium[6:])] += 1
        elif b["batch_id"].endswith("_duesenpflege"):
            m["maintenance_mm"] += b["length_mm"] or 0
        else:
            m["roll_mm"][b["paper_id"]] += b["length_mm"] or 0

    def name(pid: str) -> str:
        return cfg.papers[pid].name if pid in cfg.papers else pid

    out = []
    for key in sorted(book, reverse=True):
        m = book[key]
        out.append({
            **{k: m[k] for k in ("month", "prints", "shop", "events", "local", "reprints", "roll", "sheet")},
            "area_m2": round(m["area_mm2"] / 1e6, 2),
            **{k: round(m[k]) for k in ("paper_cents", "ink_cents", "maintenance_cents")}, "ink_ml": round(m["ink_ml"], 1),
            "cost_cents": {k: round(v) for k, v in m["cost"].items()}, "unpriced": m["unpriced"], "no_ink": m["no_ink"],
            "sizes": [{"label": size_label(*s), "w": s[0], "h": s[1], **v, "total": v["roll"] + v["sheet"]}
                      for s, v in sorted(m["sizes"].items(), key=lambda x: x[0][0] * x[0][1])],
            "papers": sorted(({"paper": p, "name": name(p), **v, "total": v["roll"] + v["sheet"]}
                              for p, v in m["papers"].items()), key=lambda x: -x["total"]),
            "roll_used": sorted(({"paper": p, "name": name(p), "mm": round(mm)} for p, mm in m["roll_mm"].items()),
                                key=lambda x: -x["mm"]),
            "maintenance_mm": round(m["maintenance_mm"]),
            "sheets_used": sorted(({"paper": p, "name": name(p), "format": f, "format_name": stock._format_name(cfg, f),
                                    "count": n} for (p, f), n in m["sheets_used"].items()), key=lambda x: -x["count"]),
        })
    return out


def csv_rows(cfg: Config, conn: sqlite3.Connection, month: str | None = None) -> list[list]:
    """Flat table for a spreadsheet: month, size, paper, medium, prints."""
    out = [["Monat", "Grösse", "Papier", "Medium", "Drucke"]]
    rows = conn.execute("SELECT i.paper_id, i.width_mm, i.height_mm, b.medium, COALESCE(b.sent_at, b.created_at) AS at"
                        " FROM items i JOIN batches b ON b.batch_id = i.batch_id WHERE i.status = 'printed'")
    counts: dict[tuple, int] = defaultdict(int)
    for r in rows:
        key = _month(r["at"])
        if month and key != month:
            continue
        medium = r["medium"] or "roll"
        medium_text = "Rolle" if not medium.startswith("sheet:") else f"Einzelblatt {stock._format_name(cfg, medium[6:])}"
        paper = cfg.papers[r["paper_id"]].name if r["paper_id"] in cfg.papers else r["paper_id"]
        counts[(key, size_label(r["width_mm"], r["height_mm"]), paper, medium_text)] += 1
    out += [[*k, n] for k, n in sorted(counts.items(), key=lambda x: (x[0][0], x[0][2], x[0][1]), reverse=False)]
    return out
