"""Order intake from the inbox folder.

Contract with the shop (or whatever drops orders):
  1. copy the image into the inbox:          A1042-1.tif
  2. THEN write the order file, ideally as a temp name and rename it at the end:
                                             A1042-1.json
     {
       "order_id": "A1042",
       "item_id":  "A1042-1",          # unique per print item; letters, digits, . _ -
       "image":    "A1042-1.tif",      # file name in the same folder
       "width_mm": 300, "height_mm": 400,
       "paper":    "hfa-photorag-308", # id from papers.toml
       "fit":      "fill",             # fill = crop to size (default), fit = whole picture, white border
       "border_mm": 0,                 # optional white border inside the print size
       "crop": {"x": 0.1, "y": 0, "w": 0.8, "h": 1},  # optional, fractions of the (EXIF-rotated) image;
                                       # the part that fills the picture area. Missing = centred
       "copies":   1,
       "auto_orient": false,           # optional: true = turn the format to match the picture
       "due": "2027-01-09",            # optional: pickup date, printed at the latest due_margin_days before
       "label": "Anna Muster",         # optional: printed outside the crop marks, e.g. the customer
       "created_at": "2026-12-17T10:00:00Z"   # optional, default: now
     }
Because the JSON comes last, a half-copied image is never picked up.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from PIL import Image

from . import db
from . import colorpipe  # noqa: F401  (raises Pillow's pixel limit for large prints)
from .config import Config

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SETTLE_SECONDS = 5
IMAGE_WAIT_HOURS = 24  # Google Drive may deliver the JSON before the image


class Pending(Exception):
    """Not ready yet; look again next run."""


class Reject(ValueError):
    pass


@dataclass
class IntakeResult:
    accepted: list[str]
    rejected: list[tuple[str, str]]


def _usable_width(cfg: Config, paper_id: str) -> float:
    return cfg.paper(paper_id).roll_width_mm - 2 * cfg.layout.side_margin_mm


def _validate(cfg: Config, conn: sqlite3.Connection, order: dict, inbox: Path) -> dict:
    for key in ("order_id", "item_id", "image", "width_mm", "height_mm", "paper"):
        if key not in order:
            raise Reject(f"Feld '{key}' fehlt")
    item_id = str(order["item_id"])
    if not SAFE_ID.match(item_id):
        raise Reject(f"item_id '{item_id}' enthält unerlaubte Zeichen")
    image_name = str(order["image"])
    if Path(image_name).name != image_name:
        raise Reject("image darf nur ein Dateiname sein, kein Pfad")
    image_path = inbox / image_name
    if not image_path.is_file():
        raise Pending(f"Bilddatei '{image_name}' fehlt")
    if order["paper"] not in cfg.papers:
        raise Reject(f"Unbekanntes Papier '{order['paper']}'")
    fit = order.get("fit", "fill")
    if fit not in ("fill", "fit"):
        raise Reject("fit muss 'fill' oder 'fit' sein")
    try:
        w, h = float(order["width_mm"]), float(order["height_mm"])
        copies = int(order.get("copies", 1))
    except (TypeError, ValueError):
        raise Reject("width_mm/height_mm/copies sind keine Zahlen") from None
    if w <= 0 or h <= 0 or not 1 <= copies <= 100:
        raise Reject("Ungültige Grösse oder Anzahl")

    if not cfg.paper(order["paper"]).roll:            # sheets only: printed at the station
        from . import manual
        if not manual.sheet_size_ok(cfg, w, h):
            raise Reject(f"{w:g}x{h:g} mm ist kleiner als das kleinste Einzelblatt "
                         f"({manual.sheet_min_text(cfg)}): auf {order['paper']} nicht bestellbar")
        if manual.sheet_for(cfg, order["paper"], w, h) is None:
            raise Reject(f"{w:g}x{h:g} mm passt auf kein Einzelblatt des Druckers")
    else:
        usable = _usable_width(cfg, order["paper"])
        smaller = min(w, h) if cfg.layout.allow_rotation else w
        if smaller > usable:
            raise Reject(f"{w:g}x{h:g} mm passt nicht auf die Rolle (nutzbar {usable:g} mm)")
        if max(w, h) > cfg.layout.max_length_mm - cfg.layout.lead_margin_mm - cfg.layout.trail_margin_mm:
            raise Reject("Länger als die maximale Batch-Länge")

    try:
        with Image.open(image_path) as im:
            px_w, px_h = im.size
            mode, has_icc = im.mode, bool(im.info.get("icc_profile"))
            orientation = im.getexif().get(0x0112, 1)
    except Exception as exc:  # Pillow raises many different types for broken files
        raise Reject(f"Bild lässt sich nicht öffnen: {exc}") from None
    if orientation in (5, 6, 7, 8):
        px_w, px_h = px_h, px_w
    if mode == "CMYK" and not has_icc:
        raise Reject("CMYK-Datei ohne eingebettetes ICC-Profil")

    try:
        border = float(order.get("border_mm") or 0)
    except (TypeError, ValueError):
        raise Reject("border_mm ist keine Zahl") from None
    if border < 0 or min(w, h) - 2 * border < 20:
        raise Reject("Weisser Rand zu breit für dieses Format")

    crop = order.get("crop")
    if crop is not None:
        if fit != "fill":
            raise Reject("crop geht nur mit fit 'fill'")
        try:
            cx, cy, cw, ch = (float(crop[k]) for k in ("x", "y", "w", "h"))
        except (TypeError, ValueError, KeyError):
            raise Reject("crop braucht x, y, w, h als Zahlen zwischen 0 und 1") from None
        eps = 1e-3
        if not (-eps <= cx and -eps <= cy and cw > 0 and ch > 0 and cx + cw <= 1 + eps and cy + ch <= 1 + eps):
            raise Reject("crop liegt ausserhalb des Bildes")
        crop = {"x": max(cx, 0.0), "y": max(cy, 0.0), "w": min(cw, 1.0), "h": min(ch, 1.0)}

    note = None
    if order.get("auto_orient") and crop is None and w != h and px_w != px_h and (px_w > px_h) != (w > h):
        w, h = h, w
        note = "Format an Bildausrichtung angepasst"
    inner_w, inner_h = w - 2 * border, h - 2 * border
    src_w, src_h = (px_w * crop["w"], px_h * crop["h"]) if crop else (px_w, px_h)
    dpi_w, dpi_h = src_w / (inner_w / 25.4), src_h / (inner_h / 25.4)
    # fill (cover): the side that is cut least limits the resolution; fit (contain): the other one
    eff_dpi = min(dpi_w, dpi_h) if fit == "fill" else max(dpi_w, dpi_h)
    if eff_dpi < cfg.layout.min_effective_dpi:
        raise Reject(f"Auflösung zu gering: {int(eff_dpi)} dpi (min. {cfg.layout.min_effective_dpi})")

    ids = [item_id] if copies == 1 else [f"{item_id}-k{n}" for n in range(1, copies + 1)]
    for iid in ids:
        if conn.execute("SELECT 1 FROM items WHERE item_id=?", (iid,)).fetchone():
            raise Reject(f"item_id '{iid}' gibt es schon (doppelt gesendet?)")

    due = order.get("due") or None
    if due is not None:
        try:
            due = date.fromisoformat(str(due)).isoformat()
        except ValueError:
            raise Reject("due ist kein Datum wie 2027-01-09") from None

    label = order.get("label")
    if label is not None and not isinstance(label, str):
        raise Reject("label muss Text sein")
    label = " ".join((label or "").split())[:80] or None

    created = order.get("created_at") or db.now_iso()
    try:
        db.parse_iso(created)
    except ValueError:
        raise Reject("created_at ist kein ISO-Datum") from None

    return dict(order_id=str(order["order_id"]), item_id=item_id, ids=ids, image_path=image_path,
                paper_id=order["paper"], width_mm=w, height_mm=h, fit=fit, source_dpi=eff_dpi,
                border_mm=border, crop=json.dumps(crop) if crop else None, created_at=created, note=note,
                due=due, label=label)


def _reject(cfg: Config, json_path: Path, image_name: str | None, reason: str) -> None:
    dest = cfg.paths.rejected
    dest.mkdir(parents=True, exist_ok=True)
    for p in (json_path, cfg.paths.inbox / image_name if image_name else None):
        if p is not None and p.is_file():
            target = dest / p.name
            if target.exists():
                target = dest / f"{p.stem}.{int(time.time())}{p.suffix}"
            shutil.move(str(p), target)
    (dest / f"{json_path.stem}.reason.txt").write_text(reason + "\n", encoding="utf-8")


def run(cfg: Config, conn: sqlite3.Connection) -> IntakeResult:
    inbox = cfg.paths.inbox
    inbox.mkdir(parents=True, exist_ok=True)
    result = IntakeResult(accepted=[], rejected=[])

    for json_path in sorted(inbox.glob("*.json")):
        if time.time() - json_path.stat().st_mtime < SETTLE_SECONDS:
            continue  # still being written
        image_name = None
        try:
            try:
                order = json.loads(json_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise Reject(f"JSON ungültig: {exc}") from None
            if not isinstance(order, dict):
                raise Reject("JSON muss ein Objekt sein")
            image_name = order.get("image") if isinstance(order.get("image"), str) else None
            if image_name and Path(image_name).name != image_name:
                image_name = None  # never move files from outside the inbox
            v = _validate(cfg, conn, order, inbox)
        except Pending as exc:
            if time.time() - json_path.stat().st_mtime < IMAGE_WAIT_HOURS * 3600:
                continue
            _reject(cfg, json_path, image_name, f"{exc} (nach {IMAGE_WAIT_HOURS} Stunden)")
            result.rejected.append((json_path.name, str(exc)))
            continue
        except Reject as exc:
            _reject(cfg, json_path, image_name, str(exc))
            result.rejected.append((json_path.name, str(exc)))
            continue

        store = cfg.paths.store / v["item_id"]
        store.mkdir(parents=True, exist_ok=True)
        stored_image = store / v["image_path"].name
        # copy, record, then delete: a crash at any point leaves a consistent state
        shutil.copy2(v["image_path"], stored_image)
        now = db.now_iso()
        conn.execute("BEGIN")
        for iid in v["ids"]:
            conn.execute(
                "INSERT INTO items(item_id, order_id, paper_id, width_mm, height_mm, fit, border_mm, crop,"
                " image_path, source_dpi, status, created_at, ingested_at, note, due, label)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)",
                (iid, v["order_id"], v["paper_id"], v["width_mm"], v["height_mm"], v["fit"], v["border_mm"],
                 v["crop"], str(stored_image), v["source_dpi"], v["created_at"], now, v["note"], v["due"], v["label"]),
            )
        conn.execute("COMMIT")
        shutil.copy2(json_path, store / json_path.name)
        json_path.unlink()
        v["image_path"].unlink()
        result.accepted.extend(v["ids"])

    return result
