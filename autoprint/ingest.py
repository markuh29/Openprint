"""Import at the printer PC («Einlesen»): photos from a USB stick, a camera card or the network
become prints without the shop.

Photos lie in the import folder (local_dir/einlesen): copied there by hand, or uploaded on the
page /einlesen of the printer PC interface. Someone chooses paper and size for them; enqueue()
then hands them over like any other source, as image + JSON in the inbox. The next run takes them
in, so they are nested, printed, reprinted and counted like shop prints. Order numbers start with
«lokal-».
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from . import colorpipe, db, intake, limits, quality
from .config import Config

THUMB_PX = 360
LARGE_PX = 1400               # for the crop editor
MAX_BYTES = 500 * 1024 * 1024
MAX_FILES = 500
PREFIX = "lokal-"


class IngestError(ValueError):
    pass


def _file(cfg: Config, name: str) -> Path:
    """A photo in the import folder; never anything outside it."""
    name = str(name)
    path = cfg.paths.ingest / name
    if not name or name.startswith(".") or Path(name).name != name or "\\" in name or path.is_symlink() \
            or not path.is_file():
        raise IngestError(f"«{name}» liegt nicht (mehr) im Einlese-Ordner")
    return path


_known: dict[tuple, dict] = {}      # (path, mtime, size) -> facts, so the page need not reopen every file


def files(cfg: Config) -> list[dict]:
    """The photos waiting in the import folder, with what is wrong with unreadable ones."""
    folder = cfg.paths.ingest
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file() or not colorpipe.accepts(path.name):
            continue
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key not in _known:
            try:
                info = colorpipe.probe(path)
                facts = {"px_w": info.width, "px_h": info.height, "color": info.color, "error": None}
            except Exception as exc:  # noqa: BLE001 - Pillow raises many types; also: still being copied
                facts = {"px_w": 0, "px_h": 0, "color": "", "error": colorpipe.reason(exc)}
            if len(_known) > 4 * MAX_FILES:
                _known.clear()
            _known[key] = facts
        out.append({"name": path.name, "bytes": st.st_size, "stamp": st.st_mtime_ns // 1_000_000, **_known[key]})
        if len(out) >= MAX_FILES:
            break
    return out


def save_upload(cfg: Config, filename: str, stream, length: int) -> str:
    """Store an uploaded photo in the import folder; an existing name gets a number."""
    name = re.sub(r"[^\w .()+-]", "_", Path(str(filename).replace("\\", "/")).name).lstrip(". ")[-120:]
    if not colorpipe.accepts(name):
        raise IngestError(f"{name or 'Datei'}: nur {colorpipe.formats_text()}")
    if not 0 < length <= MAX_BYTES:
        raise IngestError(f"{name}: Datei leer oder grösser als {MAX_BYTES // (1024 * 1024)} MB")
    folder = cfg.paths.ingest
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{secrets.token_hex(8)}.upload"
    try:
        with tmp.open("wb") as fh:
            left = length
            while left > 0:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    raise IngestError(f"{name}: Upload abgebrochen")
                fh.write(chunk)
                left -= len(chunk)
        try:
            colorpipe.probe(tmp)
        except Exception as exc:  # noqa: BLE001
            raise IngestError(f"{name}: {colorpipe.reason(exc)}") from None
        target, n = folder / name, 1
        while target.exists():
            n += 1
            target = folder / f"{Path(name).stem} ({n}){Path(name).suffix}"
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target.name


def thumb(cfg: Config, name: str, px: int = THUMB_PX) -> Path:
    path = _file(cfg, name)
    st = path.stat()
    out = cfg.paths.tmp / "einlesen-thumbs" / f"{st.st_ino}-{st.st_mtime_ns}-{st.st_size}-{px}.jpg"
    if not out.is_file():
        out.parent.mkdir(parents=True, exist_ok=True)
        for old in out.parent.iterdir():                          # of photos long gone
            if time.time() - old.stat().st_mtime > 7 * 86400:
                old.unlink(missing_ok=True)
        try:
            img, _ = colorpipe.preview(path, px)
        except Exception as exc:  # noqa: BLE001
            raise IngestError(f"{name}: {colorpipe.reason(exc)}") from None
        tmp = out.with_suffix(f".{secrets.token_hex(4)}.tmp")
        img.save(tmp, "JPEG", quality=82)
        os.replace(tmp, out)
    return out


def remove(cfg: Config, names: list) -> int:
    paths = [_file(cfg, n) for n in names]
    for p in paths:
        p.unlink()
    return len(paths)


def options(cfg: Config) -> dict:
    """What can be chosen on the page: papers and the sizes of the shop (or any other size)."""
    from . import manual
    return {"papers": [{"id": p.id, "name": p.name, "roll": p.roll, "largest": limits.largest(cfg, p.id)} for p in cfg.papers.values()],
            "sizes": manual.shop_sizes(cfg), "borders_mm": cfg.raw.get("shop", {}).get("borders_mm", [0, 10, 20]),
            "formats": colorpipe.formats_text(), "extensions": colorpipe.extensions(),
            "folder": str(cfg.paths.ingest), "quality": quality.rules(cfg)}


def _own_look(choice: dict, name: str) -> dict:
    """What was chosen for this photo alone in the crop editor: choice["looks"][name] = {crop,
    width_mm, height_mm}. The size may only be turned, and is then no longer turned to the photo."""
    looks = choice.get("looks")
    look = looks.get(name) if isinstance(looks, dict) else None
    if not isinstance(look, dict) or (choice.get("fit") or "fill") != "fill":
        return {}
    try:
        size = [float(look["width_mm"]), float(look["height_mm"])]
        same = sorted(size) == sorted((float(choice["width_mm"]), float(choice["height_mm"])))
    except (KeyError, TypeError, ValueError):
        same = False
    if not same:
        raise IngestError("Der Ausschnitt passt nicht zur gewählten Grösse")
    return {"crop": look.get("crop"), "width_mm": size[0], "height_mm": size[1], "auto_orient": False}


def enqueue(cfg: Config, conn: sqlite3.Connection, names: list, choice: dict, keep: bool = False) -> dict:
    """Hand photos over to the inbox, all with the same choice (paper, width_mm, height_mm, border_mm,
    fit, copies, due, label), and per photo the crop from the editor (looks, see _own_look). Each is checked first exactly like the intake will check it, so the
    reason for a refusal shows here and the photo stays where it is. keep: copy, do not move."""
    if not names:
        raise IngestError("Keine Fotos gewählt")
    try:
        too_big = limits.problem(cfg, choice["paper"], float(choice["width_mm"]), float(choice["height_mm"])) \
            if choice.get("paper") in cfg.papers else None
    except (KeyError, TypeError, ValueError):
        too_big = "Bitte eine Grösse angeben"
    if too_big:
        raise IngestError(too_big)
    order_id = f"{PREFIX}{datetime.now():%y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    base = {k: choice.get(k) for k in ("paper", "width_mm", "height_mm", "border_mm", "due", "label")}
    base.update(order_id=order_id, fit=choice.get("fit") or "fill", copies=choice.get("copies") or 1,
                auto_orient=True, created_at=db.now_iso())
    cfg.paths.inbox.mkdir(parents=True, exist_ok=True)
    done, problems = [], []
    for name in dict.fromkeys(str(n) for n in names):
        try:
            path = _file(cfg, name)
            item_id = f"{order_id}-{len(done) + 1}"
            image = f"{item_id}{path.suffix.lower()}"
            order = {**base, **_own_look(choice, name), "item_id": item_id}
            intake.check(cfg, conn, {**order, "image": path.name}, cfg.paths.ingest)
        except (IngestError, intake.Reject, intake.Pending) as exc:
            problems.append({"name": name, "error": str(exc)})
            continue
        # image first, then the JSON under its final name: the contract of the inbox
        (shutil.copy2 if keep else shutil.move)(str(path), cfg.paths.inbox / image)
        final = cfg.paths.inbox / f"{item_id}.json"
        tmp = final.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({**order, "image": image}, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, final)
        past = time.time() - intake.SETTLE_SECONDS - 1            # complete: the intake need not wait
        os.utime(final, (past, past))
        done.append(item_id)
    return {"order_id": order_id if done else None, "items": done, "problems": problems}


def waiting(cfg: Config) -> int:
    """Handed over, not yet taken in by a run."""
    return len(list(cfg.paths.inbox.glob(f"{PREFIX}*.json"))) if cfg.paths.inbox.is_dir() else 0
