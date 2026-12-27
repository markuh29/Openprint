"""Testbestellungen für den lokalen Shop: nur Canon-Papier, viele 10x15, pro Bestellung 3-10 Drucke in
gemischten Grössen, alle bezahlt (Testzahlung). Abholtermin: der letzte buchbare Abholtag.

    ~/.venvs/autoprint/bin/python tools/testbestellungen.py

Erzeugt bei jedem Aufruf 8 weitere Bestellungen und nimmt die anderen Papiere aus dem Shop
(im Admin unter «Papiere im Shop» wieder einschaltbar). Nur für Tests, nie auf dem Drucker-PC.
"""
import io
import os
import random
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PIL import Image, ImageDraw, ImageFont
import shop.app

app = shop.app.app.test_client()
os.environ["OPENPRINT_ADMIN_PASSWORD"] = secrets.token_hex(16)    # nur in diesem Prozess: gibt es schon ein
app.post("/api/admin/login", json={"password": os.environ["OPENPRINT_ADMIN_PASSWORD"]})   # Admin-Konto, geht es trotzdem
PAPER = "canon-pro-luster"
rnd = random.Random(2027)

# Fine Art vorläufig aus dem Shop nehmen (im Admin unter «Papiere im Shop» wieder einschaltbar)
papers = app.get("/api/admin/papers").json["papers"]
for p in papers:
    p["active"] = p["id"] == PAPER
r = app.post("/api/admin/papers", json={"papers": papers}); assert r.status_code == 200, r.json

dates = app.get("/api/pickup/dates").json["dates"]
assert dates, "Kein buchbarer Abholtag: zuerst im Admin einen anlegen"
pickup = {"date": dates[-1]["date"], "window": dates[-1]["windows"][0]}

# Grössen mit Gewicht: vor allem 10x15
SIZES = [((100, 150), 10), ((130, 180), 4), ((150, 200), 3), ((200, 300), 2), ((300, 400), 1), ((300, 450), 1)]
FONT = ImageFont.load_default(size=60)

def image(w_mm, h_mm, text):
    w, h = round(w_mm / 25.4 * 200), round(h_mm / 25.4 * 200)
    if rnd.random() < 0.5:
        w, h = h, w                                    # Querformat
    a, b = [tuple(rnd.randrange(30, 230) for _ in range(3)) for _ in range(2)]
    small = Image.new("RGB", (2, 64)); d = ImageDraw.Draw(small)
    for y in range(64):
        t = y / 63; d.line([(0, y), (1, y)], fill=tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3)))
    img = small.resize((w, h), Image.BILINEAR)
    ImageDraw.Draw(img).text((40, 40), text, fill="white", font=FONT, stroke_width=3, stroke_fill="black")
    buf = io.BytesIO(); img.save(buf, "JPEG", quality=85); buf.seek(0)
    return buf, w > h

CUSTOMERS = [("Anna Meier", "Seestrasse 12", "6003", "Luzern"), ("Luca Frei", "Bahnhofstrasse 4", "8001", "Zürich"),
             ("Mia Keller", "Marktgasse 7", "3011", "Bern"), ("Noah Huber", "Rosenweg 3", "6300", "Zug"),
             ("Lea Schmid", "Dorfstrasse 21", "6010", "Kriens"), ("Elias Weber", "Industriestrasse 9", "6005", "Luzern"),
             ("Sara Brunner", "Kirchweg 2", "6020", "Emmenbrücke"), ("Jonas Fischer", "Hauptstrasse 40", "6030", "Ebikon")]
total = 0
for n, (name, street, zip_, city) in enumerate(CUSTOMERS):
    want = rnd.randint(3, 10)                          # Drucke in dieser Bestellung (inkl. Exemplare)
    lines, count = [], 0
    while count < want:
        (w, h), = rnd.choices([s for s, _ in SIZES], weights=[g for _, g in SIZES])
        copies = min(want - count, 2 if (w, h) == (100, 150) and rnd.random() < 0.3 else 1)
        buf, landscape = image(w, h, f"{name.split()[0]} {len(lines) + 1}")
        up = app.post("/api/upload", data={"file": (buf, f"bild_{len(lines) + 1}.jpg")},
                      content_type="multipart/form-data").json
        if landscape:
            w, h = h, w
        lines.append({"upload_id": up["upload_id"], "paper": PAPER, "width_mm": w, "height_mm": h,
                      "border_mm": rnd.choice([0, 0, 10]), "fit": "fill", "crop": {"x": 0, "y": 0, "w": 1, "h": 1},
                      "copies": copies})
        count += copies
    r = app.post("/api/checkout", json={"lines": lines, "shipping_id": "pickup", "terms": True, "pickup": pickup,
                 "customer": {"name": name, "email": name.lower().replace(" ", ".") + "@example.ch",
                              "street": street, "zip": zip_, "city": city, "country": "CH"}})
    assert r.status_code == 200, r.json
    o = r.json
    v = app.post(f"/api/orders/{o['order_no']}/pay", json={"token": o["token"], "success": True}).json
    sizes = ", ".join(f"{l['copies']}× {round(l['width_mm']/10)}×{round(l['height_mm']/10)}" for l in lines)
    print(f"{o['order_no']} {name:14} {v['status']:5} {count:2} Drucke: {sizes}")
    total += count
print(f"Total {total} Drucke, Abholung {pickup['date']} {pickup['window']}")
