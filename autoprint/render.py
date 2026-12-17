"""Build the batch: one PDF page as wide as the roll, plus a small PNG preview.

Every image is cropped, downsampled and converted into the paper profile one at a time
(low memory, also on a Raspberry Pi) and embedded at its exact position in mm. Crop
marks sit in the gap between prints; below each print, outside the marks, a 6 pt label names
the print, the customer (intake field "label"), the pickup date and the size, for sorting.
"""
from __future__ import annotations

import base64
import json
import re
import shutil
import sqlite3
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from . import colorpipe
from .config import Config
from .planner import Plan

MARK_LEN_MM = 3.0
MARK_GAP_MM = 1.0   # distance between the end of the bleed and the start of a mark
LABEL_PAD_MM = 0.25  # free space above and below the label inside the gap
PT_MM = 0.3528      # 1 pt in mm


def gap_geometry(gutter_mm: float, bleed_mm: float, label_pt: float) -> tuple[float, float, float]:
    """Crop mark offset and length, and the label size, that fit into the gap between two prints.

    Each print may use half the gap for its marks (the neighbour's marks come from the other side),
    outside its own bleed. The label sits under the print between its bleed and the neighbour's
    bleed, so it never runs into the next image. Narrow gaps get shorter marks and smaller labels."""
    room = max(0.0, gutter_mm / 2 - bleed_mm)
    gap = min(MARK_GAP_MM, room / 3)
    length = max(0.0, min(MARK_LEN_MM, room - gap))
    label_room = gutter_mm - 2 * bleed_mm - 2 * LABEL_PAD_MM
    size = min(label_pt, label_room / PT_MM)
    return bleed_mm + gap, length, size


class RenderItemError(RuntimeError):
    def __init__(self, item_id: str, message: str):
        super().__init__(f"{item_id}: {message}")
        self.item_id = item_id


@dataclass
class BatchFiles:
    pdf: Path
    preview: Path


@dataclass
class SheetGeometry:
    """The page for build(): by default the roll (as wide as the paper, as long as the plan, prints
    offset by the side and lead margins). Manual prints place prints anywhere on a roll section or
    a single sheet and may leave out the crop marks and labels."""
    width_mm: float
    height_mm: float
    origin_x_mm: float          # placements are relative to this point of the page
    origin_y_mm: float
    header: bool = True         # batch name, paper and date in the lead margin
    marks: bool = True
    labels: bool = True
    gutter_mm: float | None = None   # for the size of marks and labels; None = [layout] gutter_mm


def _prepare_image(row: sqlite3.Row, rotated: bool, cfg: Config) -> tuple[Image.Image, float, float, float, float]:
    """Return (image in paper space, x_off, y_off, box_w, box_h) relative to the trim box, in mm, unrotated."""
    paper = cfg.paper(row["paper_id"])
    w, h = row["width_mm"], row["height_mm"]
    white = row["border_mm"] or 0.0
    inner_w, inner_h = w - 2 * white, h - 2 * white   # picture area inside the white border
    img, icc = colorpipe.load(Path(row["image_path"]))

    if row["fit"] == "fill":
        b = cfg.layout.bleed_mm if white == 0 else 0.0  # a white border is cut through white paper
        box_w, box_h = inner_w + 2 * b, inner_h + 2 * b
        off_x = off_y = white - b
        iw, ih = img.size
        if row["crop"]:
            c = json.loads(row["crop"])
            gx, gy = c["w"] * b / inner_w, c["h"] * b / inner_h  # grow the chosen part by the bleed
            left, top = max(0.0, c["x"] - gx) * iw, max(0.0, c["y"] - gy) * ih
            right, bottom = min(1.0, c["x"] + c["w"] + gx) * iw, min(1.0, c["y"] + c["h"] + gy) * ih
            img = img.crop((round(left), round(top), round(right), round(bottom)))
            iw, ih = img.size
        target_ratio = box_w / box_h
        if iw / ih > target_ratio:            # too wide: cut the sides
            new_w = round(ih * target_ratio)
            left = (iw - new_w) // 2
            img = img.crop((left, 0, left + new_w, ih))
        else:                                 # too tall: cut top and bottom
            new_h = round(iw / target_ratio)
            top = (ih - new_h) // 2
            img = img.crop((0, top, iw, top + new_h))
    else:  # fit: whole picture, centred in the picture area, white around it
        iw, ih = img.size
        scale = min(inner_w / iw, inner_h / ih)
        box_w, box_h = iw * scale, ih * scale
        off_x, off_y = white + (inner_w - box_w) / 2, white + (inner_h - box_h) / 2

    max_px = (round(box_w / 25.4 * cfg.layout.render_dpi), round(box_h / 25.4 * cfg.layout.render_dpi))
    if img.size[0] > max_px[0] or img.size[1] > max_px[1]:
        img = img.resize(max_px, Image.Resampling.LANCZOS)

    img = colorpipe.to_paper(img, icc, paper)
    if rotated:
        img = img.transpose(Image.Transpose.ROTATE_90)
    return img, off_x, off_y, box_w, box_h


MIN_LABEL_PT = 4.0


_PDF_NUM = rb"(-?[\d.]+)"
_PDF_OPS = re.compile(
    rb"(?P<img>" + b" ".join([_PDF_NUM] * 6) + rb" cm\s*/\S+ Do)"
    rb"|(?P<line>n " + b" ".join([_PDF_NUM] * 2) + rb" m " + b" ".join([_PDF_NUM] * 2) + rb" l S)"
    rb"|(?P<text>1 0 0 1 " + b" ".join([_PDF_NUM] * 2) + rb" Tm \((?P<s>[^ )\\]+))")


def layout_from_pdf(pdf_path: Path, item_ids: set[str]) -> dict | None:
    """Where each print sits, read back from a batch PDF written by render_batch (for batches built
    before the layout was stored). Per print the PDF has: the picture, the crop marks at the trim
    corners, then the label starting with the item id. None if the PDF cannot be read."""
    try:
        raw = Path(pdf_path).read_bytes()
    except OSError:
        return None
    box = re.search(rb"/MediaBox \[\s*" + b"\s+".join([_PDF_NUM] * 4) + rb"\s*\]", raw)
    if not box:
        return None
    to_mm = 25.4 / 72
    page_w, page_h = float(box.group(3)) * to_mm, float(box.group(4)) * to_mm
    items = []
    for m in re.finditer(rb"\d+ 0 obj\s*<<((?:(?!endobj).)*?)>>\s*stream\r?\n(.*?)endstream", raw, re.S):
        head, data = m.group(1), m.group(2)
        if b"/Image" in head:
            continue
        try:
            if b"ASCII85" in head:
                data = base64.a85decode(data.strip().removesuffix(b"~>"))
            if b"Flate" in head:
                data = zlib.decompress(data)
        except (ValueError, zlib.error):
            continue
        xs: list[float] = []
        ys: list[float] = []
        picture = None
        for op in _PDF_OPS.finditer(data):
            g = op.groups()
            if op.group("img"):
                w, _, _, h, x, y = (float(v) for v in g[1:7])
                picture, xs, ys = (x, y, w, h), [], []
            elif op.group("line"):
                x1, y1, x2, y2 = (float(v) for v in g[8:12])
                if abs(x1 - x2) < 0.01:
                    xs.append(x1)
                elif abs(y1 - y2) < 0.01:
                    ys.append(y1)
            elif op.group("text"):
                iid = op.group("s").decode("latin-1")
                if iid in item_ids and (xs and ys or picture):
                    if xs and ys:                     # trim box from the crop marks
                        left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
                    else:                             # no marks: the picture itself
                        x, y, w, h = picture
                        left, right, bottom, top = x, x + w, y, y + h
                    items.append({"id": iid, "x": round(left * to_mm, 1), "y": round(page_h - top * to_mm, 1),
                                  "w": round((right - left) * to_mm, 1), "h": round((top - bottom) * to_mm, 1)})
                xs, ys, picture = [], [], None
    if not items:
        return None
    return {"page_w": round(page_w, 1), "page_h": round(page_h, 1), "items": items}


def label_text(row: sqlite3.Row, rotated: bool) -> str:
    parts = [row["item_id"]]
    if row["label"]:
        parts.append(row["label"])
    if row["due"]:
        parts.append(f"Abholung {datetime.strptime(row['due'], '%Y-%m-%d').strftime('%d.%m.')}")
    parts.append(f"{row['width_mm'] / 10:g}×{row['height_mm'] / 10:g} cm" + (" (gedreht)" if rotated else ""))
    if "reprint_of" in row.keys() and row["reprint_of"]:
        parts.append("Nachdruck")
    # the PDF uses a standard font (Latin-1): replace what it cannot show
    return " · ".join(parts).encode("cp1252", "replace").decode("cp1252")


def fit_label(text: str, width_mm: float, size_pt: float) -> tuple[str, float]:
    """Shrink the label to the print's width, down to MIN_LABEL_PT; then shorten it."""
    room = width_mm * mm
    size = size_pt
    while stringWidth(text, "Helvetica", size) > room and size > MIN_LABEL_PT:
        size = max(MIN_LABEL_PT, size - 0.25)
    while stringWidth(text, "Helvetica", size) > room and len(text) > 4:
        text = text[:-2].rstrip() + "…"
    return text, size


def build(cfg: Config, conn: sqlite3.Connection, plan: Plan, batch_id: str,
          sheet: SheetGeometry | None = None, rows: dict | None = None) -> BatchFiles:
    """rows: the items by item_id (dicts with the columns of `items`); default: read from conn."""
    lay = cfg.layout
    paper = cfg.paper(plan.paper_id)
    geo = sheet or SheetGeometry(paper.roll_width_mm, plan.length_mm, lay.side_margin_mm, lay.lead_margin_mm)
    # Build everything in the local temp folder and move it into the shared folder only when
    # complete, so Google Drive never uploads a half-written PDF.
    tmp = cfg.paths.tmp / batch_id
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)

    page_w, page_h = geo.width_mm, geo.height_mm
    pdf_path = tmp / f"{batch_id}.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=(page_w * mm, page_h * mm), pageCompression=1)
    c.setTitle(batch_id)

    pv_scale = lay.preview_dpi / 25.4
    preview = Image.new("RGB", (max(1, round(page_w * pv_scale)), max(1, round(page_h * pv_scale))), "white")
    pv = ImageDraw.Draw(preview)

    def pdf_y(top_mm: float, height_mm: float) -> float:
        """Convert a top-down y (feed direction) to reportlab's bottom-up coordinates."""
        return (page_h - top_mm - height_mm) * mm

    preview_labels: list[tuple[list[int], str]] = []
    if rows is None:
        rows = {r["item_id"]: r for r in conn.execute(
            f"SELECT * FROM items WHERE item_id IN ({','.join('?' * len(plan.item_ids))})", plan.item_ids)}

    if geo.header:
        c.setFont("Helvetica", lay.label_pt)
        c.setFillGray(0.35)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        c.drawString(lay.side_margin_mm * mm, pdf_y(lay.lead_margin_mm / 2, 0),
                     f"{batch_id}  ·  {paper.name}  ·  {len(plan.item_ids)} Drucke  ·  {stamp}")

    gutter = lay.gutter_mm if geo.gutter_mm is None else geo.gutter_mm
    mark_off, mark_len, label_pt = gap_geometry(gutter, lay.bleed_mm, lay.label_pt)

    for i, p in enumerate(plan.packing.placements):
        row = rows[p.id]
        tx, ty = geo.origin_x_mm + p.x, geo.origin_y_mm + p.y  # trim box, top-left, mm
        try:
            img, ox, oy, bw, bh = _prepare_image(row, p.rotated, cfg)
        except Exception as exc:  # broken file, bad profile, ...: park this item, keep the rest
            shutil.rmtree(tmp, ignore_errors=True)
            raise RenderItemError(p.id, str(exc)) from exc
        if p.rotated:  # rotate the unrotated offsets by 90° counter-clockwise
            ox, oy, bw, bh = oy, row["width_mm"] - ox - bw, bh, bw

        if lay.jpeg_quality > 0:
            img_path = tmp / f"img{i:03d}.jpg"
            img.save(img_path, "JPEG", quality=lay.jpeg_quality, subsampling=0, dpi=(lay.render_dpi,) * 2)
        else:
            img_path = tmp / f"img{i:03d}.png"
            img.save(img_path, "PNG")
        c.drawImage(str(img_path), (tx + ox) * mm, pdf_y(ty + oy, bh), bw * mm, bh * mm)

        # crop marks at the four trim corners, pointing away from the print
        c.setStrokeGray(0)
        c.setLineWidth(0.25)
        if geo.marks and mark_len > 0:
            for cx, sx in ((tx, -1), (tx + p.w, 1)):
                for cy, sy in ((ty, -1), (ty + p.h, 1)):
                    c.line((cx + sx * mark_off) * mm, pdf_y(cy, 0),
                           (cx + sx * (mark_off + mark_len)) * mm, pdf_y(cy, 0))
                    c.line(cx * mm, pdf_y(cy + sy * mark_off, 0),
                           cx * mm, pdf_y(cy + sy * (mark_off + mark_len), 0))
        if geo.labels and label_pt >= 3:      # narrower gaps (manual prints): no label
            c.setFillGray(0.2)
            start = (mark_off + mark_len + 1) if geo.marks else 1
            text, size = fit_label(label_text(row, p.rotated), p.w - 2 * start, label_pt)
            c.setFont("Helvetica", size)
            # baseline: below the bleed, cap height (~0.75 em) above it; descenders stay above the next bleed
            c.drawString((tx + start) * mm, pdf_y(ty + p.h + lay.bleed_mm + LABEL_PAD_MM + 0.75 * size * PT_MM, 0), text)

        # preview
        box = [round(v * pv_scale) for v in (tx + ox, ty + oy, tx + ox + bw, ty + oy + bh)]
        thumb = img.resize((max(1, box[2] - box[0]), max(1, box[3] - box[1])))
        preview.paste(thumb, (box[0], box[1]))
        trim = [round(v * pv_scale) for v in (tx, ty, tx + p.w, ty + p.h)]
        pv.rectangle(trim, outline=(220, 0, 0))
        preview_labels.append((trim, f"{p.id} {row['label'] or ''}".strip()))
        img.close()

    c.showPage()
    c.save()

    # Preview only: at its low resolution the gap is a few pixels, so the name goes on a small tag
    # inside the print (in the PDF it is printed in the gap, outside the trim line).
    font = ImageFont.load_default(size=9)
    for trim, text in preview_labels:
        room = trim[2] - trim[0] - 8
        while text and pv.textlength(text, font=font) > room:
            text = text[:-2] + "…" if len(text) > 3 else ""
        if text:
            box = (trim[0] + 2, trim[3] - 13, trim[0] + 6 + pv.textlength(text, font=font), trim[3] - 2)
            pv.rectangle(box, fill=(255, 255, 255))
            pv.text((box[0] + 2, box[1] + 1), text, fill=(40, 40, 40), font=font)

    pv.rectangle([0, 0, preview.width - 1, preview.height - 1], outline=(150, 150, 150))
    preview_path = tmp / f"{batch_id}_preview.png"
    preview.save(preview_path)

    out = cfg.paths.batches / batch_id
    out.mkdir(parents=True, exist_ok=True)
    final = BatchFiles(pdf=out / pdf_path.name, preview=out / preview_path.name)
    shutil.move(str(preview_path), final.preview)
    shutil.move(str(pdf_path), final.pdf)
    shutil.rmtree(tmp, ignore_errors=True)
    return final


# ---------------------------------------------------------------- nozzle care strip

MAINTENANCE_HEIGHT_MM = 60.0
MAINTENANCE_DPI = 100


def _maintenance_image(width_mm: float, height_mm: float) -> Image.Image:
    """Full colour hues, dark hues, primaries and a grey ramp: every ink channel gets some work."""
    import colorsys
    px = lambda v: max(1, round(v / 25.4 * MAINTENANCE_DPI))  # noqa: E731
    w, h = px(width_mm), px(height_mm)
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)
    bands = 4
    band = h // bands
    for x in range(w):
        hue = x / w
        bright = tuple(round(v * 255) for v in colorsys.hsv_to_rgb(hue, 1, 1))
        dark = tuple(round(v * 255) for v in colorsys.hsv_to_rgb(hue, 1, 0.45))
        grey = round(255 * (1 - x / max(1, w - 1)))
        draw.line([(x, 0), (x, band - 1)], fill=bright)
        draw.line([(x, band), (x, 2 * band - 1)], fill=dark)
        draw.line([(x, 3 * band), (x, h - 1)], fill=(grey, grey, grey))
    patches = [(0, 255, 255), (255, 0, 255), (255, 255, 0), (255, 0, 0), (0, 160, 0), (0, 0, 200),
               (0, 0, 0), (60, 60, 60), (128, 128, 128), (200, 200, 200)]
    step = w / len(patches)
    for i, colour in enumerate(patches):
        draw.rectangle([round(i * step), 2 * band, round((i + 1) * step) - 1, 3 * band - 1], fill=colour)
    return img


def build_maintenance(cfg: Config, paper, batch_id: str) -> BatchFiles:
    lay = cfg.layout
    tmp = cfg.paths.tmp / batch_id
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    page_w = paper.roll_width_mm
    strip_w = page_w - 2 * lay.side_margin_mm
    page_h = max(lay.min_length_mm, lay.lead_margin_mm + MAINTENANCE_HEIGHT_MM + lay.trail_margin_mm)

    img = colorpipe.to_paper(_maintenance_image(strip_w, MAINTENANCE_HEIGHT_MM), None, paper)
    img_path = tmp / "strip.png"
    img.save(img_path, "PNG")
    pdf_path = tmp / f"{batch_id}.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=(page_w * mm, page_h * mm), pageCompression=1)
    c.setTitle(batch_id)
    top = page_h - lay.lead_margin_mm - MAINTENANCE_HEIGHT_MM
    c.drawImage(str(img_path), lay.side_margin_mm * mm, top * mm, strip_w * mm, MAINTENANCE_HEIGHT_MM * mm)
    c.setFont("Helvetica", lay.label_pt)
    c.setFillGray(0.35)
    c.drawString(lay.side_margin_mm * mm, (page_h - lay.lead_margin_mm / 2) * mm,
                 f"Düsenpflege · {paper.name} · {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    c.showPage()
    c.save()

    scale = lay.preview_dpi / 25.4
    preview = Image.new("RGB", (round(page_w * scale), round(page_h * scale)), "white")
    preview.paste(img.resize((round(strip_w * scale), round(MAINTENANCE_HEIGHT_MM * scale))),
                  (round(lay.side_margin_mm * scale), round(lay.lead_margin_mm * scale)))
    preview_path = tmp / f"{batch_id}_preview.png"
    preview.save(preview_path)
    img.close()

    out = cfg.paths.batches / batch_id
    out.mkdir(parents=True, exist_ok=True)
    final = BatchFiles(pdf=out / pdf_path.name, preview=out / preview_path.name)
    shutil.move(str(preview_path), final.preview)
    shutil.move(str(pdf_path), final.pdf)
    shutil.rmtree(tmp, ignore_errors=True)
    return final
