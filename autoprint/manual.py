"""Events and other prints outside the shop («Anlässe»).

Online (the admin of the shop, later the hosted tool):
- A job (e.g. one event) collects photos: uploaded by admins, or handed in by guests with the
  event's code from their own phones (submissions). Each photo gets a size, a paper, a count and
  whether it goes on the roll or on a single sheet, every photo its own.
- Roll prints go into the roll pool. They wait until the print master starts a roll print for a
  paper; then all waiting roll prints of that paper, from all jobs, are arranged together
  automatically (nesting), so the roll is used as well as possible.
- Single sheets (A4 … A1, own sizes, borderless) are laid out on a snap grid, by hand or
  automatically, and released one by one by the print master.

At the printer (printer PC, «Druckstation» in its interface):
- Released work arrives through the shared folder. The station shows exactly what will be
  printed (photos, sizes, who, paper) and what to load (which roll, which sheet), and prints only
  after someone there confirms it. The result goes back to the online tool.

Files, one writer each (Google Drive must never merge two writers):
  shared  manuell/<job>/            job.json, originals, previews       written online
  shared  steuerung/manuell/<id>.json  released work («Freigabe»)       written online
  shared  status/manuell/<id>.json  what became of it                   written by the printer PC
  local   druckstation.json         the queue at the printer            printer PC

Printed prints go straight into a batch (batched -> printed), never into the queue of the
automatic print runs; if sending fails they are removed again.

All lengths in mm. A print on a sheet: x, y = top left of its trim box from the top left of the
page; w, h = its size in the photo's orientation; rot = turned by 90° on the page.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import backends, colorpipe, costs, db, limits, planner, quality, render, runner, stock
from .config import Config
from .nesting import DoesNotFit, Packing, Placement, Rect, pack
from .planner import Plan, loaded_paper

log = logging.getLogger("autoprint")

MAX_UPLOAD_BYTES = 400 * 1024 * 1024
GUEST_MAX_BYTES = 80 * 1024 * 1024
GUEST_MAX_FILES = 40           # per submission
GUEST_MAX_COPIES = 20
MAX_PHOTOS = 1000
MAX_ITEMS = 500
MAX_SHEETS = 100
THUMB_PX = 900
JOB_ID = re.compile(r"^\d{6}-[a-z0-9]{4}$")
SHEET_ID = re.compile(r"^b\d+$")
ENTRY_ID = re.compile(r"^M[0-9a-f]{14}$")
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
EPS = 0.05
OPEN, ACTIVE = ("wartet",), ("bestätigt", "druckt")
FINISHED = ("gedruckt", "fehler", "unklar", "abgebrochen")


class ManualError(ValueError):
    pass


class Conflict(ManualError):
    """The layout was changed meanwhile (another device, a submission): reload."""


# ---------------------------------------------------------------- locking and storage

@contextmanager
def _file_lock(path: Path, timeout: float = 20.0):
    lock = path.parent / (path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 60:      # left behind by a crash
                    lock.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() > deadline:
                raise ManualError("Gerade beschäftigt, bitte nochmals versuchen") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _dir(cfg: Config, job_id: str) -> Path:
    if not JOB_ID.match(str(job_id)):
        raise ManualError("Unbekannter Auftrag")
    return cfg.paths.manual / job_id


def _first_paper(cfg: Config) -> str:
    return cfg.printer.default_paper if cfg.printer.default_paper in cfg.papers else next(iter(cfg.papers))


def _first_format(cfg: Config) -> str | None:
    spec = cfg.model.sheets if cfg.model else None
    if not spec or not spec.formats:
        return None
    return "a4" if spec.format("a4") else spec.formats[0].id


def _normalize(cfg: Config, job: dict) -> dict:
    """Fill in what older job files lack."""
    job.setdefault("layout_rev", 0)
    job.setdefault("options", {"marks": True, "labels": True, "gutter_mm": cfg.layout.gutter_mm, "snap_mm": 5})
    job.setdefault("photos", [])
    job.setdefault("pool", [])
    job.setdefault("sheets", [])
    job.setdefault("submissions", [])
    job.setdefault("releases", [])
    job.setdefault("previews", [])
    job.setdefault("submit", {})
    job["submit"] = {"open": False, "code": None, "papers": None, "sizes": None, "kind": "roll",
                     "limits": {}, "free_size": True,
                     # pay: do guests who are not community members pay? None = not decided (free, income by hand);
                     # margin: 0 = what the print costs … 100 = the normal price (shop/costs.event_price)
                     "pay": None, "margin": 100, **job["submit"]}
    for key in ("next_sheet", "next_pool"):
        job.setdefault(key, 1)
    job.setdefault("next_photo", 1 + max((int(p["id"][1:]) for p in job["photos"]), default=0))
    medium = job.get("medium") or {}
    job["medium"] = {"kind": "sheet", "paper": None, "format": medium.get("format") or _first_format(cfg),
                     "width_mm": medium.get("width_mm"), "height_mm": medium.get("height_mm"), "length_mm": None,
                     "borderless": bool(medium.get("borderless"))}
    sheets = []
    for s in job["sheets"]:
        m = s.get("medium") or {}
        if m.get("kind") != "sheet":              # roll sections of older versions: back into the pool
            continue
        m.setdefault("borderless", False)
        if m.get("paper") not in cfg.papers:
            m["paper"] = _first_paper(cfg)
        sheets.append({"id": s.get("id") or f"b{job['next_sheet']}", "medium": m, "items": s.get("items", [])})
    job["sheets"] = sheets
    for s in sheets:
        job["next_sheet"] = max(job["next_sheet"], int(s["id"][1:]) + 1)
    return job


def load_job(cfg: Config, job_id: str) -> dict:
    path = _dir(cfg, job_id) / "job.json"
    if not path.is_file():
        raise ManualError("Auftrag nicht gefunden")
    return _normalize(cfg, json.loads(path.read_text(encoding="utf-8")))


def save_job(cfg: Config, job: dict) -> None:
    job["updated_at"] = db.now_iso()
    _write_json(_dir(cfg, job["id"]) / "job.json", job)


@contextmanager
def editing(cfg: Config, job_id: str, layout: bool = False):
    """Read, change and save a job under its lock. layout: sheets or pool change (pages reload)."""
    with _file_lock(_dir(cfg, job_id) / "job.json"):
        job = load_job(cfg, job_id)
        yield job
        if layout:
            job["layout_rev"] += 1
        save_job(cfg, job)


def _new_sheet(job: dict, medium: dict) -> dict:
    sheet = {"id": f"b{job['next_sheet']}", "medium": {**medium, "kind": "sheet"}, "items": []}
    job["next_sheet"] += 1
    return sheet


def new_job(cfg: Config, name: str) -> dict:
    name = " ".join(str(name or "").split())[:80] or "Anlass"
    cfg.paths.manual.mkdir(parents=True, exist_ok=True)
    while True:
        job_id = datetime.now().strftime("%y%m%d") + "-" + "".join(
            secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(4))
        try:
            (cfg.paths.manual / job_id).mkdir()
            break
        except FileExistsError:
            continue
    job = _normalize(cfg, {"id": job_id, "name": name, "created_at": db.now_iso(), "updated_at": db.now_iso()})
    save_job(cfg, job)
    log.info("Anlass %s angelegt: %s", job_id, name)
    return job


def list_jobs(cfg: Config) -> list[dict]:
    out = []
    if cfg.paths.manual.is_dir():
        for folder in cfg.paths.manual.iterdir():
            if JOB_ID.match(folder.name) and (folder / "job.json").is_file():
                try:
                    job = load_job(cfg, folder.name)
                except (ValueError, OSError):
                    continue
                out.append({"id": job["id"], "name": job["name"], "updated_at": job["updated_at"],
                            "photos": len(job["photos"]), "pool": sum(1 for p in job["pool"] if not p.get("release")),
                            "sheets": len(job["sheets"]), "open": job["submit"]["open"],
                            "waiting": sum(1 for p in job["photos"] if p.get("request") and not p.get("placed")
                                           and ask_state(job, p["request"]) != "no")})
    return sorted(out, key=lambda j: j["updated_at"], reverse=True)


def delete_job(cfg: Config, conn: sqlite3.Connection | None, job_id: str) -> None:
    folder = _dir(cfg, job_id)
    job = load_job(cfg, job_id)
    res = results(cfg)
    if any(res.get(r["id"], {}).get("status") not in FINISHED for r in job["releases"]):
        raise ManualError("Freigegebene Drucke dieses Anlasses sind noch nicht fertig")
    if conn is not None:
        waiting = conn.execute("SELECT COUNT(*) FROM items WHERE status IN ('queued','batched','held')"
                               " AND image_path LIKE ?", (str(folder) + os.sep + "%",)).fetchone()[0]
        if waiting:
            raise ManualError("Ein Nachdruck aus diesem Anlass wartet noch: erst danach löschen")
    shutil.rmtree(folder, ignore_errors=True)
    log.info("Anlass %s gelöscht", job_id)


# ---------------------------------------------------------------- photos

def _store_photo(cfg: Config, job_id: str, filename: str, stream, length: int, max_bytes: int) -> dict:
    """Write an upload into the job folder and make its preview; returns the photo (not yet in the job)."""
    ext = Path(str(filename)).suffix.lower()
    if not colorpipe.accepts(filename):
        raise ManualError(f"{filename}: nur {colorpipe.formats_text()}")
    if not 0 < length <= max_bytes:
        raise ManualError(f"{filename}: Datei leer oder grösser als {max_bytes // (1024 * 1024)} MB")
    with editing(cfg, job_id) as job:                 # reserve the number under the lock
        if len(job["photos"]) >= MAX_PHOTOS:
            raise ManualError(f"Höchstens {MAX_PHOTOS} Fotos pro Anlass")
        pid = f"p{job['next_photo']}"
        job["next_photo"] += 1
    folder = _dir(cfg, job_id)
    path, tmp = folder / f"{pid}{ext}", folder / f"{pid}.upload"
    left = length
    with tmp.open("wb") as fh:
        while left > 0:
            chunk = stream.read(min(left, 1 << 20))
            if not chunk:
                break
            fh.write(chunk)
            left -= len(chunk)
    if left:
        tmp.unlink(missing_ok=True)
        raise ManualError(f"{filename}: Upload abgebrochen")
    try:
        thumb, info = colorpipe.preview(tmp, THUMB_PX)     # also refuses CMYK without a profile
        thumb.save(folder / f"{pid}_thumb.jpg", "JPEG", quality=82)
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for broken files
        tmp.unlink(missing_ok=True)
        raise ManualError(f"{filename}: Bild lässt sich nicht öffnen ({colorpipe.reason(exc)})") from None
    os.replace(tmp, path)
    return {"id": pid, "file": path.name, "name": Path(str(filename)).name[:120],
            "px_w": info.width, "px_h": info.height, "color": info.color}


def add_photo(cfg: Config, job_id: str, filename: str, stream, length: int) -> dict:
    photo = _store_photo(cfg, job_id, filename, stream, length, MAX_UPLOAD_BYTES)
    with editing(cfg, job_id) as job:
        job["photos"].append(photo)
    return photo


def remove_photo(cfg: Config, job_id: str, photo_id: str) -> dict:
    with editing(cfg, job_id, layout=True) as job:
        photo = _photo(job, photo_id)
        if any(p["photo"] == photo_id and p.get("release") for p in job["pool"]):
            raise ManualError("Das Foto ist für einen Rollendruck freigegeben")
        job["photos"] = [p for p in job["photos"] if p["id"] != photo_id]
        job["pool"] = [p for p in job["pool"] if p["photo"] != photo_id]
        for s in job["sheets"]:
            s["items"] = [i for i in s["items"] if i["photo"] != photo_id]
        for sub in job["submissions"]:
            sub["photos"] = [p for p in sub["photos"] if p != photo_id]
    _delete_files(cfg, job, [photo])
    return job


def _delete_files(cfg: Config, job: dict, photos: list[dict]) -> None:
    """Photos of released work stay on disk until the job is deleted (printing, reprints)."""
    folder = _dir(cfg, job["id"])
    keep = {p for r in job["releases"] for p in r.get("photos", [])}
    for photo in photos:
        if photo["id"] not in keep:
            (folder / f"{photo['id']}_thumb.jpg").unlink(missing_ok=True)
            (folder / photo["file"]).unlink(missing_ok=True)


def _photo(job: dict, photo_id: str) -> dict:
    for p in job["photos"]:
        if p["id"] == photo_id:
            return p
    raise ManualError("Foto nicht gefunden")


def thumb_path(cfg: Config, job_id: str, photo_id: str) -> Path:
    if not re.match(r"^p\d+$", str(photo_id)):
        raise ManualError("Foto nicht gefunden")
    return _dir(cfg, job_id) / f"{photo_id}_thumb.jpg"


def effective_dpi(photo: dict, item: dict) -> float:
    border = float(item.get("border_mm") or 0)
    crop = item.get("crop") or {"w": 1.0, "h": 1.0}
    w, h = max(item["w"] - 2 * border, 1.0), max(item["h"] - 2 * border, 1.0)
    dpi_w, dpi_h = photo["px_w"] * crop["w"] / (w / 25.4), photo["px_h"] * crop["h"] / (h / 25.4)
    return min(dpi_w, dpi_h) if item.get("fit", "fill") == "fill" else max(dpi_w, dpi_h)


def _num(value, low: float, high: float, what: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ManualError(f"{what}: bitte eine Zahl") from None
    if not math.isfinite(v) or not low <= v <= high:
        raise ManualError(f"{what}: {low:g} bis {high:g}")
    return round(v, 1)


def _oriented(photo: dict, w, h, keep: bool = False) -> tuple[float, float]:
    """The size turned to the photo's orientation (a landscape photo gets a landscape print).
    keep: the orientation was chosen (guests crop their photo in the editor)."""
    w, h = _num(w, 10, 3000, "Breite"), _num(h, 10, 3000, "Höhe")
    if not keep and (photo["px_w"] > photo["px_h"]) != (w > h) and w != h and photo["px_w"] != photo["px_h"]:
        w, h = h, w
    return w, h


# ---------------------------------------------------------------- roll: the pool

def borderless_ok(cfg: Config, medium: dict) -> bool:
    """Can the printer print this medium borderless (printer.toml)?"""
    if not cfg.model:
        return False
    if medium["kind"] == "sheet":
        return bool(cfg.model.sheets and cfg.model.sheets.borderless)
    paper = cfg.papers.get(medium.get("paper"))
    return bool(paper) and paper.roll and any(abs(paper.roll_width_mm - w) < 0.5 for w in cfg.model.borderless_roll_widths_mm)


def _check_roll_item(cfg: Config, item: dict) -> None:
    paper = cfg.paper(item["paper"])
    lay = cfg.layout
    if not paper.roll:
        raise ManualError(f"{paper.name} gibt es nur als Einzelblatt, nicht auf der Rolle")
    if item.get("borderless"):
        if not borderless_ok(cfg, {"kind": "roll", "paper": paper.id}):
            raise ManualError(f"Randlos geht nicht auf einer Rolle von {paper.roll_width_mm:g} mm (printer.toml)")
        if not any(abs(s - paper.roll_width_mm) < 0.5 for s in (item["w"], item["h"])):
            raise ManualError(f"Randlos auf der Rolle: eine Seite muss {paper.roll_width_mm:g} mm sein (Rollenbreite)")
        return
    usable = paper.roll_width_mm - 2 * lay.side_margin_mm
    if min(item["w"], item["h"]) > usable:
        raise ManualError(f"{item['w']:g}×{item['h']:g} mm passt nicht auf die Rolle {paper.name} (nutzbar {usable:g} mm)")
    if max(item["w"], item["h"]) > lay.max_length_mm - lay.lead_margin_mm - lay.trail_margin_mm:
        raise ManualError("Länger als ein Rollenbogen sein darf")


def _look(border_mm=0.0, crop=None) -> dict:
    """White border and crop of a print (guests set them in the editor; checked on upload)."""
    return {"border_mm": float(border_mm or 0), "crop": dict(crop) if crop else None}


def _clean_crop(crop, fit: str) -> dict | None:
    """The chosen part of the picture, {x, y, w, h} as fractions; only when the print is filled."""
    if crop is None:
        return None
    if fit != "fill" or not isinstance(crop, dict):
        raise ManualError("Ungültiger Zuschnitt")
    try:
        x, y, cw, ch = (float(crop[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        raise ManualError("Ungültiger Zuschnitt") from None
    if not all(math.isfinite(v) for v in (x, y, cw, ch)) or cw <= 0.01 or ch <= 0.01 \
            or x < -0.01 or y < -0.01 or x + cw > 1.01 or y + ch > 1.01:
        raise ManualError("Zuschnitt liegt ausserhalb des Bildes")
    return {"x": round(max(x, 0.0), 5), "y": round(max(y, 0.0), 5),
            "w": round(min(cw, 1.0), 5), "h": round(min(ch, 1.0), 5)}


def _kept_look(old: dict | None, w: float, h: float, fit: str) -> dict:
    """Border and crop of a print the admin page changed. The page does not send them; they stay as
    they were (a crop only while the print is filled)."""
    border = float((old or {}).get("border_mm") or 0)
    if border and min(w, h) - 2 * border < 20:
        raise ManualError("Der weisse Rand ist zu breit für diese Grösse")
    return _look(border, (old or {}).get("crop") if fit == "fill" else None)


def _need_active(job: dict, paper: str | None) -> None:
    """Papers can be switched off per event (submit.papers; None = all are on)."""
    on = job["submit"].get("papers")
    if paper and on and paper not in on:
        raise ManualError("Dieses Papier ist für diesen Anlass ausgeschaltet")


def _need_size(cfg: Config, job: dict, paper: str | None, w, h) -> None:
    """The largest size of this paper, for all and for this event (limits.py)."""
    if paper in cfg.papers and (text := limits.problem(cfg, paper, float(w), float(h), _event_limit(job, paper))):
        raise ManualError(text)


def _event_limit(job: dict, paper: str) -> list[float] | None:
    return job["submit"].get("limits", {}).get(paper)


def add_to_pool(cfg: Config, job: dict, photo: dict, w, h, paper: str, fit: str = "fill", copies=1,
                borderless: bool = False, border_mm=0.0, crop=None, keep: bool = False) -> dict:
    if paper not in cfg.papers:
        raise ManualError("Unbekanntes Papier")
    w, h = _oriented(photo, w, h, keep)
    item = {"id": f"r{job['next_pool']}", "photo": photo["id"], "w": w, "h": h, "paper": paper,
            "fit": "fit" if fit == "fit" else "fill", "copies": int(_num(copies, 1, 100, "Anzahl")),
            "borderless": bool(borderless), "release": None, "at": db.now_iso(), **_look(border_mm, crop)}
    _check_roll_item(cfg, item)
    job["next_pool"] += 1
    job["pool"].append(item)
    return item


# ---------------------------------------------------------------- single sheets

def page(cfg: Config, medium: dict, options: dict, items=()) -> dict:
    """Size of the page and the area the trim boxes may use.

    Single sheet: the format, inside what the printer cannot print, with room for bleed, crop
    marks and labels. Roll (only borderless prints at the printer): as wide as the roll, as long
    as the prints. Borderless: the whole page, no marks and no labels."""
    lay = cfg.layout
    paper = cfg.paper(medium["paper"])
    borderless = bool(medium.get("borderless"))
    if medium["kind"] == "sheet":
        spec = cfg.model.sheets if cfg.model else None
        if spec is None:
            raise ManualError("Dieser Drucker hat keine Einzelblätter (printer.toml [sheets])")
        fmt = spec.format(medium.get("format") or "")
        w, h = (fmt.width_mm, fmt.height_mm) if fmt else (float(medium["width_mm"]), float(medium["height_mm"]))
        name = fmt.name if fmt else f"{w:g}×{h:g} mm"
        if borderless:
            x0, y0, x1, y1 = 0.0, 0.0, w, h
        else:
            edge, below = _edge_room(cfg, options)
            x0, y0 = spec.side_margin_mm + edge, spec.top_margin_mm + edge
            x1, y1 = w - spec.side_margin_mm - edge, h - spec.bottom_margin_mm - below
        out = {"kind": "sheet", "w": w, "h": h, "x0": x0, "y0": y0, "x1": x1, "y1": y1, "limit": y1, "name": name}
    else:
        w = paper.roll_width_mm
        side, lead, trail = (0.0, 0.0, 0.0) if borderless else (lay.side_margin_mm, lay.lead_margin_mm, lay.trail_margin_mm)
        bottom = max((_rect(i)[1] + _rect(i)[3] for i in items), default=lead)
        h = medium.get("length_mm") or max(lay.min_length_mm if not borderless else 0, bottom + trail)
        limit = lay.max_length_mm - trail
        out = {"kind": "roll", "w": w, "h": h, "x0": side, "y0": lead, "x1": w - side, "y1": limit,
               "limit": limit, "name": "Rolle"}
    out.update(paper=paper.id, paper_name=paper.name, borderless=borderless,
               label=f"{out['name']}{' randlos' if borderless else ''} · {paper.name}")
    return out


def _edge_room(cfg: Config, options: dict) -> tuple[float, float]:
    """Room a print needs outside its trim box on a single sheet, whose edges the printer cannot
    print: bleed and crop marks on every side, and below also the label."""
    bleed = cfg.layout.bleed_mm
    off, length, label_pt = render.gap_geometry(options["gutter_mm"], bleed, cfg.layout.label_pt)
    edge = off + length if options["marks"] else bleed
    below = edge
    if options["labels"] and label_pt >= 3:
        below = max(edge, bleed + 2 * render.LABEL_PAD_MM + label_pt * render.PT_MM)
    return round(edge, 1), round(below, 1)


def _rect(item: dict) -> tuple[float, float, float, float]:
    w, h = (item["h"], item["w"]) if item.get("rot") else (item["w"], item["h"])
    return item["x"], item["y"], w, h


def _gap(a, b) -> float:
    """Distance between two rectangles (x, y, w, h); negative if they overlap."""
    dx = max(b[0] - (a[0] + a[2]), a[0] - (b[0] + b[2]))
    dy = max(b[1] - (a[1] + a[3]), a[1] - (b[1] + b[3]))
    return max(dx, dy)


def _check_sheet(cfg: Config, medium: dict, options: dict, items: list, photos: dict) -> dict:
    pg = page(cfg, medium, options, items)
    errors, warnings, flags = [], [], {}

    def flag(iid, level):
        if flags.get(iid) != "error":
            flags[iid] = level

    rects = {i["id"]: _rect(i) for i in items}
    for i in items:
        x, y, w, h = rects[i["id"]]
        label = f"{i['w']:g}×{i['h']:g}"
        photo = photos.get(i["photo"])
        if not photo:
            errors.append(f"{label}: Foto fehlt")
            flag(i["id"], "error")
            continue
        if x < pg["x0"] - EPS or y < pg["y0"] - EPS or x + w > pg["x1"] + EPS or y + h > pg["y1"] + EPS:
            errors.append(f"{photo['name']} ({label}) ragt über den bedruckbaren Bereich")
            flag(i["id"], "error")
        dpi = effective_dpi(photo, i)
        q = quality.judge(cfg, dpi, i["w"], i["h"])
        if not q["optimal"]:
            warnings.append(f"{photo['name']} ({label}): {q['word']}, {dpi:.0f} dpi, {q['note']}")
            flag(i["id"], "warn")
    marks = (options["marks"] or options["labels"]) and not pg["borderless"]
    need = options["gutter_mm"] if marks else 2 * cfg.layout.bleed_mm
    ids = list(rects)
    for n, a in enumerate(ids):
        for b in ids[n + 1:]:
            g = _gap(rects[a], rects[b])
            if g < -EPS:
                errors.append("Zwei Drucke überlappen")
                flag(a, "error"), flag(b, "error")
            elif g < need - EPS:
                warnings.append(f"Abstand {max(g, 0):.0f} mm statt {need:g} mm: "
                                + ("Schnittmarken und Beschriftung stören das Nachbarbild" if marks
                                   else "Beschnittzugabe überlappt"))
                flag(a, "warn"), flag(b, "warn")
    return {"page": pg, "errors": list(dict.fromkeys(errors)), "warnings": list(dict.fromkeys(warnings)),
            "flags": flags}


def check(cfg: Config, job: dict) -> list[dict]:
    """Per sheet: errors (block releasing), warnings, a flag per print for the page."""
    photos = {p["id"]: p for p in job["photos"]}
    return [{"id": s["id"], **_check_sheet(cfg, s["medium"], job["options"], s["items"], photos)}
            for s in job["sheets"]]


def clean_medium(cfg: Config, m: dict, paper_needed: bool = True) -> dict:
    """A single-sheet medium from the page."""
    m = m or {}
    spec = cfg.model.sheets if cfg.model else None
    if spec is None:
        raise ManualError("Dieser Drucker hat keine Einzelblätter")
    paper = m.get("paper") if m.get("paper") in cfg.papers else None
    if paper_needed and not paper:
        raise ManualError("Unbekanntes Papier")
    out = {"kind": "sheet", "paper": paper, "format": None, "width_mm": None, "height_mm": None,
           "length_mm": None, "borderless": bool(m.get("borderless"))}
    if spec.format(m.get("format") or ""):
        out["format"] = m["format"]
    else:
        out["format"] = "custom"
        out["width_mm"] = _num(m.get("width_mm"), spec.width_min_mm, spec.width_max_mm, "Blattbreite")
        out["height_mm"] = _num(m.get("height_mm"), 50, spec.length_max_mm, "Blattlänge")
    if out["borderless"] and not spec.borderless:
        raise ManualError("Dieser Drucker druckt Einzelblätter nicht randlos (printer.toml)")
    return out


def _released_sheets(cfg: Config, job: dict) -> set[str]:
    """Sheets released and not failed: new prints do not go there."""
    res = results(cfg)
    return {r["sheet_id"] for r in job["releases"]
            if r["kind"] == "sheet" and res.get(r["id"], {}).get("status") not in ("fehler", "abgebrochen")}


def _next_item_id(job: dict) -> str:
    n = 1 + max((int(i["id"][1:]) for s in job["sheets"] for i in s["items"]), default=0)
    return f"i{n}"


def _snap_up(v: float, origin: float, snap: float) -> float:
    return origin + math.ceil((v - origin) / snap - 1e-6) * snap


def _find_spot(pg: dict, rects: list, w: float, h: float, gap: float, snap: float):
    """Top-left-most free spot on the snap grid (next to or below the prints already there)."""
    xs = sorted({pg["x0"]} | {_snap_up(r[0] + r[2] + gap, pg["x0"], snap) for r in rects})
    ys = sorted({pg["y0"]} | {_snap_up(r[1] + r[3] + gap, pg["y0"], snap) for r in rects})
    for y in ys:
        if y + h > pg["limit"] + EPS:
            break
        for x in xs:
            if x + w > pg["x1"] + EPS:
                break
            cand = (x, y, w, h)
            if all(_gap(cand, r) >= gap - EPS for r in rects):
                return x, y
    return None


def _try_place(cfg: Config, job: dict, sheet: dict, item: dict) -> bool:
    pg = page(cfg, sheet["medium"], job["options"], sheet["items"])
    rects = [_rect(i) for i in sheet["items"]]
    gap = 2 * cfg.layout.bleed_mm if pg["borderless"] else job["options"]["gutter_mm"]
    for rot in (False, True):
        pw, ph = (item["h"], item["w"]) if rot else (item["w"], item["h"])
        spot = _find_spot(pg, rects, pw, ph, gap, job["options"]["snap_mm"])
        if spot:
            item.update(x=round(spot[0], 1), y=round(spot[1], 1), rot=rot)
            sheet["items"].append(item)
            return True
    return False


def _place(cfg: Config, job: dict, photo: dict, w, h, fit: str, copies, sheet_id: str | None,
           medium: dict | None = None, item_id: str | None = None, border_mm=0.0, crop=None,
           keep: bool = False) -> list[dict]:
    """Put a photo on single sheets at the first free spot: the given sheet first, then other sheets
    of the same medium, then an empty one, else a new sheet. Released sheets are left alone.
    medium: format, paper and borderless wanted (default: those of the given sheet)."""
    start = next((s for s in job["sheets"] if s["id"] == sheet_id), None)
    medium = clean_medium(cfg, medium or (start["medium"] if start else {**job["medium"], "paper": _first_paper(cfg)}))
    w, h = _oriented(photo, w, h, keep)
    copies = int(_num(copies, 1, 100, "Anzahl"))
    busy = _released_sheets(cfg, job)
    key = json.dumps(medium, sort_keys=True)
    placed = []
    for n in range(copies):
        if sum(len(s["items"]) for s in job["sheets"]) >= MAX_ITEMS:
            raise ManualError(f"Höchstens {MAX_ITEMS} Drucke auf Einzelblättern")
        item = {"id": item_id if item_id and n == 0 else _next_item_id(job), "photo": photo["id"], "w": w, "h": h,
                "x": 0, "y": 0, "rot": False, "fit": "fit" if fit == "fit" else "fill", **_look(border_mm, crop)}
        order = ([start] if start else []) + [s for s in job["sheets"] if s is not start]
        same = [s for s in order if json.dumps(s["medium"], sort_keys=True) == key and s["id"] not in busy]
        if any(_try_place(cfg, job, s, item) for s in same):
            placed.append(item)
            continue
        empty = next((s for s in order if not s["items"] and s["id"] not in busy), None)
        if empty is not None:
            old, empty["medium"] = empty["medium"], dict(medium)
            if _try_place(cfg, job, empty, item):
                placed.append(item)
                continue
            empty["medium"] = old
        if len(job["sheets"]) >= MAX_SHEETS:
            raise ManualError(f"Höchstens {MAX_SHEETS} Bogen")
        new = _new_sheet(job, medium)
        if not _try_place(cfg, job, new, item):
            raise ManualError(f"{w:g}×{h:g} mm passt nicht auf {page(cfg, medium, job['options'])['label']}")
        job["sheets"].append(new)
        placed.append(item)
    return placed


def _pack_sheets(cfg: Config, medium: dict, options: dict, items: list) -> list:
    pg = page(cfg, medium, options)
    gap = 2 * cfg.layout.bleed_mm if pg["borderless"] else options["gutter_mm"]
    packed = _split_pack([Rect(i["id"], i["w"], i["h"]) for i in items], pg["x1"] - pg["x0"],
                         pg["limit"] - pg["y0"], gap, pg["label"])
    return [(p, pg) for p in packed]


def _split_pack(rects: list[Rect], width: float, height: float, gap: float, what: str, search: int = 0) -> list[Packing]:
    """Pack onto as few pages as possible, each at most `height` long."""
    try:
        whole = pack(rects, width, gap, True, search)
        if whole.height <= height + EPS:
            return [whole]
    except DoesNotFit:
        pass
    remaining = sorted(rects, key=lambda r: (-r.w * r.h, r.id))
    out = []
    while remaining:
        chosen, best = [], None
        for r in remaining:
            try:
                p = pack(chosen + [r], width, gap, True)
            except DoesNotFit:
                continue
            if p.height <= height + EPS:
                chosen, best = chosen + [r], p
        if not chosen:
            raise ManualError(f"{remaining[0].w:g}×{remaining[0].h:g} mm passt nicht auf {what}")
        if search:
            better = pack(chosen, width, gap, True, search)
            best = better if better.height <= height + EPS else best
        out.append(best)
        ids = {r.id for r in chosen}
        remaining = [r for r in remaining if r.id not in ids]
    return out


# ---------------------------------------------------------------- changes from the admin page

def update(cfg: Config, job_id: str, data: dict) -> dict:
    """Take name, options, the default sheet medium, the sheets and the pool from the page. Photos,
    submissions and releases belong to the server. data["layout_rev"]: the version the page started from."""
    with editing(cfg, job_id, layout=True) as job:
        rev = data.get("layout_rev")
        if rev is not None and int(rev) != job["layout_rev"]:
            raise Conflict("Der Anlass wurde inzwischen geändert (anderes Gerät oder neue Einreichung). Neu geladen.")
        if "name" in data:
            job["name"] = " ".join(str(data["name"] or "").split())[:80] or job["name"]
        if "options" in data:
            o = data["options"] or {}
            job["options"] = {"marks": bool(o.get("marks", True)), "labels": bool(o.get("labels", True)),
                              "gutter_mm": _num(o.get("gutter_mm", cfg.layout.gutter_mm), 0, 30, "Abstand"),
                              "snap_mm": _num(o.get("snap_mm", 5), 0.5, 50, "Raster")}
        if "medium" in data:
            job["medium"] = {**clean_medium(cfg, data["medium"], paper_needed=False), "paper": None}
        photos = {p["id"]: p for p in job["photos"]}
        if "pool" in data:
            # pool_remove given: only these rows are changed or removed, the others stay (guest
            # prints may have come in since the page was loaded)
            gone = None if data.get("pool_remove") is None else {str(i) for i in data["pool_remove"]}
            wanted = {str(p.get("id")): p for p in data["pool"] or []}
            pool = []
            for item in job["pool"]:
                if item.get("release"):
                    pool.append(item)                 # released: fixed
                    continue
                new = wanted.get(item["id"])
                if new is None:                       # removed on the page, or just not sent
                    if gone is not None and item["id"] not in gone:
                        pool.append(item)
                    continue
                changed = {**item, "w": _num(new.get("w", item["w"]), 10, 3000, "Breite"),
                           "h": _num(new.get("h", item["h"]), 10, 3000, "Höhe"),
                           "paper": new.get("paper", item["paper"]),
                           "fit": "fit" if new.get("fit", item["fit"]) == "fit" else "fill",
                           "copies": int(_num(new.get("copies", item["copies"]), 1, 100, "Anzahl")),
                           "borderless": bool(new.get("borderless", item["borderless"]))}
                if changed["paper"] not in cfg.papers:
                    raise ManualError("Unbekanntes Papier")
                if changed["paper"] != item["paper"]:
                    _need_active(job, changed["paper"])
                if (changed["paper"], changed["w"], changed["h"]) != (item["paper"], item["w"], item["h"]):
                    _need_size(cfg, job, changed["paper"], changed["w"], changed["h"])
                changed.update(_kept_look(item, changed["w"], changed["h"], changed["fit"]))
                _check_roll_item(cfg, changed)
                pool.append(changed)
            job["pool"] = pool
        if "sheets" in data:
            sheets = data["sheets"]
            if not isinstance(sheets, list) or len(sheets) > MAX_SHEETS:
                raise ManualError(f"Höchstens {MAX_SHEETS} Bogen")
            seen_items, seen_sheets, clean = set(), set(), []
            before = {i["id"]: i for s in job["sheets"] for i in s["items"]}
            papers_before = {s["id"]: s["medium"]["paper"] for s in job["sheets"]}
            for s in sheets:
                s = s or {}
                sid = str(s.get("id", ""))
                if not SHEET_ID.match(sid) or sid in seen_sheets:
                    sid = f"b{job['next_sheet']}"
                seen_sheets.add(sid)
                job["next_sheet"] = max(job["next_sheet"], int(sid[1:]) + 1)
                items = []
                for i in s.get("items", []):
                    iid = str(i.get("id", ""))
                    if not re.match(r"^i\d+$", iid) or iid in seen_items or i.get("photo") not in photos:
                        continue
                    seen_items.add(iid)
                    w, h = _num(i.get("w"), 10, 3000, "Breite"), _num(i.get("h"), 10, 3000, "Höhe")
                    fit = "fit" if i.get("fit") == "fit" else "fill"
                    items.append({"id": iid, "photo": i["photo"], "w": w, "h": h,
                                  "x": _num(i.get("x"), -5000, 5000, "x"), "y": _num(i.get("y"), -5000, 5000, "y"),
                                  "rot": bool(i.get("rot")), "fit": fit, **_kept_look(before.get(iid), w, h, fit)})
                medium = clean_medium(cfg, s.get("medium"))
                for i in items:
                    was = before.get(i["id"])
                    if was is None or sorted((was["w"], was["h"])) != sorted((i["w"], i["h"])):
                        _need_size(cfg, job, medium["paper"], i["w"], i["h"])
                if medium["paper"] != papers_before.get(sid):
                    _need_active(job, medium["paper"])
                clean.append({"id": sid, "medium": medium, "items": items})
            if len(seen_items) > MAX_ITEMS:
                raise ManualError(f"Höchstens {MAX_ITEMS} Drucke auf Einzelblättern")
            job["sheets"] = clean
    return job


def plan_photo(cfg: Config, job_id: str, photo_id: str, req: dict) -> dict:
    """Print a photo: req = {kind: roll|sheet, w, h, paper, fit, copies, borderless, format,
    width_mm, height_mm (custom sheet), sheet (sheet id to start on)}."""
    with editing(cfg, job_id, layout=True) as job:
        _need_active(job, req.get("paper"))
        if not req.get("borderless"):               # borderless is as wide as the roll
            _need_size(cfg, job, req.get("paper"), _num(req.get("w"), 10, 3000, "Breite"), _num(req.get("h"), 10, 3000, "Höhe"))
        _plan(cfg, job, _photo(job, photo_id), req)
    return job


def set_crop(cfg: Config, job_id: str, target: str, data: dict) -> dict:
    """Choose the part of the picture for one print: a roll print (r…), a print on a sheet (i…) or a
    guest print not assigned yet (its photo, p…). w and h may only be swapped (portrait/landscape)."""
    with editing(cfg, job_id, layout=True) as job:
        busy = _released_sheets(cfg, job)
        item = next((p for p in job["pool"] if p["id"] == target and not p.get("release")), None) \
            or next((i for s in job["sheets"] if s["id"] not in busy for i in s["items"] if i["id"] == target), None) \
            or next((p["request"] for p in job["photos"]
                     if p["id"] == target and p.get("request") and not p.get("placed")), None)
        if item is None:
            raise ManualError("Dieser Druck lässt sich nicht mehr ändern")
        w, h = _num(data.get("w", item["w"]), 10, 3000, "Breite"), _num(data.get("h", item["h"]), 10, 3000, "Höhe")
        if sorted((w, h)) != sorted((float(item["w"]), float(item["h"]))):
            raise ManualError("Die Grösse hat sich inzwischen geändert")
        item.update(w=w, h=h, crop=_clean_crop(data.get("crop"), item["fit"]))
    return job


def _plan(cfg: Config, job: dict, photo: dict, req: dict) -> None:
    if req.get("kind") == "sheet":
        medium = None
        if req.get("format") or req.get("paper"):
            start = next((s for s in job["sheets"] if s["id"] == req.get("sheet")), None)
            base = start["medium"] if start else job["medium"]
            medium = {**base, **{k: req[k] for k in ("format", "width_mm", "height_mm", "paper", "borderless")
                                 if req.get(k) is not None}}
            if not medium.get("paper"):
                medium["paper"] = _first_paper(cfg)
        _place(cfg, job, photo, req["w"], req["h"], req.get("fit", "fill"), req.get("copies", 1), req.get("sheet"), medium,
               border_mm=req.get("border_mm"), crop=req.get("crop"), keep=bool(req.get("keep")))
    else:
        add_to_pool(cfg, job, photo, req["w"], req["h"], req.get("paper") or _first_paper(cfg), req.get("fit", "fill"),
                    req.get("copies", 1), bool(req.get("borderless")), req.get("border_mm"), req.get("crop"),
                    bool(req.get("keep")))


_SAME = ("photo", "paper", "w", "h", "fit", "borderless", "border_mm", "crop")


def move_item(cfg: Config, job_id: str, item_id: str, req: dict, overview: dict | None = None) -> dict:
    """Move a print between the pool and the sheets, or to a sheet with another medium. To sheets
    without a format: the smallest one it fits on. req.copies: only so many of a roll print, the
    others stay. overview (the stock): roll and sheets are only possible if there are some."""
    with editing(cfg, job_id, layout=True) as job:
        pool_item = next((p for p in job["pool"] if p["id"] == item_id and not p.get("release")), None)
        sheet = next((s for s in job["sheets"] if any(i["id"] == item_id for i in s["items"])), None)
        if req.get("paper") and req["paper"] != (pool_item or {}).get("paper") \
                and not (sheet and sheet["medium"]["paper"] == req["paper"]):
            _need_active(job, req["paper"])
        if pool_item:
            n = int(_num(req.get("copies") or pool_item["copies"], 1, pool_item["copies"], "Anzahl"))
            src = {**pool_item, "copies": n}
            if n == pool_item["copies"]:
                job["pool"].remove(pool_item)
            else:
                pool_item["copies"] -= n
        elif sheet:
            if sheet["id"] in _released_sheets(cfg, job):
                raise ManualError("Dieser Bogen ist freigegeben")
            src = next(i for i in sheet["items"] if i["id"] == item_id)
            sheet["items"].remove(src)
            src = {**src, "copies": 1, "paper": sheet["medium"]["paper"]}
        else:
            raise ManualError("Druck nicht gefunden")
        paper = req.get("paper") or src["paper"]
        if overview is not None and req.get("kind") in ("roll", "sheet") and not req.get("format"):
            stocked = usable_stock(cfg, overview)[paper]
            if req["kind"] == "roll" and not stocked["roll"]:
                raise ManualError(f"Keine Rolle {cfg.papers[paper].name} an Lager")
            if req["kind"] == "sheet" and not any(t["id"] != "roll" for t in
                                                  targets(cfg, job, {**src, "paper": paper}, {paper: stocked})):
                raise ManualError(f"Kein passendes Blatt {cfg.papers[paper].name} an Lager")
        if req.get("kind") == "sheet" and not req.get("format"):
            req = {**req, **_stocked_sheet(cfg, job, {**src, "paper": paper}, overview)}
        before = {p["id"] for p in job["pool"]}
        _plan(cfg, job, _photo(job, src["photo"]), {"w": src["w"], "h": src["h"], "fit": src["fit"], "paper": src.get("paper"),
                                                    "border_mm": src.get("border_mm"), "crop": src.get("crop"),
                                                    "keep": True, **req, "copies": src["copies"]})
        for new in [p for p in job["pool"] if p["id"] not in before]:    # the same print is there already: one row
            twin = next((p for p in job["pool"] if p is not new and not p.get("release") and p["copies"] + new["copies"] <= 100
                         and all(p.get(k) == new.get(k) for k in _SAME)), None)
            if twin:
                twin["copies"] += new["copies"]
                job["pool"].remove(new)
        if sheet and not sheet["items"] and req.get("kind") == "roll":
            job["sheets"].remove(sheet)
    return job


def switches(cfg: Config, job: dict, avail: dict) -> dict[str, str]:
    """{print id: where it could go instead}: "Blatt A4 (20 an Lager)" for one on the roll, "Rolle" for
    one on a sheet. Only prints not released, and only if the other medium of its paper is in stock."""
    busy, out = _released_sheets(cfg, job), {}
    rows = [(p["id"], p["paper"], p, False) for p in job["pool"] if not p.get("release")]
    rows += [(i["id"], s["medium"]["paper"], i, True) for s in job["sheets"] if s["id"] not in busy for i in s["items"]]
    for iid, paper, it, on_sheet in rows:
        if paper in cfg.papers:
            opts = [t["label"] for t in targets(cfg, job, {"paper": paper, "w": it["w"], "h": it["h"]}, avail)
                    if (t["id"] == "roll") == on_sheet]
            if opts:
                out[iid] = opts[0]
    return out


def arrange(cfg: Config, job_id: str, sheet_id: str | None = None) -> dict:
    """Arrange the prints of one sheet, or of all sheets that are not released (per medium), with
    the roll nesting, on as few sheets as possible."""
    with editing(cfg, job_id, layout=True) as job:
        if sheet_id is not None:
            groups = [[s for s in job["sheets"] if s["id"] == sheet_id]]
            if not groups[0]:
                raise ManualError("Unbekannter Bogen")
        else:
            busy = _released_sheets(cfg, job)
            by_medium: dict[str, list] = {}
            for s in job["sheets"]:
                if s["items"] and s["id"] not in busy:
                    by_medium.setdefault(json.dumps(s["medium"], sort_keys=True), []).append(s)
            groups = list(by_medium.values())
        for group in groups:
            items = [i for s in group for i in s["items"]]
            if not items:
                continue
            by_id = {i["id"]: i for i in items}
            packed = _pack_sheets(cfg, group[0]["medium"], job["options"], items)
            if len(job["sheets"]) - len(group) + len(packed) > MAX_SHEETS:
                raise ManualError(f"Höchstens {MAX_SHEETS} Bogen")
            new_sheets = []
            for n, (p, pg) in enumerate(packed):
                sheet = {**group[n], "items": []} if n < len(group) else _new_sheet(job, group[0]["medium"])
                for pl in p.placements:
                    it = dict(by_id[pl.id])
                    it.update(x=round(pg["x0"] + pl.x, 1), y=round(pg["y0"] + pl.y, 1), rot=pl.rotated)
                    sheet["items"].append(it)
                new_sheets.append(sheet)
            ids = {s["id"] for s in group}
            at = job["sheets"].index(group[0])
            before = sum(1 for s in job["sheets"][:at] if s["id"] not in ids)
            rest = [s for s in job["sheets"] if s["id"] not in ids]
            job["sheets"] = rest[:before] + new_sheets + rest[before:]
    return job


# ---------------------------------------------------------------- submissions from guests

def _all_submit(cfg: Config) -> list[dict]:
    out = []
    if cfg.paths.manual.is_dir():
        for folder in cfg.paths.manual.iterdir():
            f = folder / "job.json"
            if JOB_ID.match(folder.name) and f.is_file():
                s = (_read_json(f, {}) or {}).get("submit") or {}
                if s.get("code"):
                    out.append({"job": folder.name, "code": s["code"], "open": bool(s.get("open"))})
    return out


def _new_code(cfg: Config) -> str:
    used = {j["code"] for j in _all_submit(cfg)}
    while True:
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
        if code not in used:
            return code


def shop_sizes(cfg: Config) -> list[list[float]]:
    sizes = []
    for s in cfg.raw.get("shop", {}).get("sizes", []):
        try:
            a, b = sorted(float(v) for v in str(s).lower().split("x"))
            sizes.append([a, b])
        except ValueError:
            continue
    return sizes


def set_submit(cfg: Config, job_id: str, data: dict) -> dict:
    with editing(cfg, job_id) as job:
        s = job["submit"]
        if "open" in data:
            s["open"] = bool(data["open"])
            if s["open"] and not s.get("code"):
                s["code"] = _new_code(cfg)
        if data.get("new_code"):
            s["code"] = _new_code(cfg)
        if "papers" in data:
            # the papers of this event, for guests and for the admin page; None = all
            chosen = None if data["papers"] is None else [p for p in data["papers"] if p in cfg.papers]
            if chosen == []:
                raise ManualError("Mindestens ein Papier muss eingeschaltet bleiben")
            s["papers"] = chosen
        if "sizes" in data:
            sizes = []
            for pair in (data["sizes"] or [])[:40]:
                try:
                    a, b = sorted(_num(v, 10, 3000, "Grösse") for v in pair)
                except (TypeError, ValueError):
                    continue
                sizes.append([a, b])
            s["sizes"] = sizes or None
        if "limits" in data:                        # largest print per paper of this event
            old = dict(s["limits"])
            for pid, size in (data["limits"] or {}).items():
                if pid in cfg.papers:
                    try:
                        old[pid] = limits.clean(size)
                    except ValueError as exc:
                        raise ManualError(str(exc)) from None
            s["limits"] = {pid: size for pid, size in old.items() if size}
        if "free_size" in data:
            s["free_size"] = bool(data["free_size"])
        if "pay" in data:
            s["pay"] = None if data["pay"] is None else bool(data["pay"])
        if "margin" in data:
            s["margin"] = round(_num(data["margin"], 0, 100, "Marge"))
        if "kind" in data:
            # where guest prints go when roll and sheets are both possible; ask = the print master decides
            s["kind"] = data["kind"] if data["kind"] in ("sheet", "ask") else "roll"
    return job


# ---------------------------------------------------------------- presets for events

PRESET_FIELDS = ("papers", "limits", "sizes", "kind", "free_size", "pay", "margin")
PRESETS_FILE = "voreinstellungen.json"
MAX_PRESETS = 50


def presets(cfg: Config) -> dict[str, dict]:
    """Saved settings for events (papers, largest sizes, sizes …) by name."""
    data = _read_json(cfg.paths.manual / PRESETS_FILE, {})
    return data if isinstance(data, dict) else {}


def _change_presets(cfg: Config, change) -> None:
    cfg.paths.manual.mkdir(parents=True, exist_ok=True)
    path = cfg.paths.manual / PRESETS_FILE
    with _file_lock(path):
        data = presets(cfg)
        change(data)
        _write_json(path, data)


def save_preset(cfg: Config, name: str, job_id: str) -> str:
    """Keep the settings of this event under a name (an existing one is replaced)."""
    name = " ".join(str(name or "").split())[:60]
    if not name:
        raise ManualError("Bitte einen Namen für die Voreinstellung angeben")
    submit = load_job(cfg, job_id)["submit"]

    def change(data):
        if name not in data and len(data) >= MAX_PRESETS:
            raise ManualError(f"Höchstens {MAX_PRESETS} Voreinstellungen")
        data[name] = {k: submit.get(k) for k in PRESET_FIELDS}
    _change_presets(cfg, change)
    return name


def delete_preset(cfg: Config, name: str) -> None:
    _change_presets(cfg, lambda data: data.pop(name, None))


def apply_preset(cfg: Config, job_id: str, name: str) -> dict:
    preset = presets(cfg).get(name)
    if preset is None:
        raise ManualError("Diese Voreinstellung gibt es nicht (mehr)")
    data = {k: preset[k] for k in PRESET_FIELDS if k in preset}
    if data.get("papers"):                          # papers may be gone since
        data["papers"] = [p for p in data["papers"] if p in cfg.papers]
    limits_now = load_job(cfg, job_id)["submit"]["limits"]
    data["limits"] = {**{p: None for p in limits_now}, **(data.get("limits") or {})}
    return set_submit(cfg, job_id, data)


def job_by_code(cfg: Config, code: str) -> dict:
    code = str(code or "").strip().upper()
    for entry in _all_submit(cfg):
        if entry["code"] == code and entry["open"]:
            return load_job(cfg, entry["job"])
    raise ManualError("Einreichen ist für diesen Code nicht (mehr) offen")


def guest_info(cfg: Config, job: dict, offered: list[str] | None = None, overview: dict | None = None) -> dict:
    """What guests may choose. offered: the papers for events (the shop decides; default all).
    overview: the paper stock (stock.overview); only papers and sizes that can be printed with
    what is in stock are offered: on the roll, or on a sheet format with sheets left. Papers switched
    off for this event but in stock are listed last with ask = True: the print master says yes or no."""
    s = job["submit"]
    offered = offered if offered is not None else list(cfg.papers)
    avail = usable_stock(cfg, overview)
    sizes = s.get("sizes") or shop_sizes(cfg)
    papers = []
    on = s.get("papers") or offered
    for pid in sorted(offered, key=lambda p: p not in on):        # the event's papers first
        if pid not in cfg.papers:
            continue
        p, top = cfg.papers[pid], limits.largest(cfg, pid, _event_limit(job, pid))
        fit = [n for n, (a, b) in enumerate(sizes) if targets(cfg, job, {"paper": pid, "w": a, "h": b}, avail)
               and not limits.problem(cfg, pid, a, b, top)]
        free = bool(s["free_size"] and avail[pid]["roll"])       # any size on a roll, up to the limit
        if fit or free:
            papers.append({"id": pid, "name": p.name, "description": p.description, "sizes": fit, "ask": pid not in on,
                           "custom": free, "largest": top, "usable_width_mm": top[0]})
    lay = cfg.layout
    return {"name": job["name"], "sizes": sizes, "papers": papers,
            "formats": colorpipe.formats_text(), "extensions": colorpipe.extensions(),
            "quality": quality.rules(cfg),
            "max_length_mm": lay.max_length_mm - lay.lead_margin_mm - lay.trail_margin_mm,
            "max_files": GUEST_MAX_FILES, "max_mb": GUEST_MAX_BYTES // (1024 * 1024), "max_copies": GUEST_MAX_COPIES}


def new_submission(cfg: Config, code: str, name: str, note: str = "", member: dict | None = None) -> dict:
    """member: {"id"} of a community member logged in: their prints are free."""
    job = job_by_code(cfg, code)
    name = " ".join(str(name or "").split())[:60]
    if not name:
        raise ManualError("Bitte deinen Namen angeben")
    sub = {"id": "s" + secrets.token_hex(5), "name": name, "note": " ".join(str(note or "").split())[:300],
           "at": db.now_iso(), "photos": [], "paid_cents": 0, "member": bool(member), "user_id": member["id"] if member else None}
    with editing(cfg, job["id"]) as job:
        if not job["submit"]["open"]:
            raise ManualError("Einreichen ist geschlossen")
        if len(job["submissions"]) >= 500:
            raise ManualError("Zu viele Einreichungen für diesen Anlass")
        job["submissions"].append(sub)
    log.info("Anlass %s: Einreichung von %s", job["id"], name)
    return sub


def _guest_request(info: dict, item: dict) -> dict:
    """Check what a guest chose in the editor: paper and size offered, border, crop, copies."""
    if not isinstance(item, dict):
        raise ManualError("Ungültige Angaben")
    paper = next((p for p in info["papers"] if p["id"] == item.get("paper")), None)
    if paper is None:
        raise ManualError("Dieses Papier ist hier nicht (mehr) erhältlich")
    w, h = _num(item.get("width_mm"), 10, 3000, "Breite"), _num(item.get("height_mm"), 10, 3000, "Höhe")
    listed = sorted([w, h]) in [info["sizes"][n] for n in paper["sizes"]]
    if not listed and paper["custom"]:
        a, b = paper["largest"]
        if min(w, h) < limits.MIN_MM:
            raise ManualError(f"Mindestens {limits.MIN_MM / 10:g} cm an der kurzen Seite")
        if min(w, h) > a + limits.SLACK_MM or max(w, h) > b + limits.SLACK_MM:
            raise ManualError(f"Zu gross: {paper['name']} gibt es hier bis {a / 10:g} × {b / 10:g} cm")
    elif not listed:
        raise ManualError(f"{w / 10:g}×{h / 10:g} cm gibt es auf {paper['name']} hier nicht (mehr)")
    fit = "fit" if item.get("fit") == "fit" else "fill"
    border = _num(item.get("border_mm") or 0, 0, 500, "Rand")
    if min(w, h) - 2 * border < 20:
        raise ManualError("Der weisse Rand ist zu breit für diese Grösse")
    crop = _clean_crop(item.get("crop"), fit)
    copies = int(_num(item.get("copies", 1), 1, GUEST_MAX_COPIES, "Anzahl"))
    return {"w": w, "h": h, "paper": paper["id"], "fit": fit, "border_mm": border, "crop": crop, "copies": copies,
            **({"ask": "open"} if paper["ask"] else {})}


def ask_state(job: dict, req: dict) -> str | None:
    """A guest print on a paper not switched on for the event: "open" until the print master
    answers "yes" or "no". None = nothing to answer, also once the paper is switched on."""
    state, on = req.get("ask"), job["submit"].get("papers")
    return None if state == "open" and (not on or req["paper"] in on) else state


def answer_request(cfg: Config, job_id: str, photo_id: str, yes: bool) -> dict:
    """The print master's answer to a requested paper. It can be changed until the print is assigned."""
    with editing(cfg, job_id) as job:
        photo = _photo(job, photo_id)
        if not (photo.get("request") or {}).get("ask") or photo.get("placed"):
            raise ManualError("Diese Anfrage lässt sich nicht mehr beantworten")
        photo["request"]["ask"] = "yes" if yes else "no"
    return job


def guest_requests(cfg: Config, code: str, sub_id: str) -> list[dict]:
    """For the guest who handed them in: the answers to their paper requests (also once closed)."""
    code = str(code or "").strip().upper()
    job = next((load_job(cfg, e["job"]) for e in _all_submit(cfg) if e["code"] == code), None)
    return [{"name": p["name"], "w": p["request"]["w"], "h": p["request"]["h"],
             "paper": cfg.papers[p["request"]["paper"]].name if p["request"]["paper"] in cfg.papers else p["request"]["paper"],
             "answer": ask_state(job, p["request"]) or "yes"}
            for p in (job["photos"] if job else []) if p.get("submission") == sub_id and (p.get("request") or {}).get("ask")]


def add_guest_photo(cfg: Config, code: str, sub_id: str, filename: str, stream, length: int, item: dict,
                    offered: list[str] | None = None, overview: dict | None = None, price=None) -> dict:
    """A photo from a guest with what they chose in the editor (item as the shop's editor makes it:
    paper, width_mm, height_mm, border_mm, fit, crop, copies). price(job, submission, request) → what
    one print costs the guest, with VAT; it is kept, so a later change of the margin does not touch it."""
    job = job_by_code(cfg, code)
    sub = next((s for s in job["submissions"] if s["id"] == sub_id), None)
    if sub is None:
        raise ManualError("Einreichung nicht gefunden")
    if len(sub["photos"]) >= GUEST_MAX_FILES:
        raise ManualError(f"Höchstens {GUEST_MAX_FILES} Fotos pro Einreichung")
    request = _guest_request(guest_info(cfg, job, offered, overview), item)
    if price:
        request["price_cents"] = price(job, sub, request)
        if "price_cents" in item and item["price_cents"] != request["price_cents"]:
            raise ManualError("Der Preis hat sich geändert. Bitte prüfen und nochmals einreichen.")
    photo = _store_photo(cfg, job["id"], filename, stream, length, GUEST_MAX_BYTES)
    photo.update(submission=sub_id, placed=False, request=request, at=db.now_iso())
    with editing(cfg, job["id"]) as job:
        next(s for s in job["submissions"] if s["id"] == sub_id)["photos"].append(photo["id"])
        job["photos"].append(photo)
    return photo


# ---------------------------------------------------------------- what can be printed with the stock

def _format_dims(cfg: Config, key: str) -> tuple[float, float] | None:
    spec = cfg.model.sheets if cfg.model else None
    fmt = spec.format(key) if spec else None
    if fmt:
        return fmt.width_mm, fmt.height_mm
    try:
        a, b = (float(v) for v in key.lower().split("x"))
    except ValueError:
        return None
    return a, b


def usable_stock(cfg: Config, overview: dict | None) -> dict[str, dict]:
    """Per paper what is in stock: the roll (if it may be printed on without a check at the
    printer) and the sheet formats with sheets left, smallest first. overview: stock.overview of
    the printer PC, None if there is none yet."""
    rows = {p["paper"]: p for p in (overview or {}).get("papers", [])}
    out = {}
    for p in cfg.papers.values():
        r = rows.get(p.id) or {}
        state = r.get("state") or ("blatt" if not p.roll else "unbekannt")
        roll = p.roll and (state in ("ok", "knapp") or (state == "unbekannt" and not cfg.stock.required))
        sheets = []
        for sh in r.get("sheets", []):
            dims = _format_dims(cfg, sh["format"])
            if dims and sh["count"] >= 1:
                sheets.append({"key": sh["format"], "name": sh.get("name") or sh["format"],
                               "w": dims[0], "h": dims[1], "count": int(sh["count"])})
        sheets.sort(key=lambda x: x["w"] * x["h"])
        out[p.id] = {"roll": roll, "state": state, "sheets": sheets}
    return out


def capacity(cfg: Config, overview: dict | None) -> list[dict]:
    """About how many more prints of each shop size the stock is good for: [{paper, name, roll_mm,
    planned_mm, sheets, sizes: [{w, h, roll, sheet}]}]. roll_mm: without the reserve; the waiting roll
    prints of all events are taken off. Every number is for that size alone."""
    avail, rows = usable_stock(cfg, overview), {p["paper"]: p for p in (overview or {}).get("papers", [])}
    price = ((overview or {}).get("costs") or {}).get("papers") or {}
    planned = {p["paper"]: p["length_mm"] for p in roll_pool(cfg)}
    g, out = cfg.layout.gutter_mm, []
    for p in cfg.papers.values():
        r, a = rows.get(p.id) or {}, avail[p.id]
        left = (r.get("roll") or {}).get("usable_mm") or 0
        free = max(left - planned.get(p.id, 0), 0) if a["roll"] else 0
        fill = ((price.get(p.id) or {}).get("fill") or {}).get("value") or costs.FILL_START
        if not (r.get("roll") or a["sheets"]):
            continue
        sizes = []
        for w, h in shop_sizes(cfg):
            on_roll = p.roll and w <= p.roll_width_mm - 2 * cfg.layout.side_margin_mm + 1
            sizes.append({"w": w, "h": h, "roll": int(free * p.roll_width_mm * fill // ((w + g) * (h + g))) if on_roll else 0,
                          "sheet": sum(sh["count"] * sheet_fits(cfg, p.id, sh["key"], w, h) for sh in a["sheets"]) if sheet_size_ok(cfg, w, h) else 0})
        out.append({"paper": p.id, "name": p.name, "state": a["state"], "has_roll": p.roll, "roll_mm": left, "planned_mm": planned.get(p.id, 0),
                    "sheets": [{"name": sh["name"], "count": sh["count"]} for sh in a["sheets"]], "sizes": sizes})
    return out


def _sheet_medium(cfg: Config, paper: str, key: str) -> dict:
    spec = cfg.model.sheets if cfg.model else None
    if spec and spec.format(key):
        return {"kind": "sheet", "paper": paper, "format": key, "borderless": False}
    w, h = _format_dims(cfg, key) or (0, 0)
    return {"kind": "sheet", "paper": paper, "format": "custom", "width_mm": w, "height_mm": h, "borderless": False}


def _fits_sheet(cfg: Config, options: dict, paper: str, key: str, w: float, h: float) -> bool:
    """Does a print fit on this sheet format (inside the printable area, with marks and label)?"""
    try:
        pg = page(cfg, clean_medium(cfg, _sheet_medium(cfg, paper, key)), options)
    except ManualError:
        return False
    aw, ah = pg["x1"] - pg["x0"], pg["limit"] - pg["y0"]
    return (w <= aw and h <= ah) or (h <= aw and w <= ah)


def sheet_fits(cfg: Config, paper: str, key: str, w: float, h: float) -> int:
    """How many prints of this size fit on a sheet, side by side all the same way (0 = none)."""
    try:
        pg = page(cfg, clean_medium(cfg, _sheet_medium(cfg, paper, key)), shop_options(cfg))
    except ManualError:
        return 0
    aw, ah, g = pg["x1"] - pg["x0"], pg["limit"] - pg["y0"], cfg.layout.gutter_mm
    return max(int((aw + g + 0.01) // (a + g)) * int((ah + g + 0.01) // (b + g)) for a, b in ((w, h), (h, w)))


def shop_options(cfg: Config) -> dict:
    """Layout of shop prints on single sheets: crop marks and labels like on the roll."""
    return {"marks": True, "labels": True, "gutter_mm": cfg.layout.gutter_mm, "snap_mm": 5}


SHEET_MIN_SLACK_MM = 5.0     # 15×20 cm still counts as the 6×8″ sheet


def sheet_min(cfg: Config) -> tuple[float, float]:
    """The smallest sheet the printer feeds (short side, long side)."""
    spec = cfg.model.sheets if cfg.model else None
    if spec is None:
        return 0.0, 0.0
    a, b = spec.width_min_mm, spec.length_min_mm
    return min(a, b), max(a, b)


def sheet_size_ok(cfg: Config, w: float, h: float) -> bool:
    """May a print of this size be offered on single sheets? Not if it is smaller than the smallest
    sheet the printer feeds: the rest of the sheet would only be waste (15×10 on a 15×20 sheet)."""
    a, b = sheet_min(cfg)
    return min(w, h) >= a - SHEET_MIN_SLACK_MM and max(w, h) >= b - SHEET_MIN_SLACK_MM


def sheet_min_text(cfg: Config) -> str:
    a, b = sheet_min(cfg)
    return f"{a / 10:.0f} × {b / 10:.0f} cm"


def sheet_for(cfg: Config, paper: str, w: float, h: float, avail: dict | None = None) -> str | None:
    """The smallest sheet format a print fits on: of those in stock (avail from usable_stock), or
    of all formats of the printer (avail None)."""
    spec = cfg.model.sheets if cfg.model else None
    if avail is None:
        keys = [f.id for f in sorted(spec.formats, key=lambda f: f.width_mm * f.height_mm)] if spec else []
    else:
        keys = [sh["key"] for sh in (avail.get(paper) or {}).get("sheets", [])]
    opts = shop_options(cfg)
    return next((k for k in keys if _fits_sheet(cfg, opts, paper, k, float(w), float(h))), None)


def targets(cfg: Config, job: dict, req: dict, avail: dict) -> list[dict]:
    """Where a print (paper, w, h) can go with what is in stock: the roll and the sheet formats
    it fits on (with marks and label), smallest sheet first. Sheets only from the smallest sheet
    the printer feeds on (sheet_size_ok)."""
    a = avail.get(req["paper"]) or {}
    w, h = float(req["w"]), float(req["h"])
    out = []
    if a.get("roll"):
        try:
            _check_roll_item(cfg, {"paper": req["paper"], "w": w, "h": h, "borderless": False})
            out.append({"id": "roll", "label": "Rolle"})
        except ManualError:
            pass
    for sh in a.get("sheets", []) if sheet_size_ok(cfg, w, h) else []:
        if _fits_sheet(cfg, job["options"], req["paper"], sh["key"], w, h):
            out.append({"id": f"sheet:{sh['key']}", "label": f"Blatt {sh['name']} ({sh['count']} an Lager)"})
    return out


def default_target(job: dict, options: list[dict]) -> str | None:
    """The suggestion: the roll, unless the event prefers single sheets; a paper without roll (or
    without roll in stock) gets the smallest sheet it fits on."""
    ids = [o["id"] for o in options]
    sheets = [i for i in ids if i.startswith("sheet:")]
    if job["submit"].get("kind") == "sheet" and sheets:
        return sheets[0]
    return "roll" if "roll" in ids else (sheets[0] if sheets else None)


def inbox(cfg: Config, job: dict, overview: dict | None) -> list[dict]:
    """Guest prints not yet assigned, with where they can go now."""
    avail = usable_stock(cfg, overview)
    subs = {s["id"]: s["name"] for s in job["submissions"]}
    out = []
    for photo in job["photos"]:
        req = photo.get("request")
        if not req or photo.get("placed"):
            continue
        opts = targets(cfg, job, req, avail)
        out.append({"photo": photo["id"], "name": photo["name"], "who": subs.get(photo.get("submission"), "Gast"),
                    "submission": photo.get("submission"), "request": req, "ask": ask_state(job, req),
                    "paper_name": cfg.papers[req["paper"]].name if req["paper"] in cfg.papers else req["paper"],
                    "dpi": round(effective_dpi(photo, req)),
                    "quality": quality.judge(cfg, effective_dpi(photo, req), req["w"], req["h"]), "targets": opts, "default": default_target(job, opts)})
    return out


def assign(cfg: Config, job_id: str, choices: dict, overview: dict | None) -> tuple[dict, list[str]]:
    """Put guest prints where the print master chose: choices = {photo id: "roll" | "sheet:<format>"
    | "auto" (the suggestion)}. Only where the stock allows it."""
    avail = usable_stock(cfg, overview)
    problems = []
    with editing(cfg, job_id) as job:
        for photo in job["photos"]:
            req = photo.get("request")
            if photo["id"] not in choices or not req or photo.get("placed"):
                continue
            if ask_state(job, req) in ("open", "no"):
                problems.append(f"{photo['name']}: Das Papier ist angefragt und noch nicht zugesagt")
                continue
            opts = targets(cfg, job, req, avail)
            want = str(choices[photo["id"]] or "auto")
            target = default_target(job, opts) if want == "auto" else want
            if target is None or target not in [o["id"] for o in opts]:
                problems.append(f"{photo['name']}: {cfg.papers[req['paper']].name if req['paper'] in cfg.papers else req['paper']} "
                                f"in {req['w'] / 10:g}×{req['h'] / 10:g} cm ist so nicht an Lager")
                continue
            plan = {**req, "keep": True}
            if target == "roll":
                plan["kind"] = "roll"
            else:
                m = _sheet_medium(cfg, req["paper"], target.split(":", 1)[1])
                plan.update(kind="sheet", **{k: m.get(k) for k in ("format", "width_mm", "height_mm")}, borderless=False)
            try:
                _plan(cfg, job, photo, plan)
                photo["placed"] = True
                if target != "roll":
                    job["layout_rev"] += 1            # open pages must reload before they save sheets
            except ManualError as exc:
                problems.append(f"{photo['name']}: {exc}")
    return job, problems


def auto_assign(cfg: Config, job_id: str, overview: dict | None) -> dict:
    """Put guest prints on the roll or on sheets where nobody has to decide. What stays for the print
    master: requested papers, nothing in stock, or both possible and the event wants to be asked."""
    job = load_job(cfg, job_id)
    choices = {}
    for x in inbox(cfg, job, overview):
        ids = [t["id"] for t in x["targets"]]
        unclear = job["submit"].get("kind") == "ask" and "roll" in ids and len(ids) > 1
        if ids and not unclear and x["ask"] not in ("open", "no"):
            choices[x["photo"]] = "auto"
    if not choices:
        return job
    job, problems = assign(cfg, job_id, choices, overview)
    for p in problems:
        log.warning("Anlass %s, nicht automatisch zugeordnet: %s", job_id, p)
    return job


def _stocked_sheet(cfg: Config, job: dict, req: dict, overview: dict | None) -> dict:
    """The smallest sheet a print fits on, if possible one in stock: the medium fields for _plan."""
    keys = [t["id"].split(":", 1)[1] for t in targets(cfg, job, req, usable_stock(cfg, overview)) if t["id"] != "roll"]
    if not keys:
        formats = sorted(cfg.model.sheets.formats if cfg.model and cfg.model.sheets else [],
                         key=lambda f: f.width_mm * f.height_mm)
        keys = [f.id for f in formats if _fits_sheet(cfg, job["options"], req["paper"], f.id, float(req["w"]), float(req["h"]))]
    if not keys:
        raise ManualError(f"{req['w'] / 10:g}×{req['h'] / 10:g} cm passt auf kein Blattformat")
    m = _sheet_medium(cfg, req["paper"], keys[0])
    return {k: m.get(k) for k in ("format", "width_mm", "height_mm")} | {"borderless": False}


def plan_submissions(cfg: Config, job_id: str, sub_id: str | None = None,
                     overview: dict | None = None) -> tuple[dict, list[str]]:
    """Assign the open prints of a submission (or of all) as suggested."""
    job = load_job(cfg, job_id)
    choices = {p["id"]: "auto" for p in job["photos"]
               if p.get("request") and not p.get("placed") and ask_state(job, p["request"]) not in ("open", "no") and (not sub_id or p.get("submission") == sub_id)}
    return assign(cfg, job_id, choices, overview)


def set_paid(cfg: Config, job_id: str, sub_id: str, cents: int) -> dict:
    """How much this guest has paid so far, with VAT (0 = nothing)."""
    with editing(cfg, job_id) as job:
        sub = next((s for s in job["submissions"] if s["id"] == sub_id), None)
        if sub is None:
            raise ManualError("Einreichung nicht gefunden")
        sub["paid_cents"] = cents
    return job


def remove_submission(cfg: Config, job_id: str, sub_id: str) -> dict:
    with editing(cfg, job_id, layout=True) as job:
        sub = next((s for s in job["submissions"] if s["id"] == sub_id), None)
        if sub is None:
            raise ManualError("Einreichung nicht gefunden")
        if sub.get("paid_cents"):
            raise ManualError("Diese Einreichung ist bezahlt. Zuerst die Zahlung zurücknehmen (Abrechnung)")
        ids = set(sub["photos"])
        if any(p["photo"] in ids and p.get("release") for p in job["pool"]):
            raise ManualError("Fotos dieser Einreichung sind schon freigegeben")
        gone = [p for p in job["photos"] if p["id"] in ids]
        job["photos"] = [p for p in job["photos"] if p["id"] not in ids]
        job["pool"] = [p for p in job["pool"] if p["photo"] not in ids]
        for s in job["sheets"]:
            s["items"] = [i for i in s["items"] if i["photo"] not in ids]
        job["submissions"] = [s for s in job["submissions"] if s["id"] != sub_id]
    _delete_files(cfg, job, gone)
    return job


# ---------------------------------------------------------------- release (online, print master)

_last_entry = 0


def _new_entry_id() -> str:
    """Rising with time, so the station shows releases in the order they were made."""
    global _last_entry
    _last_entry = max(time.time_ns() // 1000, _last_entry + 1)
    return f"M{_last_entry:014x}"


def _request_dir(cfg: Config) -> Path:
    return cfg.paths.control / "manuell"


def _result_dir(cfg: Config) -> Path:
    return cfg.paths.status / "manuell"


def results(cfg: Config) -> dict[str, dict]:
    """What the printer PC reported per release (status/manuell/<id>.json)."""
    out = {}
    folder = _result_dir(cfg)
    if folder.is_dir():
        for f in folder.glob("M*.json"):
            data = _read_json(f)
            if isinstance(data, dict) and data.get("id"):
                out[data["id"]] = data
    return out


def _photo_info(job: dict, pid: str) -> dict:
    p = _photo(job, pid)
    subs = {s["id"]: s["name"] for s in job["submissions"]}
    return {"file": p["file"], "name": p["name"], "px_w": p["px_w"], "px_h": p["px_h"],
            "submitter": subs.get(p.get("submission"))}


def release_sheets(cfg: Config, job_id: str, sheet_ids: list[str], by: str = "") -> list[str]:
    """Send single sheets to the printer: they wait at the station until someone confirms."""
    job = load_job(cfg, job_id)
    busy = _released_sheets(cfg, job)
    res = results(cfg)
    entries = []
    for sid in sheet_ids:
        sheet = next((s for s in job["sheets"] if s["id"] == sid), None)
        if sheet is None:
            raise ManualError("Unbekannter Bogen")
        no = job["sheets"].index(sheet) + 1
        if not sheet["items"]:
            raise ManualError(f"Bogen {no} ist leer")
        if sid in busy and any(r["sheet_id"] == sid and res.get(r["id"], {}).get("status") not in FINISHED
                               for r in job["releases"] if r["kind"] == "sheet"):
            raise ManualError(f"Bogen {no} wartet schon am Drucker")
        problems = _check_sheet(cfg, sheet["medium"], job["options"], sheet["items"],
                                {p["id"]: p for p in job["photos"]})["errors"]
        if problems:
            raise ManualError(f"Bogen {no}: " + "; ".join(problems))
        pg = page(cfg, sheet["medium"], job["options"], sheet["items"])
        entries.append({"id": _new_entry_id(), "kind": "sheet", "job": job_id, "job_name": job["name"],
                        "sheet_id": sid, "sheet_no": no, "medium": dict(sheet["medium"]),
                        "options": dict(job["options"]), "items": [dict(i) for i in sheet["items"]],
                        "photos": {i["photo"]: {**_photo_info(job, i["photo"]), "job": job_id} for i in sheet["items"]},
                        "page": {k: pg[k] for k in ("kind", "w", "h", "name", "label", "paper", "paper_name", "borderless")},
                        "requested_at": db.now_iso(), "by": str(by)[:80]})
    with editing(cfg, job_id) as job:
        for e in entries:
            _write_json(_request_dir(cfg) / f"{e['id']}.json", e)
            job["releases"].insert(0, {"id": e["id"], "kind": "sheet", "sheet_id": e["sheet_id"],
                                       "sheet_no": e["sheet_no"], "at": e["requested_at"], "count": len(e["items"]),
                                       "label": e["page"]["label"], "photos": sorted(e["photos"])})
    log.info("Anlass %s: %d Bogen für den Drucker freigegeben", job_id, len(entries))
    return [e["id"] for e in entries]


POOL_SEARCH_MAX = 100             # up to so many prints the pool is laid out as thoroughly as for printing


@lru_cache(maxsize=32)
def _pool_packs(rects: tuple, width: float, height: float, gap: float, what: str, search: int) -> tuple:
    return tuple(_split_pack(list(rects), width, height, gap, what, search))


def _pool_layout(cfg: Config, paper, items: list[dict]) -> list[dict]:
    """The pool as it would be printed now, batch by batch: [{length_mm, used, items}], positions in mm
    from the start of the batch. Same order, names and search as _roll_plans, so the station gets the same."""
    lay, n, copies = cfg.layout, 0, []
    for it in items:
        for _ in range(it["copies"]):
            n += 1
            copies.append((f"r-{n}", it))
    by_id = dict(copies)

    def batch(length: float, places: list[tuple]) -> dict:
        return {"length_mm": round(length, 1), "used": round(sum(p[3] * p[4] for p in places) / (paper.roll_width_mm * length), 3),
                "items": [{"job": by_id[i]["job"], "id": by_id[i]["id"], "photo": by_id[i]["photo"], "x": round(x, 1), "y": round(y, 1),
                           "w": w, "h": h, "rot": rot, "fit": by_id[i]["fit"],
                           **_look(by_id[i].get("border_mm"), by_id[i].get("crop"))} for i, x, y, w, h, rot in places]}
    out = []
    normal = tuple(Rect(i, it["w"], it["h"]) for i, it in copies if not it["borderless"])
    if normal:
        for pk in _pool_packs(normal, paper.roll_width_mm - 2 * lay.side_margin_mm,
                              lay.max_length_mm - lay.lead_margin_mm - lay.trail_margin_mm, lay.gutter_mm, paper.name,
                              planner.SEARCH_ITERATIONS if len(normal) <= POOL_SEARCH_MAX else 0):
            out.append(batch(planner.sheet_length(cfg, pk),
                             [(p.id, p.x + lay.side_margin_mm, p.y + lay.lead_margin_mm, p.w, p.h, p.rotated) for p in pk.placements]))
    for i, it in copies:
        if it["borderless"]:
            rot = abs(it["w"] - paper.roll_width_mm) >= 0.5
            length = it["w"] if rot else it["h"]
            out.append(batch(length, [(i, 0, 0, paper.roll_width_mm, length, rot)]))
    return out


def roll_pool(cfg: Config) -> list[dict]:
    """The waiting roll prints of all jobs, per paper, with their layout on the roll."""
    papers: dict[str, dict] = {}
    for j in list_jobs(cfg):
        job = load_job(cfg, j["id"])
        for item in job["pool"]:
            if item.get("release"):
                continue
            p = papers.setdefault(item["paper"], {"jobs": {}, "prints": 0, "items": []})
            p["jobs"][job["id"]] = job["name"]
            p["prints"] += item["copies"]
            p["items"].append({**item, "job": job["id"]})
    out = []
    for pid, p in papers.items():
        paper = cfg.papers.get(pid)
        if paper is None:
            continue
        problem = None
        try:
            layout = _pool_layout(cfg, paper, p["items"])
        except ManualError as exc:
            layout, problem = [], str(exc)
        length = sum(b["length_mm"] for b in layout)
        out.append({"paper": pid, "paper_name": paper.name, "roll_width_mm": paper.roll_width_mm,
                    "prints": p["prints"], "jobs": [{"id": k, "name": v} for k, v in p["jobs"].items()],
                    "length_mm": round(length), "sheets": len(layout), "layout": layout, "problem": problem,
                    "exact": p["prints"] <= POOL_SEARCH_MAX,
                    "efficiency": round(sum(b["used"] * b["length_mm"] for b in layout) / length, 3) if length else 0})
    return sorted(out, key=lambda x: -x["prints"])


def release_roll(cfg: Config, paper_id: str, by: str = "") -> str:
    """Send all waiting roll prints of one paper (all jobs) to the printer as one roll print."""
    if paper_id not in cfg.papers:
        raise ManualError("Unbekanntes Papier")
    if not cfg.papers[paper_id].roll:
        raise ManualError(f"{cfg.papers[paper_id].name} gibt es nur als Einzelblatt")
    eid = _new_entry_id()
    items, photos, jobs = [], {}, []
    for j in list_jobs(cfg):
        with editing(cfg, j["id"], layout=True) as job:
            mine = [p for p in job["pool"] if not p.get("release") and p["paper"] == paper_id]
            if not mine:
                continue
            for p in mine:
                p["release"] = eid
                items.append({**{k: p[k] for k in ("id", "photo", "w", "h", "fit", "copies", "borderless")},
                              **_look(p.get("border_mm"), p.get("crop")),
                              "job": job["id"], "job_name": job["name"]})
                photos[f"{job['id']}/{p['photo']}"] = {**_photo_info(job, p["photo"]), "job": job["id"]}
            job["releases"].insert(0, {"id": eid, "kind": "roll", "at": db.now_iso(), "paper": paper_id,
                                       "count": sum(p["copies"] for p in mine), "label": f"Rolle · {cfg.papers[paper_id].name}",
                                       "photos": sorted({p["photo"] for p in mine})})
            jobs.append(job["name"])
    if not items:
        raise ManualError(f"Keine wartenden Rollendrucke auf {cfg.papers[paper_id].name}")
    paper = cfg.papers[paper_id]
    entry = {"id": eid, "kind": "roll", "job": None, "job_name": ", ".join(jobs), "items": items, "photos": photos,
             "page": {"kind": "roll", "w": paper.roll_width_mm, "h": None, "name": "Rolle", "paper": paper_id,
                      "paper_name": paper.name, "borderless": False, "label": f"Rolle · {paper.name}"},
             "medium": {"kind": "roll", "paper": paper_id}, "requested_at": db.now_iso(), "by": str(by)[:80]}
    _write_json(_request_dir(cfg) / f"{eid}.json", entry)
    log.info("Rollendruck %s freigegeben: %s, %d Drucke", eid, paper_id, sum(i["copies"] for i in items))
    return eid


def back_to_pool(cfg: Config, job_id: str, release_id: str) -> dict:
    """A roll print that failed or was cancelled at the printer: its prints wait again."""
    status = results(cfg).get(release_id, {}).get("status")
    if status not in ("fehler", "abgebrochen", "unklar"):
        raise ManualError("Nur nach einem Fehler oder Abbruch am Drucker")
    with editing(cfg, job_id, layout=True) as job:
        for p in job["pool"]:
            if p.get("release") == release_id:
                p["release"] = None
    return job


def preview(cfg: Config, job_id: str, sheet_id: str) -> Path:
    """The PDF of one sheet without printing (a trial layout, cleaned up like the others)."""
    job = load_job(cfg, job_id)
    sheet = next((s for s in job["sheets"] if s["id"] == sheet_id), None)
    if sheet is None or not sheet["items"]:
        raise ManualError("Bogen leer oder unbekannt")
    no = job["sheets"].index(sheet) + 1
    entry = {"id": "V", "kind": "sheet", "job": job_id, "job_name": job["name"], "sheet_no": no,
             "medium": sheet["medium"], "options": job["options"], "items": sheet["items"],
             "photos": {i["photo"]: {**_photo_info(job, i["photo"]), "job": job_id} for i in sheet["items"]}}
    name = f"vorschau_manuell_{job_id}_{no}_{datetime.now().strftime('%H%M%S')}"
    plan, rows, geo, _pg = _sheet_plan(cfg, entry, [f"{job_id}-{i['id']}" for i in sheet["items"]])
    files = render.build(cfg, None, plan, name, sheet=geo, rows=rows)
    return files.pdf


# ---------------------------------------------------------------- at the printer: the station

def _queue_load(cfg: Config) -> dict:
    return _read_json(cfg.paths.manual_queue, {"entries": []}) or {"entries": []}


@contextmanager
def _queue(cfg: Config):
    with _file_lock(cfg.paths.manual_queue):
        data = _queue_load(cfg)
        yield data
        done = [e for e in data["entries"] if e["status"] in FINISHED]
        if len(done) > 100:                                      # keep the last 100 finished ones
            drop = {e["id"] for e in sorted(done, key=lambda e: e.get("done_at") or "")[:len(done) - 100]}
            data["entries"] = [e for e in data["entries"] if e["id"] not in drop]
        _write_json(cfg.paths.manual_queue, data)


def _report(cfg: Config, e: dict) -> None:
    """Tell the online tool what became of a release (only the printer PC writes these)."""
    if e.get("source") == "shop":                   # made here from shop orders: nothing online to tell
        return
    _write_json(_result_dir(cfg) / f"{e['id']}.json",
                {"id": e["id"], "status": e["status"], "message": e.get("message"), "batches": e.get("batches", []),
                 "received_at": e.get("received_at"), "confirmed_at": e.get("confirmed_at"), "done_at": e.get("done_at")})


def take_requests(cfg: Config) -> int:
    """Move released work from steuerung/manuell/ into the station queue."""
    folder = _request_dir(cfg)
    if not folder.is_dir():
        return 0
    n = 0
    with _queue(cfg) as q:
        known = {e["id"] for e in q["entries"]}
        for f in sorted(folder.glob("M*.json")):
            e = _read_json(f)
            if not isinstance(e, dict) or not ENTRY_ID.match(str(e.get("id", ""))):
                continue
            if e["id"] not in known:
                e.update(status="wartet", received_at=db.now_iso(), confirmed_at=None, done_at=None, message=None,
                         batches=[])
                try:
                    e["length_mm"] = _need(cfg, e)
                except (ManualError, KeyError, ValueError) as exc:
                    e["length_mm"] = None
                    log.warning("Druckstation: %s lässt sich nicht anordnen: %s", e["id"], exc)
                q["entries"].append(e)
                _report(cfg, e)
                n += 1
            f.unlink(missing_ok=True)
    if n:
        log.info("Druckstation: %d neue Freigabe(n)", n)
    return n


def _photo_path(cfg: Config, info: dict) -> Path:
    if info.get("path"):                            # a shop order: the image in the print store
        return Path(info["path"])
    return _dir(cfg, info["job"]) / Path(info["file"]).name


def _missing(cfg: Config, e: dict) -> list[str]:
    return [i["name"] for i in e["photos"].values() if not _photo_path(cfg, i).is_file()]


def _roll_items(e: dict) -> list[tuple[str, dict, dict]]:
    """(item id, roll item, photo) for every copy."""
    out, n = [], 0
    for it in e["items"]:
        info = e["photos"][f"{it['job']}/{it['photo']}"]
        for _ in range(it["copies"]):
            n += 1
            out.append((f"{e['id']}-{n}", it, info))
    return out


def _row(cfg: Config, iid: str, paper: str, it: dict, info: dict, job_id: str, job_name: str, labels: bool = True) -> dict:
    who = info.get("submitter")
    label = f"{who} · {job_name}" if who else job_name
    now = db.now_iso()
    return {"item_id": iid, "order_id": f"manuell-{job_id}", "paper_id": paper, "width_mm": it["w"], "height_mm": it["h"],
            "fit": it.get("fit", "fill"), "image_path": str(_photo_path(cfg, info)),
            "source_dpi": round(effective_dpi(info, it), 1), "status": "batched", "batch_id": None,
            "created_at": now, "ingested_at": now, "note": f"Anlass: {job_name}", "border_mm": float(it.get("border_mm") or 0),
            "crop": json.dumps(it["crop"]) if it.get("crop") else None,
            "due": None, "label": label[:80] if labels else None, "reprint_of": None, "reprint_from": None}


def _sheet_plan(cfg: Config, e: dict, ids: list[str], conn: sqlite3.Connection | None = None):
    """A sheet as a plan. Shop orders (source «shop») print their own items (conn needed); event
    prints get new rows with the given ids."""
    medium, options, items = e["medium"], e["options"], e["items"]
    pg = page(cfg, medium, options, items)
    placements, rows = [], {}
    for item, iid in zip(items, ids):
        x, y, w, h = _rect(item)
        placements.append(Placement(iid, x, y, w, h, bool(item.get("rot"))))
        if e.get("source") == "shop":
            row = conn.execute("SELECT * FROM items WHERE item_id=?", (iid,)).fetchone()
            if row is None:
                raise ManualError(f"Druck {iid} gibt es nicht mehr")
            rows[iid] = dict(row)
        else:
            rows[iid] = _row(cfg, iid, medium["paper"], item, e["photos"][item["photo"]], e["job"], e["job_name"])
    area = sum(p.w * p.h for p in placements)
    plan = Plan(paper_id=medium["paper"], item_ids=ids, packing=Packing(placements, pg["h"], "manuell"),
                length_mm=pg["h"], efficiency=area / (pg["w"] * pg["h"]), should_print=True,
                reason=f"Anlass {e['job_name']} · Bogen {e.get('sheet_no')} · {pg['label']}", left_over=0)
    plain = pg["borderless"]
    geo = render.SheetGeometry(pg["w"], pg["h"], 0.0, 0.0, header=False, marks=options["marks"] and not plain,
                               labels=options["labels"] and not plain, gutter_mm=options["gutter_mm"])
    return plan, rows, geo, pg


def _roll_plans(cfg: Config, e: dict, skip: set[str] = frozenset(), search: int = planner.SEARCH_ITERATIONS) -> list[tuple]:
    """The roll print as batches: normal prints nested together (as long as a batch may be),
    each borderless print on its own as wide as the roll. skip: prints already printed."""
    paper = cfg.paper(e["medium"]["paper"])
    lay = cfg.layout
    copies = [c for c in _roll_items(e) if c[0] not in skip]
    by_id = {iid: (it, info) for iid, it, info in copies}
    plans = []
    normal = [Rect(iid, it["w"], it["h"]) for iid, it, _ in copies if not it.get("borderless")]
    if normal:
        packs = _split_pack(normal, paper.roll_width_mm - 2 * lay.side_margin_mm,
                            lay.max_length_mm - lay.lead_margin_mm - lay.trail_margin_mm, lay.gutter_mm,
                            f"Rolle {paper.name}", search=search)
        for pk in packs:
            ids = [p.id for p in pk.placements]
            rows = {iid: _row(cfg, iid, paper.id, by_id[iid][0], by_id[iid][1], by_id[iid][0]["job"],
                              by_id[iid][0]["job_name"]) for iid in ids}
            length = planner.sheet_length(cfg, pk)
            plans.append((Plan(paper.id, ids, pk, length, pk.item_area / (paper.roll_width_mm * length), True,
                               f"Anlass-Rollendruck {e['id']} · {paper.name}", 0), rows, None, False))
    for iid, it, info in copies:
        if not it.get("borderless"):
            continue
        rot = abs(it["w"] - paper.roll_width_mm) >= 0.5          # the side as wide as the roll goes across
        ph = it["w"] if rot else it["h"]
        pk = Packing([Placement(iid, 0.0, 0.0, paper.roll_width_mm, ph, rot)], ph, "randlos")
        geo = render.SheetGeometry(paper.roll_width_mm, ph, 0.0, 0.0, header=False, marks=False, labels=False)
        rows = {iid: _row(cfg, iid, paper.id, it, info, it["job"], it["job_name"], labels=False)}
        plans.append((Plan(paper.id, [iid], pk, ph, 1.0, True, f"Anlass-Rollendruck {e['id']} · randlos", 0),
                      rows, geo, True))
    return plans


def _print_plan(cfg: Config, conn: sqlite3.Connection, plan: Plan, rows: dict, geo, sheet: bool, borderless: bool,
                medium: str = "roll", existing: bool = False) -> dict:
    """Build and send one page; its prints go straight into a batch. Call under runner.lock().
    medium: roll or sheet:<format> (for the print book). existing: the rows are shop prints
    waiting at the station (status «station»), not new event prints."""
    base = runner.new_batch_id(conn, plan.paper_id) + "_anlass"
    batch_id, n = base, 1
    while conn.execute("SELECT 1 FROM batches WHERE batch_id=?", (batch_id,)).fetchone():
        n += 1
        batch_id = f"{base}{n}"
    cols = list(next(iter(rows.values())))
    conn.execute("BEGIN")
    conn.execute("INSERT INTO batches(batch_id, paper_id, status, reason, length_mm, efficiency, created_at, medium)"
                 " VALUES(?,?,'building',?,?,?,?,?)",
                 (batch_id, plan.paper_id, plan.reason, plan.length_mm, plan.efficiency, db.now_iso(), medium))
    for r in rows.values():
        r["batch_id"] = batch_id
        if existing:
            if conn.execute("UPDATE items SET status='batched', batch_id=? WHERE item_id=? AND status='station'",
                            (batch_id, r["item_id"])).rowcount != 1:
                conn.execute("ROLLBACK")
                raise ManualError(f"Druck {r['item_id']} wartet nicht mehr an der Druckstation")
            r["status"] = "batched"
        else:
            conn.execute(f"INSERT INTO items({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [r[c] for c in cols])
    conn.execute("COMMIT")

    def fail(status: str, message: str) -> dict:
        conn.execute("BEGIN")
        conn.execute("UPDATE batches SET status=?, error=? WHERE batch_id=?", (status, message, batch_id))
        if not existing:
            conn.execute("DELETE FROM items WHERE batch_id=?", (batch_id,))      # never into the queue
        elif status != "unknown":                    # shop prints wait at the station again
            conn.execute("UPDATE items SET status='station', batch_id=NULL WHERE batch_id=?", (batch_id,))
        conn.execute("COMMIT")
        return {"batch_id": batch_id, "status": status, "message": message}

    try:
        files = render.build(cfg, conn, plan, batch_id, sheet=geo, rows=rows)
    except (render.RenderItemError, OSError, ValueError) as exc:
        return fail("discarded", f"nicht gebaut: {exc}")
    ox, oy = (geo.origin_x_mm, geo.origin_y_mm) if geo else (cfg.layout.side_margin_mm, cfg.layout.lead_margin_mm)
    width = geo.width_mm if geo else cfg.paper(plan.paper_id).roll_width_mm
    layout = {"page_w": width, "page_h": plan.length_mm,
              "items": [{"id": p.id, "x": round(ox + p.x, 1), "y": round(oy + p.y, 1), "w": p.w, "h": p.h}
                        for p in plan.packing.placements]}
    conn.execute("UPDATE batches SET status='sending', pdf_path=?, preview_path=?, layout=? WHERE batch_id=?",
                 (str(files.pdf), str(files.preview), json.dumps(layout), batch_id))
    try:
        msg = backends.send(cfg, cfg.paper(plan.paper_id), files.pdf, sheet=sheet, borderless=borderless)
    except backends.SendFailed as exc:
        log.error("Anlass-Druck %s nicht gedruckt: %s", batch_id, exc)
        return fail("failed" if exc.safe_to_retry else "unknown", str(exc))
    runner.mark_printed(conn, batch_id)
    log.info("Anlass-Druck %s: %s", batch_id, msg)
    return {"batch_id": batch_id, "status": "sent", "message": msg}


def _need(cfg: Config, e: dict, skip: set[str] = frozenset(), search: int = 0) -> float:
    """Roll length (mm) a roll release takes; for a sheet the number of sheets (1)."""
    if e["kind"] != "roll":
        return 1
    return round(sum(plan.length_mm for plan, *_ in _roll_plans(cfg, e, skip, search)), 1)


def _sheet_stock_key(e: dict) -> str:
    m = e["medium"]
    return stock.sheet_key(m.get("format"), m.get("width_mm"), m.get("height_mm"))


def stock_problem(cfg: Config, conn: sqlite3.Connection, e: dict, need_mm: float | None = None) -> str | None:
    """Why this release cannot be printed with the paper in stock (None: it can)."""
    paper = e["page"]["paper"]
    if e["kind"] == "sheet":
        return stock.sheet_check(cfg, conn, paper, _sheet_stock_key(e), 1)
    need = need_mm if need_mm is not None else e.get("length_mm")
    if need is None:
        need = _need(cfg, e, set(e.get("sent_items", [])))
    return stock.roll_check(cfg, conn, paper, need)


def load_instruction(cfg: Config, conn: sqlite3.Connection, e: dict) -> dict:
    """What has to be in the printer, in words for the person at the printer."""
    pg = e["page"]
    paper = pg["paper_name"]
    if e["kind"] == "roll":
        width = cfg.papers[pg["paper"]].roll_width_mm if pg["paper"] in cfg.papers else pg["w"]
        loaded = loaded_paper(cfg, conn)
        extra = " Randlose Drucke dabei: Treiber randlos." if any(i.get("borderless") for i in e["items"]) else ""
        if loaded == pg["paper"]:
            return {"change": False, "text": f"Rolle {paper} ({width:g} mm) ist eingelegt.{extra}",
                    "confirm": f"Rolle {paper} ist drin – drucken"}
        now = cfg.papers[loaded].name if loaded in cfg.papers else loaded
        return {"change": True, "text": f"Rolle wechseln: {now} herausnehmen, {paper} ({width:g} mm) einlegen.{extra}",
                "confirm": f"Rolle {paper} eingelegt – drucken"}
    rand = " randlos" if pg["borderless"] else ""
    return {"change": True,
            "text": f"Einzelblatt {pg['name']} ({pg['w']:g}×{pg['h']:g} mm){rand}, {paper}: hochkant in den "
                    "oberen Einzug legen, kurze Seite voran.",
            "confirm": "Blatt eingelegt – drucken"}


def _summary(cfg: Config, e: dict) -> list[dict]:
    """Every print of a release, for the person at the printer: what exactly comes out."""
    out = []
    if e["kind"] == "roll":
        for it in e["items"]:
            info = e["photos"][f"{it['job']}/{it['photo']}"]
            out.append({"job": it["job"], "photo": it["photo"], "name": info["name"], "who": info.get("submitter"),
                        "event": it["job_name"], "w": it["w"], "h": it["h"], "copies": it["copies"],
                        "fit": it["fit"], "borderless": it.get("borderless", False),
                        "dpi": round(effective_dpi(info, it))})
    else:
        same: dict[tuple, dict] = {}                 # the same photo in the same size: one row
        for it in e["items"]:
            key = (it["photo"], it["w"], it["h"], it["fit"], it.get("border_mm") or 0, json.dumps(it.get("crop")))
            if key in same:
                same[key]["copies"] += 1
                continue
            info = e["photos"][it["photo"]]
            same[key] = {"job": e["job"], "photo": it["photo"], "name": info["name"], "who": info.get("submitter"),
                         "event": e["job_name"], "w": it["w"], "h": it["h"], "copies": 1, "fit": it["fit"],
                         "borderless": e["page"]["borderless"],
                         "dpi": round(info["dpi"] if info.get("dpi") else effective_dpi(info, it))}
        out = list(same.values())
    for p in out:
        p["quality"] = quality.judge(cfg, p["dpi"], p["w"], p["h"])
    return out


def station_view(cfg: Config, conn: sqlite3.Connection) -> dict:
    take_requests(cfg)
    take_shop_sheets(cfg, conn)
    entries = _queue_load(cfg)["entries"]
    waiting = [e for e in entries if e["status"] in OPEN + ACTIVE]
    done = sorted((e for e in entries if e["status"] in FINISHED), key=lambda e: e.get("done_at") or "",
                  reverse=True)[:15]
    out = []
    for e in waiting + done:
        view = {k: e.get(k) for k in ("id", "kind", "source", "due", "job", "job_name", "sheet_no", "status", "requested_at", "by",
                                      "confirmed_at", "done_at", "message", "batches", "page")}
        view["load"] = load_instruction(cfg, conn, e)
        view["prints"] = _summary(cfg, e)
        view["count"] = sum(p["copies"] for p in view["prints"])
        view["missing"] = _missing(cfg, e) if e["status"] in OPEN else []
        view["length_mm"] = e.get("length_mm") if e["kind"] == "roll" else None
        view["stock"] = stock_problem(cfg, conn, e) if e["status"] in OPEN else None
        view["stock_format"] = _sheet_stock_key(e) if e["kind"] == "sheet" else None
        if e["kind"] == "sheet":
            view["layout"] = {"w": e["page"]["w"], "h": e["page"]["h"],
                              "items": [{"photo": i["photo"], "job": e["job"], "x": i["x"], "y": i["y"], "w": i["w"],
                                         "h": i["h"], "rot": i.get("rot", False), "fit": i["fit"],
                                         "border_mm": i.get("border_mm") or 0, "crop": i.get("crop")} for i in e["items"]]}
        out.append(view)
    loaded = loaded_paper(cfg, conn)
    return {"waiting": [v for v in out if v["status"] in OPEN + ACTIVE],
            "done": [v for v in out if v["status"] in FINISHED],
            "loaded_paper": loaded, "loaded_name": cfg.papers[loaded].name if loaded in cfg.papers else loaded,
            "backend": cfg.printer.backend}


def _entry(q: dict, entry_id: str) -> dict:
    e = next((e for e in q["entries"] if e["id"] == entry_id), None)
    if e is None:
        raise ManualError("Nicht in der Druckstation")
    return e


def station_action(cfg: Config, conn: sqlite3.Connection, entry_id: str, action: str) -> str:
    """first / later: order; cancel: not printed (goes back online as «abgebrochen»);
    retry: wait again after an error; done: an unclear one did come out of the printer."""
    with _queue(cfg) as q:
        e = _entry(q, entry_id)
        if action in ("first", "later", "cancel") and e["status"] not in OPEN:
            raise ManualError("Dieser Auftrag wartet nicht mehr")
        if action == "first":
            q["entries"].remove(e)
            q["entries"].insert(0, e)
            return "Kommt als Nächstes"
        if action == "later":
            q["entries"].remove(e)
            q["entries"].append(e)
            return "Ans Ende verschoben"
        if action == "cancel":
            e.update(status="abgebrochen", done_at=db.now_iso(), message="an der Druckstation abgebrochen")
            _report(cfg, e)
            if e.get("source") == "shop":            # the orders stay: held until someone releases them
                conn.executemany("UPDATE items SET status='held', note=? WHERE item_id=? AND status='station'",
                                 [("An der Druckstation abgebrochen", i["id"]) for i in e["items"]])
                return "Abgebrochen: die Drucke sind zurückgestellt (in der Übersicht wieder freigeben)"
            return "Abgebrochen: online kann er wieder freigegeben werden"
        if action == "retry":
            if e["status"] not in ("fehler", "unklar"):
                raise ManualError("Nichts zu wiederholen")
            if e.get("source") == "shop":
                raise ManualError("Shop-Bestellungen kommen nach einem Fehler von selbst wieder an die Druckstation")
            e.update(status="wartet", confirmed_at=None, done_at=None, message=None)
            _report(cfg, e)
            return "Wartet wieder auf Bestätigung"
        if action == "done":
            if e["status"] not in ("unklar", "druckt", "bestätigt"):
                raise ManualError("Nur bei unklarem Status")
            for b in e.get("batches", []):
                if b["status"] == "unknown":
                    runner.mark_printed(conn, b["batch_id"])
            e.update(status="gedruckt", done_at=db.now_iso(), message="von Hand als gedruckt bestätigt")
            _report(cfg, e)
            return "Als gedruckt bestätigt"
    raise ManualError("Unbekannte Aktion")


def confirm(cfg: Config, conn: sqlite3.Connection, entry_id: str, by: str = "") -> dict:
    """Someone at the printer confirms the paper is loaded. A roll: it is now the loaded paper."""
    with _queue(cfg) as q:
        e = _entry(q, entry_id)
        if e["status"] not in OPEN:
            raise ManualError("Dieser Auftrag wartet nicht mehr")
        if any(x["status"] in ACTIVE for x in q["entries"]):
            raise ManualError("Es wird gerade etwas anderes gedruckt")
        missing = _missing(cfg, e)
        if missing:
            raise ManualError(f"Fotos fehlen noch (Google Drive lädt?): {', '.join(missing[:5])}")
        short = stock_problem(cfg, conn, e)
        if short:
            raise ManualError(short)
        e.update(status="bestätigt", confirmed_at=db.now_iso(), confirmed_by=str(by)[:80])
        _report(cfg, e)
    if e["kind"] == "roll" and loaded_paper(cfg, conn) != e["page"]["paper"]:
        db.set_meta(conn, "loaded_paper", e["page"]["paper"])
        log.info("Druckstation: Rolle gewechselt auf %s", e["page"]["paper"])
    log.info("Druckstation: %s (%s) bestätigt", e["job_name"], e["page"]["label"])
    return e


def unconfirm(cfg: Config, entry_id: str) -> None:
    with _queue(cfg) as q:
        e = _entry(q, entry_id)
        if e["status"] == "bestätigt":
            e.update(status="wartet", confirmed_at=None)
            _report(cfg, e)


def print_entry(cfg: Config, conn: sqlite3.Connection, entry_id: str, wait_seconds: float = 600) -> str:
    """Print a confirmed release (python -m autoprint print-station)."""
    with _queue(cfg) as q:
        e = _entry(q, entry_id)
        if e["status"] != "bestätigt":
            raise ManualError("Nicht bestätigt")
        e["status"] = "druckt"
        _report(cfg, e)

    sent = set(e.get("sent_items", []))            # a retry prints only what did not come out

    def go():
        if e["kind"] == "roll":
            plans = _roll_plans(cfg, e, sent)
            need = sum(p[0].length_mm for p in plans)
        else:
            ids = ([i["id"] for i in e["items"]] if e.get("source") == "shop"
                   else [f"{e['id']}-{n + 1}" for n in range(len(e["items"]))])
            plan, rows, geo, pg = _sheet_plan(cfg, e, ids, conn)
            plans, need = [(plan, rows, geo, pg["borderless"])], 1
        short = stock_problem(cfg, conn, e, need)
        if short:                                   # the whole release fits, or nothing is printed
            raise ManualError(short)
        out = []
        for plan, rows, geo, borderless in plans:
            r = _print_plan(cfg, conn, plan, rows, geo, sheet=e["kind"] == "sheet", borderless=borderless,
                            medium=f"sheet:{_sheet_stock_key(e)}" if e["kind"] == "sheet" else "roll",
                            existing=e.get("source") == "shop")
            out.append(r)
            if r["status"] in ("sent", "unknown"):  # unknown: rather count it
                costs.book(cfg, conn, r["batch_id"])
                if e["kind"] == "roll":
                    stock.use_roll(conn, plan.paper_id, plan.length_mm, r["batch_id"])
                else:
                    stock.use_sheets(conn, plan.paper_id, _sheet_stock_key(e), 1, r["batch_id"])
            if r["status"] != "sent":
                break                               # stop at the first problem
            sent.update(plan.item_ids)
        return out
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                with runner.lock(cfg):
                    batches = go()
                break
            except runner.Locked:
                if time.monotonic() > deadline:
                    raise ManualError("Ein Drucklauf ist seit 10 Minuten aktiv. Später nochmals versuchen.") from None
                time.sleep(3)
        bad = [b for b in batches if b["status"] != "sent"]
        if not bad:
            status, message = "gedruckt", f"{len(batches)} Bogen gedruckt: " + "; ".join(b["message"] for b in batches)
        else:
            status = "unklar" if bad[0]["status"] == "unknown" else "fehler"
            message = bad[0]["message"] + (f" ({len(batches) - 1} Bogen davor gedruckt)" if len(batches) > 1 else "")
    except (ManualError, OSError, ValueError, KeyError) as exc:
        batches, status, message = [], "fehler", str(exc)
    with _queue(cfg) as q:
        e = _entry(q, entry_id)
        e.update(status=status, message=message, batches=e.get("batches", []) + batches, done_at=db.now_iso(),
                 sent_items=sorted(sent))
        _report(cfg, e)
    if status != "gedruckt":
        raise ManualError(f"{e['job_name']}: {message}")
    return f"{e['job_name']} ({e['page']['label']}): {message}"


# ---------------------------------------------------------------- shop orders on single sheets

SHOP_JOB = "shop"


def _shop_pages(cfg: Config, conn: sqlite3.Connection, rows: list[dict], avail: dict) -> list[tuple]:
    """Lay out shop prints waiting for single sheets: each on the smallest sheet format in stock it
    fits on (or of all formats, if none in stock: the station then asks for sheets), packed per
    paper and format. Prints that fit no sheet are held. → [(paper, format, medium, items)]"""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        key = sheet_for(cfg, r["paper_id"], r["width_mm"], r["height_mm"], avail) \
            or sheet_for(cfg, r["paper_id"], r["width_mm"], r["height_mm"])
        if key is None:
            conn.execute("UPDATE items SET status='held', note=? WHERE item_id=?",
                         ("Passt auf kein Einzelblatt des Druckers", r["item_id"]))
            log.warning("Druck %s passt auf kein Einzelblatt: zurückgestellt", r["item_id"])
            continue
        groups.setdefault((r["paper_id"], key), []).append(r)
    options = shop_options(cfg)
    pages = []
    for (paper, key), rs in groups.items():
        medium = clean_medium(cfg, _sheet_medium(cfg, paper, key))
        items = {r["item_id"]: {"id": r["item_id"], "photo": r["item_id"], "w": r["width_mm"], "h": r["height_mm"],
                                "fit": r["fit"], "border_mm": r["border_mm"] or 0.0,
                                "crop": json.loads(r["crop"]) if r["crop"] else None} for r in rs}
        for packing, pg in _pack_sheets(cfg, medium, options, list(items.values())):
            # the prints together in the middle of the printable area, not in a corner
            used_w = max(pl.x + pl.w for pl in packing.placements)
            used_h = max(pl.y + pl.h for pl in packing.placements)
            dx = max(0.0, (pg["x1"] - pg["x0"] - used_w) / 2)
            dy = max(0.0, (pg["limit"] - pg["y0"] - used_h) / 2)
            placed = []
            for pl in packing.placements:
                it = dict(items[pl.id])
                it.update(x=round(pg["x0"] + dx + pl.x, 1), y=round(pg["y0"] + dy + pl.y, 1), rot=pl.rotated)
                placed.append(it)
            pages.append((paper, key, medium, placed))
    return pages


def take_shop_sheets(cfg: Config, conn: sqlite3.Connection) -> int:
    """Shop orders on papers without a roll are printed on single sheets at the station: their
    prints wait as «station» (never in a print run) and are laid out on sheets here. Waiting sheets
    are laid out anew when prints come or go, so new orders fill the sheets too. Returns the number
    of sheets waiting at the station."""
    sheet_papers = [p.id for p in cfg.papers.values() if not p.roll]
    if sheet_papers:
        conn.execute(f"UPDATE items SET status='station' WHERE status='queued'"
                     f" AND paper_id IN ({','.join('?' * len(sheet_papers))})", sheet_papers)
    rows = [dict(r) for r in conn.execute("SELECT * FROM items WHERE status='station'"
                                          " ORDER BY COALESCE(due, '9999-12-31'), created_at, item_id")]
    with _queue(cfg) as q:
        mine = [e for e in q["entries"] if e.get("source") == "shop"]
        taken = {i["id"] for e in mine if e["status"] in ACTIVE for i in e["items"]}
        free = [r for r in rows if r["item_id"] not in taken]
        try:
            pages = _shop_pages(cfg, conn, free, usable_stock(cfg, stock.overview(cfg, conn))) if free else []
        except ManualError as exc:
            log.warning("Shop-Einzelblätter lassen sich nicht anordnen: %s", exc)
            return 0
        sig = json.dumps([[p, k, [(i["id"], i["x"], i["y"], i["rot"]) for i in items]] for p, k, _m, items in pages])
        waiting = [e for e in mine if e["status"] in OPEN]
        if sig == q.get("shop_sig") and len(waiting) == len(pages):
            return len(pages)
        q["entries"] = [e for e in q["entries"] if not (e.get("source") == "shop" and e["status"] in OPEN)]
        by_id = {r["item_id"]: r for r in rows}
        now = db.now_iso()
        for n, (paper, key, medium, items) in enumerate(pages, 1):
            pg = page(cfg, medium, shop_options(cfg), items)
            orders = sorted({by_id[i["id"]]["order_id"] for i in items})
            dues = sorted(by_id[i["id"]]["due"] for i in items if by_id[i["id"]]["due"])
            q["entries"].append({
                "id": _new_entry_id(), "kind": "sheet", "source": "shop", "job": SHOP_JOB,
                "job_name": "Shop: Bestellung " + ", ".join(orders), "sheet_id": None, "sheet_no": n,
                "medium": medium, "options": shop_options(cfg), "items": items, "due": dues[0] if dues else None,
                "photos": {i["id"]: {"path": by_id[i["id"]]["image_path"], "file": Path(by_id[i["id"]]["image_path"]).name,
                                     "name": f"{i['id']} · {stats_size(i['w'], i['h'])}",
                                     "submitter": by_id[i["id"]]["label"], "dpi": by_id[i["id"]]["source_dpi"]}
                           for i in items},
                "page": {k: pg[k] for k in ("kind", "w", "h", "name", "label", "paper", "paper_name", "borderless")},
                "requested_at": now, "by": "Shop", "status": "wartet", "received_at": now, "confirmed_at": None,
                "done_at": None, "message": None, "batches": [], "length_mm": None})
        q["shop_sig"] = sig
    if pages:
        log.info("Druckstation: %d Einzelblatt-Bogen aus Shop-Bestellungen", len(pages))
    return len(pages)


def stats_size(w: float, h: float) -> str:
    return f"{w / 10:g}×{h / 10:g} cm"


def shop_thumb(cfg: Config, conn: sqlite3.Connection, item_id: str) -> Path:
    """A small picture of a shop print for the station (made once, kept in local tmp)."""
    row = conn.execute("SELECT image_path FROM items WHERE item_id=?", (item_id,)).fetchone()
    if row is None:
        raise ManualError("Druck nicht gefunden")
    out = cfg.paths.tmp / "station-thumbs" / f"{re.sub(r'[^A-Za-z0-9_-]', '_', item_id)}.jpg"
    if not out.is_file():
        out.parent.mkdir(parents=True, exist_ok=True)
        img, _info = colorpipe.preview(Path(row["image_path"]), THUMB_PX)
        img.save(out, "JPEG", quality=80)
    return out


def waiting_count(cfg: Config) -> int:
    take_requests(cfg)
    return sum(1 for e in _queue_load(cfg)["entries"] if e["status"] in OPEN)


# ---------------------------------------------------------------- for the online admin page

def release_state(cfg: Config, job: dict) -> list[dict]:
    res = results(cfg)
    out = []
    for r in job["releases"]:
        got = res.get(r["id"])
        out.append({**r, "status": got["status"] if got else "unterwegs",   # not yet at the printer PC
                    "message": got.get("message") if got else None})
    return out


def view(cfg: Config, job: dict, offered: list[str] | None = None, overview: dict | None = None) -> dict:
    """Everything the admin page needs. offered: papers for events (default all); overview: the
    paper stock (what guest prints can be assigned to)."""
    spec = cfg.model.sheets if cfg.model else None
    sizes = shop_sizes(cfg)
    for f in (spec.formats if spec else []):
        pair = sorted([f.width_mm, f.height_mm])
        if pair not in sizes:
            sizes.append(pair)
    releases = release_state(cfg, job)
    on, avail = job["submit"].get("papers"), usable_stock(cfg, overview)
    guest_sizes = job["submit"].get("sizes") or shop_sizes(cfg)
    rel = {r["id"]: r for r in releases}
    price = (overview or {}).get("costs")

    def cost(it: dict, paper: str):
        c = costs.print_cost(cfg, price, paper, it["w"], it["h"], it.get("border_mm") or 0)["cents"] if price and paper in cfg.papers else None
        return None if c is None else round(c)
    pool = [{**p, "cost_cents": cost(p, p["paper"]), "state": rel.get(p.get("release"), {}).get("status", "pool") if p.get("release") else "pool"}
            for p in job["pool"]]
    return {
        "job": job,
        "check": check(cfg, job),
        "pool": pool,
        "releases": releases,
        "busy_sheets": sorted(_released_sheets(cfg, job)),
        "inbox": inbox(cfg, job, overview),
        "papers": [{"id": p.id, "name": p.name, "roll_width_mm": p.roll_width_mm, "roll": p.roll,
                    "borderless_roll": borderless_ok(cfg, {"kind": "roll", "paper": p.id}),
                    "active": not on or p.id in on,                # switched on for this event
                    "largest": limits.largest(cfg, p.id),          # for every event
                    "limit": limits.largest(cfg, p.id, _event_limit(job, p.id)),
                    "guest_sizes": [s for s in guest_sizes         # what guests could choose now
                                    if not limits.problem(cfg, p.id, *s, _event_limit(job, p.id)) and targets(cfg, job, {"paper": p.id, "w": s[0], "h": s[1]}, avail)]}
                   for p in cfg.papers.values() if offered is None or p.id in offered],
        "sheet_formats": [{"id": f.id, "name": f.name, "width_mm": f.width_mm, "height_mm": f.height_mm}
                          for f in spec.formats] if spec else [],
        "sheet_borderless": bool(spec and spec.borderless),
        "sheet_limits": {"width_min_mm": spec.width_min_mm, "width_max_mm": spec.width_max_mm,
                         "length_max_mm": spec.length_max_mm} if spec else None,
        "sizes": sorted(sizes, key=lambda s: s[0] * s[1]),
        "shop_sizes": shop_sizes(cfg),
        "quality": quality.rules(cfg),
        "presets": sorted(presets(cfg), key=str.lower),
        "switches": switches(cfg, job, avail),
        "side_margin_mm": cfg.layout.side_margin_mm,
    }


def cleanup(cfg: Config, conn: sqlite3.Connection, dry: bool, removed: list[str]) -> None:
    """Jobs not changed for cleanup.manual_days, unless something of them is still on its way."""
    days = cfg.cleanup.manual_days
    if not days or not cfg.paths.manual.is_dir():
        return
    for folder in cfg.paths.manual.iterdir():
        if not JOB_ID.match(folder.name):
            continue
        job_file = folder / "job.json"
        stamp = (job_file if job_file.is_file() else folder).stat().st_mtime
        if time.time() - stamp <= days * 86400:
            continue
        try:
            if not dry:
                delete_job(cfg, conn, folder.name)
            removed.append(str(folder))
        except ManualError:
            continue
