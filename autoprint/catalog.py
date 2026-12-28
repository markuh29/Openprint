"""Paper catalogue: papers of the makers to choose from (printers/papierkatalog.toml).

It only lists what exists. Choosing a paper in the admin adds it like any other paper made there
(steuerung/papiere.json) together with its properties (media.py); from then on stock, events and
shop know it. One paper has one roll width, so another width is a paper of its own (<id>-432).

ICC profile and media file of the maker: which ones belong to a paper is in the printer model's
papierprofile.toml, the files themselves are in profile/hersteller/ (fetched by tools/profile_holen.py,
never in the repo). Adding a paper copies them to the places of an upload (<paper>.icc, media.py).
"""
from __future__ import annotations

import os
import re
import tomllib
from functools import lru_cache
from pathlib import Path

from . import colorpipe, media
from .config import Config, read_online_papers, write_online_papers
from .printers import REPO_PRINTERS

FILE = REPO_PRINTERS / "papierkatalog.toml"


@lru_cache(maxsize=1)
def papers() -> dict[str, dict]:
    return tomllib.loads(FILE.read_text(encoding="utf-8"))["papers"]


def packs(paper_id: str) -> dict[str, int]:
    """Sheets per box as the maker sells them, {format: count}; also for further widths (<id>-432)."""
    base = re.sub(r"-(\d+|blatt)$", "", paper_id)
    entry = papers().get(paper_id) or papers().get(base) or {}
    return dict(entry.get("packs", {}))


def maker_files(cfg: Config) -> dict:
    """The model's papierprofile.toml: [papers.<catalogue id>] plus where to fetch the files."""
    path = cfg.model.folder / "papierprofile.toml" if cfg.model else None
    return tomllib.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {"papers": {}}


def library(cfg: Config) -> Path:
    return cfg.paths.profiles / "hersteller"


def _missing(cfg: Config, entry: dict, paper_id: str) -> dict[str, Path]:
    """Files of the maker that are in the library while the paper has none: {"icc" | "media_file": path}."""
    paper = cfg.papers.get(paper_id)
    has = {"icc": (cfg.paths.profiles / f"{paper_id}.icc").is_file() or bool(paper and paper.icc),
           "media_file": media.file_path(cfg, paper_id) is not None}
    return {k: library(cfg) / entry[k] for k in has
            if not has[k] and entry.get(k) and (library(cfg) / entry[k]).is_file()}


def _widths(cfg: Config, entry: dict) -> list[float]:
    """Roll widths this printer takes, widest first; 0 = single sheets only."""
    low, high = (cfg.model.roll_width_min_mm, cfg.model.roll_width_max_mm) if cfg.model else (0, 1e9)
    return sorted((w for w in entry["rolls_mm"] if low <= w <= high), reverse=True) + [0]


def _existing(cfg: Config, pid: str) -> dict[float, str]:
    """{roll width: paper id} of what was already added from this entry."""
    ids = [pid, f"{pid}-blatt"] + [f"{pid}-{w:g}" for w in papers()[pid]["rolls_mm"]]
    return {cfg.papers[i].roll_width_mm: i for i in ids if i in cfg.papers}


def properties(cfg: Config, pid: str) -> dict:
    entry = papers()[pid]
    out = {k: entry[k] for k in ("weight_gsm", "thickness_mm", "black_ink") if k in entry}
    maker = maker_files(cfg)["papers"].get(pid, {})
    return {**out, **{k: maker[k] for k in ("media_type", "black_ink") if k in maker}}


def overview(cfg: Config) -> list[dict]:
    """The catalogue for the admin page. have: widths already added; fill: added, but its properties
    are empty (e.g. from papers.toml) or its profile is missing, so choosing it again completes them.
    icc: the maker's profile is in the library."""
    out, makers = [], maker_files(cfg)["papers"]
    for pid, e in papers().items():
        have, maker = _existing(cfg, pid), makers.get(pid, {})
        out.append({"id": pid, "brand": e["brand"], "name": e["name"], "weight_gsm": e["weight_gsm"],
                    "thickness_mm": e["thickness_mm"], "surface": e["surface"], "material": e["material"],
                    "widths": _widths(cfg, e), "packs": e.get("packs", {}), "have": sorted(have, reverse=True),
                    "fill": [w for w, i in have.items() if not media.info(cfg, i)["values"] or _missing(cfg, maker, i)],
                    "icc": bool(maker.get("icc")) and (library(cfg) / maker["icc"]).is_file()})
    return out


def add(cfg: Config, chosen: list) -> list[str]:
    """Add papers: [{id, roll_width_mm}]; without a width the widest roll that fits, else sheets.
    All or nothing. Returns the paper ids. Raises ValueError (German)."""
    if not isinstance(chosen, list) or not chosen or len(chosen) > 200:
        raise ValueError("Bitte mindestens ein Papier auswählen")
    new, props, ids, files, makers = {}, {}, [], {}, maker_files(cfg)["papers"]
    for c in chosen:
        pid = c.get("id") if isinstance(c, dict) else None
        if pid not in papers():
            raise ValueError("Dieses Papier steht nicht im Katalog")
        entry, widths = papers()[pid], _widths(cfg, papers()[pid])
        try:
            width = widths[0] if c.get("roll_width_mm") in (None, "") else float(c["roll_width_mm"])
        except (TypeError, ValueError):
            raise ValueError(f"{entry['name']}: ungültige Rollenbreite") from None
        if width not in widths:
            raise ValueError(f"{entry['name']}: eine Rolle mit {width:g} mm gibt es nicht")
        have = _existing(cfg, pid)
        if width in have:
            paper_id = have[width]
        else:
            label = f"{width:g} mm" if width else "nur Blatt"
            first = pid not in cfg.papers and pid not in new
            paper_id = pid if first else f"{pid}-{width:g}" if width else f"{pid}-blatt"
            if any(i in new and new[i]["roll_width_mm"] == width for i in (pid, paper_id)):
                raise ValueError(f"{entry['name']} ist doppelt ausgewählt")
            new[paper_id] = {
                "name": entry["name"] if first else f"{entry['name']} ({label})", "roll_width_mm": width,
                "description": f"{entry['surface'][0].upper()}{entry['surface'][1:]}, {entry['material']}, {entry['weight_gsm']} g/m².",
                "intent": "relative", "intern": True}
        props[paper_id] = properties(cfg, pid)
        files[paper_id] = {k: (p.name, p.read_bytes()) for k, p in _missing(cfg, makers.get(pid, {}), paper_id).items()}
        if "icc" in files[paper_id]:
            try:
                colorpipe.check_profile(files[paper_id]["icc"][1], cfg.model.name)
            except colorpipe.ColorError as exc:
                raise ValueError(f"{entry['name']}, {files[paper_id]['icc'][0]}: {exc}") from None
        ids.append(paper_id)
    for paper_id, values in props.items():       # what is entered already stays
        old = cfg.papers[paper_id].media if paper_id in cfg.papers else {}
        media.save(cfg, paper_id, {**values, **old})
        if "media_file" in files[paper_id]:
            media.save_file(cfg, paper_id, *files[paper_id]["media_file"])
        if "icc" in files[paper_id]:
            tmp = cfg.paths.profiles / f"{paper_id}.icc.tmp"
            tmp.write_bytes(files[paper_id]["icc"][1])
            os.replace(tmp, cfg.paths.profiles / f"{paper_id}.icc")
    if new:
        write_online_papers(cfg, {**read_online_papers(cfg.paths.control), **new})
    return ids
