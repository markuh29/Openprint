"""Ways to hand a finished batch PDF to the printer (generic; each printer model lists in
printers/<model>/printer.toml which of them it supports).

dryrun   prints nothing; the PDF and preview stay in batches/ for checking.
windows  The printer's driver on Windows (tested target: Canon PRO-2600). One printer queue per paper (same printer added several
         times, each with its own defaults: media type, colour correction OFF, quality,
         auto-cut). SumatraPDF sends the PDF to that queue.            -> NOT YET TESTED
direct   Sends the PDF straight to the printer on port 9100, for printers that understand PDF
         themselves (direct_format = "pdf"; no driver, works from a Raspberry Pi). Media and quality come from the
         printer's own settings.                                          -> NOT YET TESTED
"""
from __future__ import annotations

import socket
import subprocess
from pathlib import Path

from .config import Config, Paper


class SendFailed(RuntimeError):
    def __init__(self, message: str, safe_to_retry: bool):
        super().__init__(message)
        self.safe_to_retry = safe_to_retry  # True only if certainly nothing reached the printer


def send(cfg: Config, paper: Paper, pdf: Path, sheet: bool = False, borderless: bool = False) -> str:
    """sheet: a single sheet instead of the roll; borderless: printed without margins (manual
    prints). Each needs its own driver queue on Windows."""
    backend = cfg.printer.backend
    if cfg.model and backend not in cfg.model.backends:
        raise SendFailed(f"{cfg.model.name} kann nicht per «{backend}» drucken", safe_to_retry=True)
    if backend == "dryrun":
        return f"Testlauf: nicht gedruckt, PDF liegt in {pdf.parent}"
    if backend == "windows":
        return _send_windows(cfg, paper, pdf, sheet, borderless)
    if backend == "direct":
        return _send_direct(cfg, pdf)
    raise SendFailed(f"Unbekanntes Backend '{backend}'", safe_to_retry=True)


def _send_windows(cfg: Config, paper: Paper, pdf: Path, sheet: bool = False, borderless: bool = False) -> str:
    key = "windows_queue" + ("_sheet" if sheet else "") + ("_borderless" if borderless else "")
    queue = getattr(paper, key)
    if not queue:
        raise SendFailed(f"Papier '{paper.id}' hat keine {key} in papers.toml", safe_to_retry=True)
    exe = Path(cfg.printer.sumatra_path)
    if not exe.is_file():
        raise SendFailed(f"SumatraPDF nicht gefunden: {exe}", safe_to_retry=True)
    cmd = [str(exe), "-print-to", queue, "-print-settings", "noscale",
           "-silent", "-exit-when-done", str(pdf)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise SendFailed("SumatraPDF hat nach 30 Minuten nicht geantwortet", safe_to_retry=False) from None
    if proc.returncode != 0:
        raise SendFailed(f"SumatraPDF Fehler {proc.returncode}: {proc.stderr.strip()}", safe_to_retry=False)
    return f"An Windows-Warteschlange '{queue}' übergeben"


def _send_direct(cfg: Config, pdf: Path) -> str:
    if not cfg.printer.host:
        raise SendFailed("printer.host ist nicht gesetzt", safe_to_retry=True)
    try:
        sock = socket.create_connection((cfg.printer.host, cfg.printer.port), timeout=30)
    except OSError as exc:
        raise SendFailed(f"Drucker nicht erreichbar: {exc}", safe_to_retry=True) from None
    try:
        with sock, pdf.open("rb") as fh:
            sock.settimeout(300)
            while chunk := fh.read(1 << 20):
                sock.sendall(chunk)
            sock.shutdown(socket.SHUT_WR)
    except OSError as exc:
        raise SendFailed(f"Übertragung abgebrochen: {exc}", safe_to_retry=False) from None
    return f"Direkt an {cfg.printer.host}:{cfg.printer.port} gesendet"
