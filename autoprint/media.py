"""Paper properties: weight, thickness, media type, drying time, cutter … and the media file of the
paper maker (Canon: .am1x), per paper.

They are a record for whoever sets up the printer and the driver queue. Nothing here is sent to the
printer: the media file is a closed format of the printer maker, so it is only kept and handed out
again, to be installed with the maker's tool. What a printer offers is in printer.toml [media].

Written only by the online admin: steuerung/papiereigenschaften.json, media files in profile/.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

FILE = "papiereigenschaften.json"
MAX_FILE_BYTES = 50 * 1024 * 1024
NUMBERS = {                       # key: (min, max, label, unit, decimals)
    "weight_gsm": (20, 2000, "Gewicht", "g/m²", 0),
    "thickness_mm": (0.02, 3, "Dicke", "mm", 3),
    "drying_min": (0, 1440, "Trocknungszeit", "Minuten", 1),
}
CHOICES = {
    "black_ink": {"PBK": "Photo Black (PBK)", "MBK": "Matte Black (MBK)"},
    "cut": {"auto": "automatisch", "eject": "erst auf Knopfdruck am Drucker", "user": "von Hand (Messer aus)"},
    "core": {"2": "2 Zoll", "3": "3 Zoll"},
}
CHOICE_LABELS = {"black_ink": "Schwarztinte", "cut": "Schnitt", "core": "Rollenkern"}
TEXTS = {"media_type": 80, "note": 500}


def clean(data: dict) -> dict:
    """Check the values from the admin page; empty ones are left out. Raises ValueError (German)."""
    if not isinstance(data, dict):
        raise ValueError("Ungültige Angaben")
    out: dict = {}
    for key, (low, high, label, unit, decimals) in NUMBERS.items():
        raw = data.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = round(float(str(raw).strip().replace(",", ".")), decimals)
        except (ValueError, OverflowError):
            raise ValueError(f"{label}: bitte eine Zahl in {unit} angeben") from None
        if not low <= value <= high:                    # also refuses nan
            raise ValueError(f"{label}: {low:g} bis {high:g} {unit}")
        out[key] = value
    for key, options in CHOICES.items():
        value = str(data.get(key) or "").strip()
        if not value:
            continue
        if value not in options:
            raise ValueError(f"{CHOICE_LABELS[key]}: unbekannte Auswahl «{value}»")
        out[key] = value
    for key, length in TEXTS.items():
        value = str(data.get(key) or "").strip()[:length]
        if value:
            out[key] = value
    return out


def read(control: Path) -> dict:
    """{paper id: properties}; an unusable file counts as empty."""
    path = control / FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {pid: p for pid, p in data.items() if isinstance(p, dict)}
    except (ValueError, OSError, AttributeError) as exc:
        logging.getLogger("autoprint").warning("%s ignoriert: %s", path, exc)
        return {}


def usable(paper_id: str, values: dict) -> dict:
    """The stored properties of one paper; values broken by hand editing are ignored."""
    file = {"file": values["file"]} if isinstance(values.get("file"), str) else {}
    try:
        return {**clean(values), **file}
    except ValueError as exc:
        logging.getLogger("autoprint").warning("%s: %s ignoriert: %s", FILE, paper_id, exc)
        return file


def _write(control: Path, data: dict) -> None:
    control.mkdir(parents=True, exist_ok=True)
    tmp = control / (FILE + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, control / FILE)


def _saved(cfg) -> dict:
    """What is stored, before changing it: a broken file must not be overwritten."""
    path = cfg.paths.control / FILE
    data = read(cfg.paths.control)
    if not data and path.is_file() and path.read_text(encoding="utf-8").strip() not in ("", "{}"):
        raise ValueError(f"{FILE} ist nicht lesbar, bitte zuerst prüfen")
    return data


def save(cfg, paper_id: str, values: dict) -> dict:
    new = clean(values)
    data = _saved(cfg)
    if name := data.get(paper_id, {}).get("file"):
        new["file"] = name
    data[paper_id] = new
    _write(cfg.paths.control, data)
    return new


def file_path(cfg, paper_id: str) -> Path | None:
    """The stored media file of a paper, if there is one."""
    ext = cfg.model.media.file_ext if cfg.model else ""
    path = cfg.paths.profiles / f"{paper_id}{ext}"
    return path if ext and path.is_file() else None


def save_file(cfg, paper_id: str, name: str, content: bytes) -> None:
    ext = cfg.model.media.file_ext if cfg.model else ""
    if not ext:
        raise ValueError("Dieser Drucker hat keine Mediendateien")
    name = re.sub(r"[\x00-\x1f]", "", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    if not name.lower().endswith(ext):
        raise ValueError(f"Bitte eine {ext}-Datei wählen")
    if not content:
        raise ValueError("Die Datei ist leer")
    if len(content) > MAX_FILE_BYTES:
        raise ValueError(f"Die Datei ist zu gross (höchstens {MAX_FILE_BYTES // 1024 ** 2} MB)")
    data = _saved(cfg)
    cfg.paths.profiles.mkdir(parents=True, exist_ok=True)
    tmp = cfg.paths.profiles / f"{paper_id}{ext}.tmp"
    tmp.write_bytes(content)
    os.replace(tmp, cfg.paths.profiles / f"{paper_id}{ext}")
    data.setdefault(paper_id, {})["file"] = name[-120:]
    _write(cfg.paths.control, data)


def remove_file(cfg, paper_id: str) -> None:
    data = _saved(cfg)
    if data.get(paper_id, {}).pop("file", None):
        _write(cfg.paths.control, data)
    if path := file_path(cfg, paper_id):
        path.unlink(missing_ok=True)


def info(cfg, paper_id: str) -> dict:
    """Properties of one paper for the admin page."""
    values = dict(cfg.papers[paper_id].media)
    name = values.pop("file", None)
    path = file_path(cfg, paper_id)
    file = None
    if path:
        name = name or path.name
        foreign = cfg.model.media.foreign_file
        file = {"name": name, "kb": round(path.stat().st_size / 1024),
                "foreign": bool(foreign and re.search(foreign, name, re.IGNORECASE))}
    return {"values": values, "file": file, "summary": summary(values)}


def summary(values: dict) -> str:
    """One line, e.g. «308 g/m² · 0.48 mm · Heavyweight Fine Art Paper»."""
    parts = [f"{values[k]:g} {unit}" for k, unit in (("weight_gsm", "g/m²"), ("thickness_mm", "mm")) if k in values]
    if values.get("media_type"):
        parts.append(values["media_type"])
    if values.get("black_ink"):
        parts.append(values["black_ink"])
    if values.get("drying_min"):
        parts.append(f"{values['drying_min']:g} min trocknen")
    if values.get("cut"):
        parts.append(f"Schnitt {CHOICES['cut'][values['cut']]}")
    if values.get("core"):
        parts.append(f"Kern {values['core']}″")
    return " · ".join(parts)
