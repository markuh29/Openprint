"""Events («Anlässe») and paper stock in the online admin, plus the guest page for handing in photos.

The admin page /admin/anlaesse lays out the prints of an event: roll prints go into the roll pool
(printed together when the print master starts a roll print), single sheets are laid out on a grid
and released one by one. Released work goes to the printer PC as a file in steuerung/manuell/;
the «Druckstation» there shows it and prints after someone confirms it. See autoprint/manual.py.

Guests hand in photos with the event's code at /e/<code>.
"""
from __future__ import annotations

import json

from flask import Blueprint, current_app, jsonify, request, send_file, send_from_directory

from autoprint import db, manual, stock
from autoprint.config import load

from . import store

bp = Blueprint("events", __name__)


def cfg():
    return load(current_app.config["AUTOPRINT_CONFIG"])


def error(message: str, status: int = 400):
    return jsonify({"error": message}), status


@bp.errorhandler(manual.Conflict)
def conflict(exc):
    return error(str(exc), 409)


@bp.errorhandler(manual.ManualError)
def manual_error(exc):
    return error(str(exc))


@bp.errorhandler(stock.StockError)
def stock_error(exc):
    return error(str(exc))


def _inline(c) -> bool:
    """Test mode: shop and printer PC are the same computer and share the database."""
    return c.printer.backend == "dryrun"


def _view(c, job: dict) -> dict:
    st = _stock(c)
    data = manual.view(c, job, store.event_papers(c), st)
    data["pool_all"] = manual.roll_pool(c)
    data["stock"] = st
    return data


def _stock(c) -> dict | None:
    data = store.stock_overview(c)
    if data is not None and not _inline(c):
        data["pending"] = stock.pending(c)
    return data


def _file_length(f) -> int:
    f.stream.seek(0, 2)
    n = f.stream.tell()
    f.stream.seek(0)
    return n


# ---------------------------------------------------------------- pages

@bp.get("/admin/anlaesse")
def page_events():
    return send_from_directory(current_app.static_folder, "anlaesse.html")


@bp.get("/e/<code>")
def page_guest(code):
    return send_from_directory(current_app.static_folder, "einreichen.html")


# ---------------------------------------------------------------- admin: events

@bp.get("/api/admin/events")
def events():
    c = cfg()
    return jsonify({"jobs": manual.list_jobs(c), "pool": manual.roll_pool(c), "stock": _stock(c),
                    "backend": c.printer.backend})


@bp.post("/api/admin/events")
def event_new():
    c = cfg()
    job = manual.new_job(c, str((request.get_json(silent=True) or {}).get("name", "")))
    return jsonify(_view(c, job))


@bp.get("/api/admin/events/<job_id>")
def event(job_id):
    c = cfg()
    return jsonify(_view(c, manual.load_job(c, job_id)))


@bp.put("/api/admin/events/<job_id>")
def event_update(job_id):
    c = cfg()
    return jsonify(_view(c, manual.update(c, job_id, request.get_json(silent=True) or {})))


@bp.delete("/api/admin/events/<job_id>")
def event_delete(job_id):
    c = cfg()
    conn = db.connect(c.paths.db) if _inline(c) else None
    try:
        manual.delete_job(c, conn, job_id)
    finally:
        if conn:
            conn.close()
    return jsonify({"ok": True})


@bp.post("/api/admin/events/<job_id>/photos")
def event_photos(job_id):
    """Upload one or more photos; with `kind` they are put into the roll pool or onto sheets at once."""
    c = cfg()
    files = request.files.getlist("file")
    if not files:
        return error("Keine Datei")
    form = request.form
    req = {k: form.get(k) for k in ("kind", "w", "h", "paper", "fit", "copies", "format", "width_mm", "height_mm",
                                    "sheet") if form.get(k) not in (None, "")}
    if "borderless" in form:
        req["borderless"] = form.get("borderless") in ("1", "true", "on")
    if req.get("paper") and req["paper"] not in store.event_papers(c):
        return error("Dieses Papier ist für Anlässe nicht freigegeben")
    warnings = []
    for f in files:
        photo = manual.add_photo(c, job_id, f.filename or "foto.jpg", f.stream, _file_length(f))
        if req.get("kind") and req.get("w") and req.get("h"):
            try:
                manual.plan_photo(c, job_id, photo["id"], req)
            except manual.ManualError as exc:
                warnings.append(f"{photo['name']}: hochgeladen, aber nicht eingeplant: {exc}")
    data = _view(c, manual.load_job(c, job_id))
    data["warnings"] = warnings
    return jsonify(data)


@bp.delete("/api/admin/events/<job_id>/photos/<photo_id>")
def event_photo_delete(job_id, photo_id):
    c = cfg()
    return jsonify(_view(c, manual.remove_photo(c, job_id, photo_id)))


@bp.get("/admin-event-thumb/<job_id>/<photo_id>")
def event_thumb(job_id, photo_id):
    path = manual.thumb_path(cfg(), job_id, photo_id)
    if not path.is_file():
        return error("Nicht gefunden", 404)
    return send_file(path, mimetype="image/jpeg", max_age=3600)


@bp.post("/api/admin/events/<job_id>/plan")
def event_plan(job_id):
    c = cfg()
    body = request.get_json(silent=True) or {}
    if body.get("paper") and body["paper"] not in store.event_papers(c):
        return error("Dieses Papier ist für Anlässe nicht freigegeben")
    return jsonify(_view(c, manual.plan_photo(c, job_id, str(body.get("photo", "")), body)))


@bp.post("/api/admin/events/<job_id>/move")
def event_move(job_id):
    c = cfg()
    body = request.get_json(silent=True) or {}
    return jsonify(_view(c, manual.move_item(c, job_id, str(body.pop("item", "")), body)))


@bp.post("/api/admin/events/<job_id>/arrange")
def event_arrange(job_id):
    c = cfg()
    sheet = (request.get_json(silent=True) or {}).get("sheet")
    return jsonify(_view(c, manual.arrange(c, job_id, sheet)))


@bp.post("/api/admin/events/<job_id>/submit")
def event_submit(job_id):
    c = cfg()
    return jsonify(_view(c, manual.set_submit(c, job_id, request.get_json(silent=True) or {})))


@bp.post("/api/admin/events/<job_id>/submissions/plan")
@bp.post("/api/admin/events/<job_id>/submissions/<sub_id>/plan")
def event_submissions_plan(job_id, sub_id=None):
    c = cfg()
    job, problems = manual.plan_submissions(c, job_id, sub_id, _stock(c))
    data = _view(c, job)
    data["warnings"] = problems
    return jsonify(data)


@bp.post("/api/admin/events/<job_id>/assign")
def event_assign(job_id):
    """The print master puts guest prints on the roll or on a sheet format: {choices: {photo: target}}."""
    c = cfg()
    choices = (request.get_json(silent=True) or {}).get("choices")
    if not isinstance(choices, dict) or not choices:
        return error("Nichts gewählt")
    job, problems = manual.assign(c, job_id, {str(k): str(v) for k, v in choices.items()}, _stock(c))
    data = _view(c, job)
    data["warnings"] = problems
    return jsonify(data)


@bp.delete("/api/admin/events/<job_id>/submissions/<sub_id>")
def event_submission_delete(job_id, sub_id):
    c = cfg()
    return jsonify(_view(c, manual.remove_submission(c, job_id, sub_id)))


@bp.post("/api/admin/events/<job_id>/release")
def event_release(job_id):
    """Send single sheets to the printer («Druckstation»)."""
    c = cfg()
    sheets = (request.get_json(silent=True) or {}).get("sheets")
    if not isinstance(sheets, list) or not sheets:
        return error("Keine Bogen gewählt")
    ids = manual.release_sheets(c, job_id, [str(s) for s in sheets], "Admin")
    data = _view(c, manual.load_job(c, job_id))
    data["message"] = (f"{len(ids)} Bogen freigegeben. Sie warten an der Druckstation, bis dort jemand "
                       "das Papier einlegt und bestätigt.")
    return jsonify(data)


@bp.post("/api/admin/events/<job_id>/back-to-pool")
def event_back_to_pool(job_id):
    c = cfg()
    release = str((request.get_json(silent=True) or {}).get("release", ""))
    return jsonify(_view(c, manual.back_to_pool(c, job_id, release)))


@bp.post("/api/admin/events/<job_id>/preview")
def event_preview(job_id):
    c = cfg()
    pdf = manual.preview(c, job_id, str((request.get_json(silent=True) or {}).get("sheet", "")))
    rel = pdf.relative_to(c.paths.batches).as_posix()
    png = pdf.with_name(pdf.stem + "_preview.png")
    return jsonify({"pdf_url": f"/batches/{rel}",
                    "preview_url": f"/batches/{png.relative_to(c.paths.batches).as_posix()}" if png.is_file() else None})


# ---------------------------------------------------------------- admin: roll pool

@bp.get("/api/admin/pool")
def pool():
    c = cfg()
    return jsonify({"pool": manual.roll_pool(c), "stock": _stock(c)})


@bp.post("/api/admin/pool/<paper>/release")
def pool_release(paper):
    """«Rollendruck starten»: all waiting roll prints of this paper, from all events, together."""
    c = cfg()
    eid = manual.release_roll(c, paper, "Admin")
    return jsonify({"id": eid, "pool": manual.roll_pool(c), "stock": _stock(c),
                    "message": f"Rollendruck auf {c.paper(paper).name} freigegeben. Er wartet an der Druckstation, "
                               "bis dort jemand die Rolle bestätigt."})


# ---------------------------------------------------------------- admin: paper stock

@bp.get("/api/admin/stock")
def stock_get():
    c = cfg()
    return jsonify({"stock": _stock(c), "inline": _inline(c)})


@bp.post("/api/admin/stock")
def stock_change():
    """Enter a new roll, a measured rest or sheets. The printer PC owns the numbers: in test mode
    they change at once, otherwise with the next run there (at most 15 minutes)."""
    c = cfg()
    body = dict(request.get_json(silent=True) or {})
    if body.get("m") not in (None, ""):
        try:
            body["mm"] = float(body["m"]) * 1000
        except (TypeError, ValueError):
            return error("Restlänge: bitte eine Zahl")
    body["by"] = "Admin"
    if _inline(c):
        conn = db.connect(c.paths.db)
        try:
            message = stock.apply(c, conn, body)
            stock.publish(c, conn)
        except KeyError as exc:
            return error(str(exc))
        finally:
            conn.close()
    else:
        stock.request(c, body)
        message = "Übermittelt: der Druck-PC übernimmt es beim nächsten Lauf (spätestens in 15 Minuten)."
    return jsonify({"message": message, "stock": _stock(c)})


# ---------------------------------------------------------------- guests: hand in photos

@bp.get("/api/einreichen/<code>")
def guest(code):
    c = cfg()
    info = manual.guest_info(c, manual.job_by_code(c, code), store.event_papers(c), _stock(c))
    info["borders_mm"] = store.settings(c, with_prices=False).get("borders_mm", [0])
    return jsonify(info)


@bp.post("/api/einreichen/<code>")
def guest_new(code):
    c = cfg()
    body = request.get_json(silent=True) or {}
    sub = manual.new_submission(c, code, body.get("name", ""), body.get("note", ""))
    return jsonify({"id": sub["id"]})


@bp.post("/api/einreichen/<code>/<sub_id>/photos")
def guest_photo(code, sub_id):
    c = cfg()
    f = request.files.get("file")
    if f is None:
        return error("Keine Datei")
    try:
        item = json.loads(request.form.get("item") or "{}")
    except ValueError:
        return error("Ungültige Angaben")
    photo = manual.add_guest_photo(c, code, sub_id, f.filename or "foto.jpg", f.stream, _file_length(f),
                                   item, store.event_papers(c), _stock(c))
    return jsonify({"ok": True, "name": photo["name"], "px": [photo["px_w"], photo["px_h"]]})
