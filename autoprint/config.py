"""Load config.toml, the printer model (printers/<model>/) and its papers.toml into dataclasses."""
from __future__ import annotations

import json
import logging
import os
import re
import tomllib
from dataclasses import dataclass, field, fields

from .printers import REPO_PRINTERS, PrinterModel, PrinterModelError, load_model
from pathlib import Path


@dataclass
class Paper:
    id: str
    name: str
    roll_width_mm: float
    icc: str = ""              # path to the printer/paper output profile; "" = no conversion
    intent: str = "relative"   # "relative" or "perceptual"
    bpc: bool = True           # black point compensation
    windows_queue: str = ""    # Windows printer queue preset for this paper (backend "windows")
    windows_queue_sheet: str = ""  # the same for single sheets (manual prints)
    windows_queue_borderless: str = ""        # roll, borderless (driver set to borderless)
    windows_queue_sheet_borderless: str = ""  # single sheet, borderless
    description: str = ""      # shown in the shop
    intern: bool = False       # not sold in the shop, only for events («Anlässe»); the admin can change it
    source: str = "papers.toml"  # or "online": added in the admin (steuerung/papiere.json)

    @property
    def roll(self) -> bool:
        """False: only single sheets of this paper (no roll), roll_width_mm = 0."""
        return self.roll_width_mm > 0


@dataclass
class Layout:
    side_margin_mm: float = 5.0     # paper edge -> trim edge of the outermost prints
    lead_margin_mm: float = 15.0    # start of the sheet -> first trim edge
    trail_margin_mm: float = 15.0   # last trim edge -> cut
    gutter_mm: float = 8.0          # gap between the trim edges of neighbouring prints
    bleed_mm: float = 1.0           # image runs this far past the trim line
    min_length_mm: float = 200.0
    max_length_mm: float = 3000.0
    allow_rotation: bool = True
    render_dpi: int = 300           # images are downsampled to at most this resolution
    jpeg_quality: int = 95          # 0 = embed lossless (much larger PDFs)
    min_effective_dpi: int = 150    # below this an item is rejected at intake
    preview_dpi: int = 20
    label_pt: float = 6.0


@dataclass
class Triggers:
    print_interval_days: float = 7.0   # automatic print runs: every this many days, at the check time
    due_margin_days: float = 2.0       # print at the latest this many days before an item's "due" date
    maintenance: bool = True           # a print run with nothing to print: print a colour strip (nozzles)
    # The scheduler may call `run` every 15 minutes (cheap: it only looks into a local folder), but
    # whether to print is decided only at these local times. [] = at every run.
    check_times: list = field(default_factory=lambda: ["09:00"])
    final_check_minutes: float = 30.0  # after deciding to print: wait, take in late orders, then print


@dataclass
class Cleanup:
    """Days after which files are deleted from the shared folder. 0 = keep forever."""
    batches_days: int = 30      # batch PDFs/previews of printed batches
    previews_days: int = 2      # "vorschau_*" layouts from `preview` and the shop
    originals_days: int = 60    # originals of printed items (no reprint possible afterwards)
    rejected_days: int = 30
    uploads_days: int = 7       # shop uploads that never became an order
    manual_days: int = 60       # events (manual jobs), counted from their last change


@dataclass
class Stock:
    """Paper stock (stock.py): what is left on the rolls and how many single sheets there are."""
    reserve_mm: float = 1000.0  # last part of a roll: printed only after someone measured the rest
    end_mm: float = 100.0       # roll end that is never printed (glued to the core)
    warn_mm: float = 3000.0     # «knapp» on the pages this much before the reserve
    required: bool = True       # unknown stock (never entered) blocks printing on that paper


@dataclass
class Printer:
    backend: str = "dryrun"           # dryrun | windows | direct
    default_paper: str = ""
    host: str = ""                    # for backend "direct"
    port: int = 9100
    sumatra_path: str = r"C:\Program Files\SumatraPDF\SumatraPDF.exe"


@dataclass
class Paths:
    # shared: may live in Google Drive (mirrored folder or rclone-synced folder)
    inbox: Path
    store: Path        # originals of accepted orders until they are printed
    batches: Path      # batch PDFs and previews
    rejected: Path
    status: Path       # status.txt, status.json, latest preview: readable from the phone
    control: Path      # requests to the printer PC from the admin (e.g. "print now", settings)
    profiles: Path     # ICC profiles uploaded in the admin: <paper id>.icc
    backup: Path       # copy of the database after every run
    uploads: Path      # shop prototype: uploaded images before ordering
    # local: never in a synced folder
    db: Path
    lockfile: Path
    log: Path
    tmp: Path
    manual: Path       # manual jobs / events: photos and layouts from the online admin (shared)
    manual_queue: Path # print queue at the printer («Druckstation», local)
    ui_password: Path  # password hash of the printer PC interface


def default_local_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "autoprint"
    return Path.home() / ".local" / "share" / "autoprint"


@dataclass
class Config:
    paths: Paths
    printer: Printer
    layout: Layout
    triggers: Triggers
    cleanup: Cleanup = field(default_factory=Cleanup)
    stock: Stock = field(default_factory=Stock)
    papers: dict[str, Paper] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)   # the whole config.toml, e.g. for [shop]
    trigger_overrides: dict = field(default_factory=dict)  # values set in the admin (steuerung/)
    model: PrinterModel | None = None         # printers/<model>/printer.toml

    def paper(self, paper_id: str) -> Paper:
        try:
            return self.papers[paper_id]
        except KeyError:
            raise KeyError(f"Unbekanntes Papier '{paper_id}' (nicht in papers.toml)") from None


def load(config_path: str | Path = "config.toml", papers_path: str | Path | None = None) -> Config:
    config_path = Path(config_path).resolve()
    base = config_path.parent
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))

    p = raw.get("paths", {})
    shared = base / Path(p.get("shared_dir") or "data")
    local = base / Path(p["local_dir"]) if p.get("local_dir") else default_local_dir()

    def under(root: Path, key: str, default: str) -> Path:
        return root / Path(p.get(key, default))  # an absolute value replaces root

    paths = Paths(
        inbox=under(shared, "inbox", "inbox"),
        store=under(shared, "store", "store"),
        batches=under(shared, "batches", "batches"),
        rejected=under(shared, "rejected", "rejected"),
        status=under(shared, "status", "status"),
        control=under(shared, "control", "steuerung"),
        profiles=under(shared, "profiles", "profile"),
        backup=under(shared, "backup", "backup"),
        uploads=under(shared, "uploads", "shop_uploads"),
        db=under(local, "db", "autoprint.sqlite"),
        lockfile=under(local, "lockfile", "autoprint.lock"),
        log=under(local, "log", "autoprint.log"),
        tmp=under(local, "tmp", "tmp"),
        manual=under(shared, "manual", "manuell"),
        manual_queue=under(local, "manual_queue", "druckstation.json"),
        ui_password=under(local, "ui_password", "ui_passwort.txt"),
    )

    model_id = raw.get("printer_model")
    if not model_id:
        raise PrinterModelError("config.toml: printer_model fehlt, z. B. printer_model = \"canon-pro-2600\"")
    model = load_model(model_id, [base / raw.get("printers_dir", "printers"), REPO_PRINTERS])
    printer = Printer(**raw.get("printer", {}))
    if printer.backend not in model.backends:
        raise PrinterModelError(f"{model.name} kann nicht per «{printer.backend}» drucken "
                                f"(möglich: {', '.join(model.backends)})")

    if papers_path:
        papers_path = Path(papers_path)
    elif raw.get("papers_file"):                       # own papers file instead of the model's
        papers_path = base / raw["papers_file"]
    else:
        papers_path = model.papers_file
    papers_raw = tomllib.loads(papers_path.read_text(encoding="utf-8")).get("papers", {})
    papers = {}
    for pid, pr in papers_raw.items():
        paper = Paper(id=pid, **pr)
        if not model.roll_width_min_mm <= paper.roll_width_mm <= model.roll_width_max_mm:
            raise PrinterModelError(f"Papier {pid}: Rollenbreite {paper.roll_width_mm:g} mm passt nicht in den "
                                    f"{model.name} ({model.roll_width_min_mm:g}–{model.roll_width_max_mm:g} mm)")
        if paper.icc and not Path(paper.icc).is_absolute():
            paper.icc = str(papers_path.parent / paper.icc)
        uploaded = paths.profiles / f"{pid}.icc"
        if uploaded.is_file():
            paper.icc = str(uploaded)          # uploaded in the admin: wins over papers.toml
        papers[pid] = paper
    for pid, pr in read_online_papers(paths.control).items():
        if pid in papers:
            continue                                   # papers.toml wins
        try:
            paper = Paper(id=pid, source="online", **pr)
        except TypeError as exc:
            logging.getLogger("autoprint").warning("Papier %s aus %s ignoriert: %s", pid, ONLINE_PAPERS_FILE, exc)
            continue
        if paper.roll and not model.roll_width_min_mm <= paper.roll_width_mm <= model.roll_width_max_mm:
            logging.getLogger("autoprint").warning("Papier %s: Rollenbreite %g mm passt nicht in den %s", pid,
                                                   paper.roll_width_mm, model.name)
            continue
        uploaded = paths.profiles / f"{pid}.icc"
        if uploaded.is_file():
            paper.icc = str(uploaded)
        papers[pid] = paper

    known = {f.name for f in fields(Triggers)}
    raw_triggers = raw.get("triggers", {})
    for key in sorted(set(raw_triggers) - known):
        logging.getLogger("autoprint").warning("[triggers] %s gibt es nicht mehr und wird ignoriert", key)
    triggers = Triggers(**{k: v for k, v in raw_triggers.items() if k in known})
    layout = Layout(**{**model.layout, **raw.get("layout", {})})   # the model's defaults, config.toml wins
    overrides = read_trigger_overrides(paths.control)
    for key, value in overrides.items():
        setattr(layout if key in LAYOUT_LIMITS else triggers, key, value)

    return Config(
        paths=paths,
        printer=printer,
        layout=layout,
        triggers=triggers,
        cleanup=Cleanup(**raw.get("cleanup", {})),
        stock=Stock(**raw.get("stock", {})),
        papers=papers,
        raw=raw,
        trigger_overrides=overrides,
        model=model,
    )


# ---------------------------------------------------------------- print planning set in the admin
# The admin writes steuerung/einstellungen.json into the shared folder; every run reads it, so the
# print interval can be changed from anywhere. Values outside these limits are ignored.

SETTINGS_FILE = "einstellungen.json"
TRIGGER_LIMITS = {
    "print_interval_days": (1, 30, "Druckintervall", "1 bis 30 Tage"),
    "due_margin_days": (0, 7, "Puffer vor dem Abholtermin", "0 bis 7 Tage"),
    "final_check_minutes": (0, 240, "Nachfrist vor dem Druck", "0 bis 240 Minuten"),
}
# sheet layout, also set in the admin. 4 mm is the least that leaves room for the bleed of both
# neighbours and a readable label (render.py shrinks crop marks and label to fit the gap).
LAYOUT_LIMITS = {
    "gutter_mm": (4, 20, "Zwischenraum zwischen den Drucken", "4 bis 20 mm"),
}
TIME = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def check_times_value(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        raise ValueError("Prüfzeiten: z. B. 09:00 oder 09:00, 17:00")
    out = []
    for t in value:
        t = str(t).strip().replace(".", ":")
        if not t:
            continue
        if not TIME.match(t):
            raise ValueError(f"Prüfzeiten: «{t}» ist keine Uhrzeit wie 09:00")
        h, m = t.split(":")
        out.append(f"{int(h):02d}:{m}")
    if not out:
        raise ValueError("Prüfzeiten: mindestens eine Uhrzeit angeben")
    return sorted(set(out))


def check_trigger_settings(data: dict) -> dict:
    """Validate admin input; raises ValueError with a message for the admin."""
    if not isinstance(data, dict):
        raise ValueError("Ungültige Einstellungen")
    clean = {}
    for key, (low, high, label, text) in {**TRIGGER_LIMITS, **LAYOUT_LIMITS}.items():
        if key not in data:
            continue
        try:
            value = float(data[key])
        except (TypeError, ValueError):
            raise ValueError(f"{label}: bitte eine Zahl angeben") from None
        if not low <= value <= high:
            raise ValueError(f"{label}: {text}")
        clean[key] = value
    if "maintenance" in data:
        clean["maintenance"] = bool(data["maintenance"])
    if "check_times" in data:
        clean["check_times"] = check_times_value(data["check_times"])
    return clean


def read_trigger_overrides(control: Path) -> dict:
    path = control / SETTINGS_FILE
    if not path.is_file():
        return {}
    try:
        return check_trigger_settings(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, OSError) as exc:
        logging.getLogger("autoprint").warning("%s ignoriert: %s", path, exc)
        return {}


def write_trigger_overrides(cfg: Config, data: dict) -> dict:
    clean = check_trigger_settings(data)
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    tmp = cfg.paths.control / (SETTINGS_FILE + ".tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    os.replace(tmp, cfg.paths.control / SETTINGS_FILE)
    return clean


# ---------------------------------------------------------------- papers added in the admin
# Written only by the online admin into the shared control folder, read by every load: the
# printer PC knows a new paper from its next run on. ICC profiles come from the admin's upload.

ONLINE_PAPERS_FILE = "papiere.json"
ONLINE_PAPER_FIELDS = ("name", "roll_width_mm", "description", "intern", "intent", "windows_queue",
                       "windows_queue_sheet", "windows_queue_borderless", "windows_queue_sheet_borderless")
PAPER_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")


def read_online_papers(control: Path) -> dict:
    path = control / ONLINE_PAPERS_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        logging.getLogger("autoprint").warning("%s ignoriert: %s", path, exc)
        return {}
    return {pid: {k: v for k, v in p.items() if k in ONLINE_PAPER_FIELDS}
            for pid, p in data.items() if PAPER_ID.match(pid) and isinstance(p, dict)}


def write_online_papers(cfg: Config, papers: dict) -> None:
    cfg.paths.control.mkdir(parents=True, exist_ok=True)
    tmp = cfg.paths.control / (ONLINE_PAPERS_FILE + ".tmp")
    tmp.write_text(json.dumps(papers, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cfg.paths.control / ONLINE_PAPERS_FILE)
