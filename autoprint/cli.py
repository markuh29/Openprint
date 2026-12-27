"""Command line: python -m autoprint <command>"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import cleanup, db, media, planner, printers, render, runner
from .config import load


def _setup_logging(cfg, console: bool = True) -> None:
    cfg.paths.log.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger("autoprint")
    root.setLevel(logging.INFO)
    handlers = [logging.FileHandler(cfg.paths.log, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler(sys.stdout))
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)


def next_run_lines(cfg, conn) -> list[str]:
    """The planned runs. Planning takes a few seconds, so the result is kept until the queue, the
    paper, the settings or the run date change (status.txt is written after every short tick)."""
    queue = conn.execute("SELECT item_id, paper_id, width_mm, height_mm, due FROM items"
                         " WHERE status='queued' ORDER BY item_id").fetchall()
    key = hashlib.sha256(json.dumps([
        [list(r) for r in queue], planner.loaded_paper(cfg, conn), db.get_meta(conn, "last_run_at"),
        sorted(vars(cfg.triggers).items()), cfg.layout.gutter_mm, datetime.now().strftime("%Y-%m-%d"),
    ], default=str).encode()).hexdigest()
    cached = db.get_meta(conn, "status_plan")
    if cached:
        data = json.loads(cached)
        if data.get("key") == key:
            return data["lines"]

    plan, run_at = planner.preview_plan(cfg, conn)
    lines = [f"\nNächster Drucklauf: {run_at.astimezone().strftime('%Y-%m-%d %H:%M')}"]
    if plan:
        lines.append(f"  {len(plan.item_ids)} Drucke, {plan.length_mm:.0f} mm, Ausnutzung {plan.efficiency:.0%}")
        lines.append(f"  {plan.reason}")
        for f in (plan.forecast or [])[1:]:
            when = datetime.fromisoformat(f["at"]).astimezone().strftime("%Y-%m-%d")
            lines.append(f"  danach {when}: {len(f['items'])} Drucke"
                         + (f", Ausnutzung {f['efficiency']:.0%}" if f["items"] else " (Farbstreifen)"))
    else:
        lines.append("  nichts für das eingelegte Papier"
                     + (" (Düsenpflege-Streifen)" if cfg.triggers.maintenance else ""))
    db.set_meta(conn, "status_plan", json.dumps({"key": key, "lines": lines}))
    return lines


def status_text(cfg, conn) -> str:
    out = []
    paper = planner.loaded_paper(cfg, conn)
    out.append(f"Stand:              {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    if cfg.model:
        out.append(f"Drucker:            {cfg.model.name} ({cfg.model.id}, Senden: {cfg.printer.backend})")
    out.append(f"Eingelegtes Papier: {paper or '-'}" + (f" ({cfg.papers[paper].name})" if paper in cfg.papers else ""))
    out.append(f"Letzter Druck:      {db.get_meta(conn, 'last_print_at') or 'noch nie'}")
    out.append(f"Backend:            {cfg.printer.backend}")
    out.append("\nDrucke nach Status:")
    for r in conn.execute("SELECT status, paper_id, COUNT(*) n FROM items GROUP BY status, paper_id ORDER BY status"):
        out.append(f"  {r['status']:<8} {r['paper_id']:<24} {r['n']}")
    held = conn.execute("SELECT item_id, note FROM items WHERE status='held'").fetchall()
    if held:
        out.append("\nZurückgestellt (braucht dich):")
        out.extend(f"  {r['item_id']}: {r['note']}" for r in held)
    request = runner.pending_request(cfg)
    if request:
        out.append(f"\nDruckanforderung offen seit {request.get('requested_at') or '?'}: nächster Lauf druckt.")
    orders = runner.pending_order_requests(cfg)
    if orders:
        out.append(f"\nSofort drucken angefordert: {', '.join(orders)}")
        out.extend(f"  PAPIER WECHSELN: {w['order_id']} braucht {w['paper_id']}"
                   for w in planner.forced_on_other_paper(cfg, conn, orders))
    dates = runner.pending_date_requests(cfg)
    if dates:
        out.append(f"\nDruckfile für Abholtermin angefordert: {', '.join(dates)} (nächster Lauf druckt)")
    planned = db.get_meta(conn, "print_planned_at")
    if planned:
        out.append(f"\nDruck geplant um {planned}")
    t = cfg.triggers
    out.append(f"\nDrucklauf alle {t.print_interval_days:g} Tage · Prüfzeit {', '.join(t.check_times) or 'jeder Lauf'}"
               f" · Nachfrist {t.final_check_minutes:g} Min. · Puffer {t.due_margin_days:g} Tage"
               f" · Düsenpflege {'an' if t.maintenance else 'aus'}"
               + (" (im Admin geändert)" if cfg.trigger_overrides else ""))
    from . import stock
    waiting = stock.blocked(conn)
    if waiting:
        out.append(f"\nWARTET AUF PAPIER: {waiting['message']}")
    out.append("\nLager:")
    for p in stock.overview(cfg, conn)["papers"]:
        roll = f"{p['roll']['remaining_mm'] / 1000:.2f} m" if p["roll"] else "nicht eingetragen"
        sheets = ", ".join(f"{s['name']} {s['count']:g}" for s in p["sheets"])
        out.append(f"  {p['name']:<24} Rolle {roll} ({p['state']})" + (f" · Blätter: {sheets}" if sheets else ""))
    change = planner.paper_change_needed(cfg, conn)
    if change:
        out.append("\nPAPIER WECHSELN (Abholtermin naht):")
        out.extend(f"  {c['paper_id']} für Abholung am {c['due']}" for c in change)
    out.extend(next_run_lines(cfg, conn))
    out.append("\nLetzte Batches:")
    for b in conn.execute("SELECT * FROM batches ORDER BY created_at DESC LIMIT 5"):
        out.append(f"  {b['batch_id']:<40} {b['status']:<10} {b['efficiency'] or 0:.0%}  {b['error'] or ''}")
    return "\n".join(out)


def publish_status(cfg, conn, last_message: str) -> None:
    """Write status.txt + latest preview into the shared folder and back up the database."""
    status_dir = cfg.paths.status
    status_dir.mkdir(parents=True, exist_ok=True)
    text = status_text(cfg, conn) + f"\n\nLetzter Lauf: {last_message}\n"
    tmp = cfg.paths.tmp / "status.txt"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text, encoding="utf-8")
    shutil.move(str(tmp), status_dir / "status.txt")
    from . import stock
    stock.publish(cfg, conn)                         # status/lager.json for the online admin
    last = conn.execute("SELECT preview_path FROM batches WHERE preview_path IS NOT NULL"
                        " ORDER BY created_at DESC LIMIT 1").fetchone()
    if last and Path(last[0]).is_file():
        shutil.copy2(last[0], status_dir / "letzter_batch.png")

    cfg.paths.backup.mkdir(parents=True, exist_ok=True)
    backup_tmp = cfg.paths.tmp / "autoprint-backup.sqlite"
    backup_tmp.unlink(missing_ok=True)
    with sqlite3.connect(backup_tmp) as dest:
        conn.backup(dest)
    dest.close()
    shutil.move(str(backup_tmp), cfg.paths.backup / "autoprint-backup.sqlite")


def cmd_run(cfg, conn, args) -> int:
    try:
        with runner.lock(cfg):
            message = runner.run_once(cfg, conn, force=args.force)
            print(message)
            db.set_meta(conn, "last_tick_at", db.now_iso())     # the interface warns when runs stop
            db.set_meta(conn, "last_run_message", message)
            try:
                cleanup.run(cfg, conn)
            except OSError as exc:  # a locked file on Drive must not stop printing
                logging.getLogger("autoprint").warning("Aufräumen unvollständig: %s", exc)
            publish_status(cfg, conn, message)
    except runner.Locked as exc:
        print(exc)
    return 0


def cmd_cleanup(cfg, conn, args) -> int:
    removed = cleanup.run(cfg, conn, dry=args.dry_run)
    print(f"{len(removed)} {'würden gelöscht' if args.dry_run else 'gelöscht'}.")
    return 0


def cmd_status(cfg, conn, args) -> int:
    print(status_text(cfg, conn))
    return 0


def cmd_preview(cfg, conn, args) -> int:
    """Lay out the current queue without changing anything, to look at the result."""
    from . import intake
    intake.run(cfg, conn)
    plan, run_at = planner.preview_plan(cfg, conn)
    if not plan:
        print("Nichts in der Warteschlange für das eingelegte Papier.")
        return 0
    print(f"Nächster Drucklauf: {run_at.astimezone().strftime('%Y-%m-%d %H:%M')}")
    files = render.build(cfg, conn, plan, "vorschau_" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    print(f"{len(plan.item_ids)} Drucke, {plan.length_mm:.0f} mm, Ausnutzung {plan.efficiency:.0%},"
          f" Anordnung {plan.packing.strategy}")
    print(plan.reason)
    print(f"PDF:      {files.pdf}\nVorschau: {files.preview}")
    return 0


def cmd_set_paper(cfg, conn, args) -> int:
    if not cfg.paper(args.paper).roll:
        print(f"{args.paper} gibt es nur als Einzelblatt, nicht als Rolle.")
        return 1
    db.set_meta(conn, "loaded_paper", args.paper)
    print(f"Eingelegtes Papier: {args.paper} ({cfg.papers[args.paper].name})")
    return 0


def cmd_papers(cfg, conn, args) -> int:
    print(f"Druckermodell {cfg.model.name}: {cfg.model.folder}")
    for p in cfg.papers.values():
        icc = p.icc if p.icc else "(kein Profil: sRGB)"
        ok = "" if not p.icc or Path(p.icc).is_file() else "  FEHLT!"
        size = f"{p.roll_width_mm:g} mm" if p.roll else "nur Blatt"
        print(f"{p.id:<24} {p.name:<34} {size}  {icc}{ok}" + ("  (online angelegt)" if p.source == "online" else ""))
        about = media.info(cfg, p.id)
        if about["summary"]:
            print(f"{'':<24} {about['summary']}")
        if about["file"]:
            print(f"{'':<24} Mediendatei: {media.file_path(cfg, p.id)}")
    return 0


def cmd_printers(args) -> int:
    """List the printer models (printers/<model>/printer.toml) next to the config and in the repo."""
    base = Path(args.config).resolve().parent
    search = [base / "printers", printers.REPO_PRINTERS]
    for model_id in printers.available(search):
        try:
            m = printers.load_model(model_id, search)
            print(f"{model_id:<20} {m.name:<34} Rolle {m.roll_width_min_mm:g}–{m.roll_width_max_mm:g} mm"
                  f"  Senden: {', '.join(m.backends)}")
        except printers.PrinterModelError as exc:
            print(f"{model_id:<20} FEHLER: {exc}")
    return 0


def release_held(conn, ident: str) -> int:
    """Put held items (one item or a whole batch) back into the queue. Returns how many."""
    conn.execute("BEGIN")
    n = conn.execute("UPDATE items SET status='queued', batch_id=NULL, note=NULL"
                     " WHERE status='held' AND (item_id=? OR batch_id=?)", (ident, ident)).rowcount
    conn.execute("UPDATE batches SET status='failed' WHERE batch_id=? AND status='unknown'", (ident,))
    conn.execute("COMMIT")
    return n


def cmd_release(cfg, conn, args) -> int:
    print(f"{release_held(conn, args.id)} Druck(e) wieder in der Warteschlange.")
    return 0


def cmd_mark_printed(cfg, conn, args) -> int:
    """Confirm that an 'unknown' batch did come out of the printer."""
    row = conn.execute("SELECT status FROM batches WHERE batch_id=?", (args.batch_id,)).fetchone()
    if not row:
        print("Batch nicht gefunden.")
        return 1
    runner.mark_printed(conn, args.batch_id)
    print(f"Batch {args.batch_id} als gedruckt markiert.")
    return 0


def cmd_print_station(cfg, conn, args) -> int:
    """Print a release of the «Druckstation» confirmed at the printer (the interface starts this)."""
    from . import manual
    try:
        print(manual.print_entry(cfg, conn, args.entry))
    except manual.ManualError as exc:
        print(exc)
        return 1
    return 0


def cmd_import(cfg, conn, args) -> int:
    """Hand photos (files or whole folders) over to the inbox; the originals stay where they are."""
    import dataclasses

    from . import colorpipe, ingest
    try:
        a, b = (float(v) * 10 for v in args.size.lower().replace("×", "x").split("x"))
    except ValueError:
        print("Grösse in cm angeben, z. B. --size 20x30")
        return 1
    folders: dict[Path, list[str]] = {}
    for p in args.files:
        path = Path(p).expanduser().resolve()
        found = sorted(f for f in path.iterdir() if colorpipe.accepts(f.name)) if path.is_dir() else [path]
        for f in found:
            folders.setdefault(f.parent, []).append(f.name)
    if not folders:
        print("Keine Fotos gefunden.")
        return 1
    choice = {"paper": args.paper, "width_mm": a, "height_mm": b, "border_mm": args.border * 10,
              "fit": "fit" if args.whole else "fill", "copies": args.copies, "due": args.due, "label": args.label}
    failed = 0
    for folder, names in folders.items():
        there = dataclasses.replace(cfg, paths=dataclasses.replace(cfg.paths, ingest=folder))
        r = ingest.enqueue(there, conn, names, choice, keep=True)
        print(f"{folder}: {len(r['items'])} Foto(s) im Eingang" + (f" als {r['order_id']}" if r["order_id"] else ""))
        for x in r["problems"]:
            print(f"  nicht übernommen: {x['name']}: {x['error']}")
        failed += len(r["problems"])
    return 1 if failed else 0


def cmd_stock(cfg, conn, args) -> int:
    """Show the paper stock, or change it."""
    from . import stock
    try:
        if args.roll:
            if args.new and args.price is None:
                raise stock.StockError("Neue Rolle: bitte mit --price den Einkaufspreis angeben (CHF ohne MWST)")
            print(stock.set_roll(cfg, conn, args.roll[0], float(args.roll[1]) * 1000, "Kommandozeile",
                                 checked=args.checked, new_roll=args.new, chf=args.price))
        elif args.sheets:
            print(stock.set_sheets(cfg, conn, args.sheets[0], args.sheets[1], args.sheets[2], "Kommandozeile",
                                   add=args.add))
    except (stock.StockError, KeyError, ValueError) as exc:
        print(exc)
        return 1
    stock.publish(cfg, conn)
    o = stock.overview(cfg, conn)
    for p in o["papers"]:
        roll = f"{p['roll']['remaining_mm'] / 1000:.2f} m" if p["roll"] else "nicht eingetragen"
        print(f"{p['paper']:<24} Rolle {roll} ({p['state']})")
        for s_ in p["sheets"]:
            print(f"{'':<24} {s_['name']}: {s_['count']:g} Blätter")
    if o["blocked"]:
        print(f"\nWartet auf Papier: {o['blocked']['message']}")
    return 0


def cmd_ui_password(cfg, conn, args) -> int:
    from . import ui
    if args.remove:
        cfg.paths.ui_password.unlink(missing_ok=True)
        print("Passwort entfernt: die Oberfläche geht nur noch auf diesem Computer.")
        return 0
    import getpass
    first = getpass.getpass("Neues Passwort für die Oberfläche (mind. 8 Zeichen): ")
    if len(first) < 8:
        print("Zu kurz.")
        return 1
    if getpass.getpass("Nochmals: ") != first:
        print("Die beiden Eingaben sind verschieden.")
        return 1
    ui.set_password(cfg, first)
    print(f"Passwort gesetzt ({cfg.paths.ui_password}). Wer die Oberfläche öffnet, muss sich anmelden.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="autoprint", description="Automatischer Rollendruck (Druckermodell: siehe config.toml printer_model)")
    ap.add_argument("--config", default="config.toml", help="Pfad zu config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="ein Durchlauf: Eingang, Entscheid, Druck (für den Zeitplaner)")
    p.add_argument("--force", action="store_true", help="jetzt drucken, auch ohne Auslöser")
    sub.add_parser("status", help="Warteschlange, nächster Batch, letzte Batches")
    sub.add_parser("preview", help="Layout als PDF/PNG erzeugen, ohne etwas zu ändern")
    sub.add_parser("papers", help="Papiere des Druckermodells anzeigen")
    sub.add_parser("printers", help="vorhandene Druckermodelle anzeigen")
    p = sub.add_parser("set-paper", help="eingelegtes Papier setzen")
    p.add_argument("paper")
    p = sub.add_parser("release", help="zurückgestellte Drucke wieder freigeben (item_id oder batch_id)")
    p.add_argument("id")
    p = sub.add_parser("cleanup", help="alte Dateien im geteilten Ordner löschen (läuft auch bei jedem run)")
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts löschen")
    p = sub.add_parser("mark-printed", help="Batch mit unklarem Status als gedruckt bestätigen")
    p.add_argument("batch_id")
    p = sub.add_parser("print-station", help="bestätigte Freigabe der Druckstation drucken (startet die Oberfläche)")
    p.add_argument("entry")
    p = sub.add_parser("import", help="Fotos (Dateien oder Ordner) in die Warteschlange einlesen")
    p.add_argument("files", nargs="+", metavar="DATEI")
    p.add_argument("--paper", required=True, help="Papier-Kennung, siehe papers")
    p.add_argument("--size", required=True, help="Grösse in cm, z. B. 20x30")
    p.add_argument("--border", type=float, default=0, help="weisser Rand in cm")
    p.add_argument("--whole", action="store_true", help="ganzes Bild statt zuschneiden")
    p.add_argument("--copies", type=int, default=1)
    p.add_argument("--due", help="Abholdatum YYYY-MM-DD")
    p.add_argument("--label", help="Beschriftung neben den Schnittmarken, z. B. ein Name")
    p = sub.add_parser("stock", help="Lager: Restlänge der Rollen und Blätter anzeigen oder eintragen")
    p.add_argument("--roll", nargs=2, metavar=("PAPIER", "METER"), help="Restlänge einer Rolle in Metern")
    p.add_argument("--checked", action="store_true", help="mit --roll: Rest gemessen, darf in die Reserve")
    p.add_argument("--new", action="store_true", help="mit --roll: neue Rolle eingelegt")
    p.add_argument("--price", type=float, metavar="CHF", help="mit --new: Einkaufspreis der Rolle ohne MWST")
    p.add_argument("--sheets", nargs=3, metavar=("PAPIER", "FORMAT", "ANZAHL"), help="Anzahl Einzelblätter")
    p.add_argument("--add", action="store_true", help="mit --sheets: dazuzählen statt setzen")
    p = sub.add_parser("ui-password", help="Passwort für die Oberfläche setzen (nötig für Zugriff von anderen Geräten)")
    p.add_argument("--remove", action="store_true", help="Passwort entfernen")
    p = sub.add_parser("ui", help="Oberfläche für den Druck-PC im Browser öffnen")
    p.add_argument("--port", type=int, default=8700)
    p.add_argument("--host", default="127.0.0.1",
                   help="0.0.0.0 = auch von anderen Geräten im Netz erreichbar (ohne Login!)")
    p.add_argument("--no-browser", action="store_true", help="Browser nicht selbst öffnen")
    args = ap.parse_args(argv)

    if args.cmd == "printers":
        return cmd_printers(args)
    if args.cmd == "ui":
        from . import ui
        cfg = load(args.config)          # fails early on a broken config
        _setup_logging(cfg, console=False)
        db.connect(cfg.paths.db).close()
        return ui.serve(Path(args.config), args.host, args.port, not args.no_browser)
    cfg = load(args.config)
    _setup_logging(cfg)
    conn = db.connect(cfg.paths.db)
    handler = {"run": cmd_run, "status": cmd_status, "preview": cmd_preview, "papers": cmd_papers,
               "set-paper": cmd_set_paper, "cleanup": cmd_cleanup, "release": cmd_release, "mark-printed": cmd_mark_printed,
               "print-station": cmd_print_station, "stock": cmd_stock, "import": cmd_import,
               "ui-password": cmd_ui_password}[args.cmd]
    return handler(cfg, conn, args)
