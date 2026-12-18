"""Put fake orders with generated test images into the inbox.

python tools/make_test_orders.py [--count 8] [--paper canon-pro-luster] [--age-days 0] [--inbox data/inbox]
"""
from __future__ import annotations

import argparse
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageCms, ImageDraw

SIZES_MM = [(200, 300), (300, 400), (400, 500), (500, 700), (150, 200), (300, 300), (210, 297), (600, 400)]


def make_image(path: Path, w_mm: float, h_mm: float, label: str, dpi: int = 200) -> None:
    w, h = round(w_mm / 25.4 * dpi), round(h_mm / 25.4 * dpi)
    rnd = random.Random(label)
    c1 = tuple(rnd.randint(0, 255) for _ in range(3))
    c2 = tuple(rnd.randint(0, 255) for _ in range(3))
    grad = Image.linear_gradient("L").resize((w, h))
    img = Image.composite(Image.new("RGB", (w, h), c1), Image.new("RGB", (w, h), c2), grad)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w - 1, h - 1], outline="black", width=max(2, w // 200))
    d.line([0, 0, w, h], fill="white", width=3)
    d.line([0, h, w, 0], fill="white", width=3)
    d.text((w // 20, h // 20), f"{label}\n{w_mm:g}x{h_mm:g} mm\nOBEN", fill="black", font_size=max(20, w // 15))
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    img.save(path, "JPEG", quality=90, dpi=(dpi, dpi), icc_profile=srgb.tobytes())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=8)
    ap.add_argument("--paper", default="canon-pro-luster")
    ap.add_argument("--age-days", type=float, default=0)
    ap.add_argument("--inbox", default="data/inbox")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    random.seed(args.seed)
    inbox = Path(args.inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    created = (datetime.now(timezone.utc) - timedelta(days=args.age_days)).isoformat(timespec="seconds")
    stamp = int(time.time()) % 100000
    for n in range(args.count):
        w, h = random.choice(SIZES_MM)
        item_id = f"T{stamp}-{n + 1}"
        image = f"{item_id}.jpg"
        make_image(inbox / image, w, h, item_id)
        order = {"order_id": f"T{stamp}", "item_id": item_id, "image": image, "width_mm": w,
                 "height_mm": h, "paper": args.paper, "fit": "fill", "copies": 1, "created_at": created}
        tmp = inbox / f"{item_id}.json.tmp"
        tmp.write_text(json.dumps(order, indent=2), encoding="utf-8")
        os.replace(tmp, inbox / f"{item_id}.json")
        past = time.time() - 60
        os.utime(inbox / f"{item_id}.json", (past, past))  # skip the intake settle delay in tests
        print(f"{item_id}: {w}x{h} mm")


if __name__ == "__main__":
    main()
