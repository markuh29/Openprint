"""Printer models: everything that depends on the printer lives in printers/<model>/.

    printers/<model>/printer.toml   what the printer can do and needs (roll widths, margins,
                                    colour space of its profiles, ways to send a job)
    printers/<model>/papers.toml    the papers used on this printer (ICC profile, driver queue)
    printers/<model>/profiles/      ICC profiles referenced by papers.toml

The rest of autoprint (shop, planning, nesting, colour conversion, PDF) does not know which
printer it drives. config.toml chooses the model with `printer_model = "<model>"`.
See printers/README.md for adding a printer.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO_PRINTERS = Path(__file__).resolve().parent.parent / "printers"

# send methods the core knows (autoprint/backends.py); a model lists the ones it supports
KNOWN_BACKENDS = ("dryrun", "windows", "direct")
# colour spaces the colour pipeline can produce today (sRGB images -> printer profile)
SUPPORTED_COLOR_SPACES = ("RGB",)
# printer.toml may set defaults for these [layout] values; config.toml [layout] wins
LAYOUT_KEYS = ("side_margin_mm", "lead_margin_mm", "trail_margin_mm", "min_length_mm", "max_length_mm")


class PrinterModelError(ValueError):
    pass


@dataclass
class SheetFormat:
    id: str
    name: str
    width_mm: float      # across the feed direction
    height_mm: float     # along the feed direction


@dataclass
class Sheets:
    """Single sheets (cut sheets) instead of the roll: only for manual prints on the printer PC."""
    formats: list[SheetFormat]
    top_margin_mm: float = 3.0       # what the printer cannot print on a single sheet
    bottom_margin_mm: float = 3.0
    side_margin_mm: float = 3.0
    borderless: bool = False         # can print a single sheet without margins
    width_min_mm: float = 0.0        # custom sizes must stay within these
    width_max_mm: float = 10_000.0
    length_min_mm: float = 0.0
    length_max_mm: float = 10_000.0

    def format(self, format_id: str) -> SheetFormat | None:
        return next((f for f in self.formats if f.id == format_id), None)


@dataclass
class Ink:
    """Guide values for the cost calculation (costs.py) until there are own values and purchases."""
    ml_a4: float | None = None                       # ink per printed A4, cleaning included
    tanks: list = field(default_factory=list)        # [{name, ml, chf}] smallest first, without VAT

    @property
    def cents_ml(self) -> float | None:
        return self.tanks[-1]["chf"] * 100 / self.tanks[-1]["ml"] if self.tanks else None


@dataclass
class Media:
    """What the paper properties (media.py) offer for this printer."""
    file_ext: str = ""                               # media files of the paper makers, e.g. ".am1x"; "" = none
    file_tool: str = ""                              # the program that installs them on the printer
    foreign_file: str = ""                           # regex: the file name says it is for another model
    types: list = field(default_factory=list)        # media types of the driver, as suggestions


@dataclass
class PrinterModel:
    id: str
    name: str
    folder: Path
    vendor: str = ""
    roll_width_min_mm: float = 0.0
    roll_width_max_mm: float = 10_000.0
    color_space: str = "RGB"             # what its ICC profiles must convert into
    backends: list = field(default_factory=lambda: ["dryrun"])
    direct_format: str = ""              # what backend "direct" sends (e.g. "pdf")
    notes: str = ""
    layout: dict = field(default_factory=dict)
    sheets: Sheets | None = None         # [sheets] in printer.toml: the printer takes single sheets
    borderless_roll_widths_mm: list = field(default_factory=list)   # roll widths it prints borderless
    ink: Ink = field(default_factory=Ink)                           # [ink] in printer.toml
    media: Media = field(default_factory=Media)                     # [media] in printer.toml

    @property
    def papers_file(self) -> Path:
        return self.folder / "papers.toml"


def find_folder(model_id: str, search: list[Path]) -> Path:
    if not model_id or any(ch in model_id for ch in "/\\.") or model_id.startswith("-"):
        raise PrinterModelError(f"Ungültiges Druckermodell «{model_id}»")
    for base in search:
        folder = base / model_id
        if (folder / "printer.toml").is_file():
            return folder
    known = sorted({p.parent.name for base in search if base.is_dir() for p in base.glob("*/printer.toml")})
    raise PrinterModelError(f"Druckermodell «{model_id}» nicht gefunden (vorhanden: {', '.join(known) or 'keine'})")


def load_model(model_id: str, search: list[Path]) -> PrinterModel:
    folder = find_folder(model_id, search)
    raw = tomllib.loads((folder / "printer.toml").read_text(encoding="utf-8"))
    p = raw.get("printer", {})
    layout = {k: v for k, v in raw.get("layout", {}).items() if k in LAYOUT_KEYS}
    unknown = set(raw.get("layout", {})) - set(LAYOUT_KEYS)
    if unknown:
        raise PrinterModelError(f"{folder.name}/printer.toml [layout]: unbekannt {', '.join(sorted(unknown))}")
    model = PrinterModel(id=model_id, folder=folder, layout=layout,
                         **{k: v for k, v in p.items() if k in PrinterModel.__dataclass_fields__
                            and k not in ("id", "folder", "layout", "sheets", "ink", "media")})
    if "sheets" in raw:
        model.sheets = _load_sheets(folder.name, raw["sheets"])
    if "ink" in raw:
        model.ink = _load_ink(folder.name, raw["ink"])
    if "media" in raw:
        model.media = _load_media(folder.name, raw["media"])
    if not model.name:
        raise PrinterModelError(f"{folder.name}/printer.toml: name fehlt")
    if model.color_space not in SUPPORTED_COLOR_SPACES:
        raise PrinterModelError(f"{model.name}: Farbraum {model.color_space} wird noch nicht unterstützt "
                                f"(möglich: {', '.join(SUPPORTED_COLOR_SPACES)})")
    bad = [b for b in model.backends if b not in KNOWN_BACKENDS]
    if bad:
        raise PrinterModelError(f"{model.name}: unbekannte Sendeart {', '.join(bad)} (bekannt: {', '.join(KNOWN_BACKENDS)})")
    if "dryrun" not in model.backends:
        model.backends = ["dryrun", *model.backends]     # testing without printing always works
    return model


def _load_ink(folder: str, raw: dict) -> Ink:
    try:
        tanks = [{"name": str(t.get("name", "")), "ml": float(t["ml"]), "chf": float(t["chf"])} for t in raw.get("tanks", [])]
        ink = Ink(ml_a4=float(raw["ml_a4"]) if "ml_a4" in raw else None, tanks=sorted(tanks, key=lambda t: t["ml"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PrinterModelError(f"{folder}/printer.toml [ink]: {exc}") from None
    if (ink.ml_a4 is not None and not 0 <= ink.ml_a4 <= 50) or any(not (t["ml"] > 0 and t["chf"] >= 0) for t in tanks):
        raise PrinterModelError(f"{folder}/printer.toml [ink]: Werte ausserhalb der Grenzen")
    return ink


def _load_media(folder: str, raw: dict) -> Media:
    try:
        media = Media(**raw)
        re.compile(media.foreign_file)
    except (TypeError, re.error) as exc:
        raise PrinterModelError(f"{folder}/printer.toml [media]: {exc}") from None
    if media.file_ext and not re.fullmatch(r"\.[a-z0-9]{2,8}", media.file_ext):
        raise PrinterModelError(f"{folder}/printer.toml [media]: file_ext z. B. \".am1x\"")
    if not isinstance(media.types, list) or not all(isinstance(t, str) for t in media.types):
        raise PrinterModelError(f"{folder}/printer.toml [media]: types muss eine Liste von Namen sein")
    return media


def _load_sheets(folder: str, raw: dict) -> Sheets:
    try:
        formats = [SheetFormat(id=str(f["id"]), name=str(f["name"]), width_mm=float(f["width_mm"]),
                               height_mm=float(f["height_mm"])) for f in raw.get("formats", [])]
        sheets = Sheets(formats=formats, borderless=bool(raw.get("borderless", False)),
                        **{k: float(v) for k, v in raw.items() if k not in ("formats", "borderless")})
    except (KeyError, TypeError, ValueError) as exc:
        raise PrinterModelError(f"{folder}/printer.toml [sheets]: {exc}") from None
    for f in formats:
        if not (sheets.width_min_mm <= f.width_mm <= sheets.width_max_mm
                and sheets.length_min_mm <= f.height_mm <= sheets.length_max_mm):
            raise PrinterModelError(f"{folder}/printer.toml [sheets]: {f.name} liegt ausserhalb der Grenzen")
    return sheets


def available(search: list[Path]) -> list[str]:
    return sorted({p.parent.name for base in search if base.is_dir() for p in base.glob("*/printer.toml")})
