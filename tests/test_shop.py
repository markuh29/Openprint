"""Storefront API: upload -> quote -> checkout -> pay -> inbox -> print. Skipped without Flask."""
from __future__ import annotations

import importlib
import io
import os
import shutil
import sys
import tempfile
import json
import sqlite3
import unittest
from datetime import date, timedelta
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import flask  # noqa: F401
except ImportError:  # pragma: no cover
    flask = None

CUSTOMER = {"email": "kunde@example.com", "name": "Test Kunde", "street": "Bahnhofstrasse 1",
            "zip": "8001", "city": "Zürich", "country": "CH"}


@unittest.skipIf(flask is None, "Flask nicht installiert (requirements-shop.txt)")
class ShopApiTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="autoprint-shop-"))
        text = (ROOT / "config.toml").read_text(encoding="utf-8").replace('local_dir = ""', 'local_dir = "local"')
        (self.dir / "config.toml").write_text(text, encoding="utf-8")
        os.environ["AUTOPRINT_CONFIG"] = str(self.dir / "config.toml")
        import shop.app
        self.app = importlib.reload(shop.app).app.test_client()
        from autoprint import db, stock
        from autoprint.config import load
        self.cfg = load(self.dir / "config.toml")
        conn = db.connect(self.cfg.paths.db)
        for paper in self.cfg.papers:          # plenty of paper on every roll
            stock.set_roll(self.cfg, conn, paper, 100_000)
        conn.close()
        r = self.app.post("/api/admin/pickup", json={"lead_days": 7, "days": [
            {"date": self.day(8), "windows": "10:00-12:00, 14:00-17:00"}, {"date": self.day(24), "windows": ["09:00-11:00"]}]})
        self.assertEqual(r.status_code, 200, r.json)

    @staticmethod
    def day(offset: int) -> str:
        return (date.today() + timedelta(days=offset)).isoformat()

    def tearDown(self):
        os.environ.pop("AUTOPRINT_CONFIG", None)
        shutil.rmtree(self.dir, ignore_errors=True)

    def get_status(self, url: str) -> int:
        r = self.app.get(url)
        r.close()  # file responses keep the file open until closed
        return r.status_code

    def upload(self, size=(3000, 2000)):
        buf = io.BytesIO()
        Image.new("RGB", size, (200, 120, 40)).save(buf, "JPEG")
        buf.seek(0)
        r = self.app.post("/api/upload", data={"file": (buf, "bild.jpg")}, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.json)
        return r.json

    def line(self, up, **kw):
        return {"upload_id": up["upload_id"], "paper": "canon-pro-luster", "width_mm": 300, "height_mm": 200,
                "border_mm": 10, "fit": "fill", "crop": {"x": 0.1, "y": 0.05, "w": 0.8, "h": 0.85}, "copies": 1, **kw}

    def test_large_print_with_less_resolution(self):
        up = self.upload()                                       # 3000 x 2000
        ask = lambda **kw: self.app.post("/api/quote", json={"lines": [  # noqa: E731
            self.line(up, crop=None, border_mm=0, **kw)]}).json["lines"][0]
        self.assertTrue(ask()["quality"]["optimal"])
        large = ask(width_mm=900, height_mm=600)                 # 85 dpi
        self.assertEqual((large["ok"], large["quality"]["level"]), (True, "far"))
        self.assertIn("mindestens 60", ask(width_mm=1500, height_mm=590)["error"])

    def first_pickup(self):
        dates = self.app.get("/api/pickup/dates").json["dates"]
        return {"date": dates[0]["date"], "window": dates[0]["windows"][0]} if dates else None

    def checkout(self, lines, **kw):
        body = {"lines": lines, "customer": CUSTOMER, "shipping_id": "pickup", "terms": True,
                "pickup": self.first_pickup(), **kw}
        return self.app.post("/api/checkout", json=body)

    def test_full_purchase(self):
        up = self.upload()
        self.assertEqual(self.get_status(up["preview_url"]), 200)
        lines = [self.line(up), self.line(up, width_mm=150, height_mm=100, copies=2, border_mm=0)]

        q = self.app.post("/api/quote", json={"lines": lines, "shipping_id": "pickup"}).json
        self.assertTrue(q["ok"], q)
        self.assertEqual(q["shipping_cents"], 0)                         # pickup only
        self.assertEqual(q["total_cents"], q["subtotal_cents"])
        self.assertEqual(q["lines"][1]["total_cents"], 2 * q["lines"][1]["unit_cents"])

        r = self.checkout(lines)
        self.assertEqual(r.status_code, 200, r.json)
        order_no, token = r.json["order_no"], r.json["token"]
        self.assertEqual(r.json["total_cents"], q["total_cents"])       # price from the server
        inbox = Path(self.dir / "data" / "inbox")
        self.assertFalse(inbox.exists() and any(inbox.iterdir()))       # unpaid: nothing to print

        view = self.app.get(f"/api/orders/{order_no}?token={token}").json
        self.assertEqual(view["status"], "pending_payment")
        self.assertEqual(self.get_status(view["lines"][0]["thumb"]), 200)
        self.assertEqual(self.app.post(f"/api/orders/{order_no}/pay", json={"token": "falsch", "success": True}).status_code, 400)

        view = self.app.post(f"/api/orders/{order_no}/pay", json={"token": token, "success": True}).json
        self.assertEqual(view["status"], "paid")
        self.assertEqual(sorted(p.name for p in inbox.glob("*.json")), [f"{order_no}-1.json", f"{order_no}-2.json"])
        handed = json.loads((inbox / f"{order_no}-1.json").read_text(encoding="utf-8"))
        self.assertEqual(handed["due"], self.day(8))                    # the printer knows the pickup date

        r = self.app.post("/api/layout", json={})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(len(r.json["plan"]["items"]), 3)               # line 2 has two copies
        self.assertEqual(r.json["sorting"][0]["order_id"], order_no)
        self.assertTrue(r.json["sorting"][0]["complete"])
        self.assertEqual(self.get_status(r.json["pdf_url"]), 200)

        r = self.app.post("/api/run", json={"force": True})
        self.assertIn("Batch ", r.json["message"], r.json)
        view = self.app.get(f"/api/orders/{order_no}?email=KUNDE@example.com").json
        self.assertEqual({l["state"] for l in view["lines"]}, {"printed"})

        status = lambda to: self.app.post(f"/api/admin/orders/{order_no}/status", json={"status": to})  # noqa: E731
        self.assertEqual(status("picked_up").status_code, 400)          # not before "ready"
        self.assertEqual(status("ready").status_code, 200)
        view = self.app.get(f"/api/orders/{order_no}?token={token}").json
        self.assertEqual((view["status"], {l["state"] for l in view["lines"]}), ("ready", {"ready"}))
        self.assertTrue(view["pickup_info"])
        self.assertIn(order_no, [o["order_no"] for o in self.app.get("/api/admin/orders").json])
        self.assertEqual(len(self.app.get("/api/queue").json["items"]), 3)       # printed, not picked up yet
        self.assertEqual(status("picked_up").status_code, 200)
        self.assertEqual(self.app.get(f"/api/orders/{order_no}?token={token}").json["status"], "picked_up")

        # picked up: off «Bestellungen & Druck», into «Abgeschlossen» with the print book
        self.assertNotIn(order_no, [o["order_no"] for o in self.app.get("/api/admin/orders").json])
        self.assertEqual(self.app.get("/api/queue").json["items"], [])
        done = self.app.get("/api/admin/orders/done").json
        self.assertEqual(([o["order_no"] for o in done["orders"]], done["total"]), ([order_no], 1))
        self.assertTrue(done["orders"][0]["picked_up_at"])
        self.assertEqual(self.app.get("/api/admin/orders/done?q=nobody").json["total"], 0)
        self.assertEqual(self.app.get(f"/api/admin/orders/done?month={done['months'][0]}&q={order_no.lower()}").json["total"], 1)
        self.assertEqual(self.get_status("/admin/abgeschlossen"), 200)
        book = self.app.get("/api/admin/print-book").json["months"]
        self.assertEqual((book[0]["prints"], book[0]["shop"], book[0]["roll"], book[0]["sheet"]), (3, 3, 3, 0))
        self.assertEqual(sum(x["total"] for x in book[0]["sizes"]), 3)
        self.assertEqual(book[0]["papers"][0]["paper"], "canon-pro-luster")
        self.assertGreater(book[0]["roll_used"][0]["mm"], 0)
        r = self.app.get(f"/api/admin/print-book.csv?month={book[0]['month']}")
        self.assertIn("Monat;Grösse;Papier;Medium;Drucke", r.get_data(as_text=True))
        self.assertIn(";Rolle;", r.get_data(as_text=True))
        r.close()

    def test_simulated_run_prints_the_preview(self):
        up = self.upload(size=(6000, 4000))
        sizes = [(100, 150), (130, 180), (150, 200), (200, 300), (300, 400), (100, 150), (130, 180), (300, 450)]
        lines = [self.line(up, width_mm=w, height_mm=h) for w, h in sizes]
        late = self.app.get("/api/pickup/dates").json["dates"][-1]
        r = self.checkout(lines, pickup={"date": late["date"], "window": late["windows"][0]})
        self.assertEqual(r.status_code, 200, r.json)
        self.app.post(f"/api/orders/{r.json['order_no']}/pay", json={"token": r.json["token"], "success": True})
        for _ in range(2):                                    # this run and the one a week later
            preview = self.app.post("/api/layout", json={}).json["plan"]
            self.assertGreater(len(preview["forecast"]), 1, preview)   # spread over several runs
            run = self.app.post("/api/run", json={}).json
            self.assertIn("Simuliert", run["message"])
            printed = sorted(i["item_id"] for i in run["items"] if i["status"] == "printed"
                             and i["batch_id"] in run["pdf_url"])
            self.assertEqual(printed, sorted(preview["items"]))

    def test_print_file_for_pickup_date(self):
        up = self.upload(size=(6000, 4000))
        late = self.app.get("/api/pickup/dates").json["dates"][-1]
        lines = [self.line(up, width_mm=w, height_mm=h) for w, h in [(100, 150), (300, 400), (130, 180)]]
        r = self.checkout(lines, pickup={"date": late["date"], "window": late["windows"][0]})
        self.app.post(f"/api/orders/{r.json['order_no']}/pay", json={"token": r.json["token"], "success": True})
        self.app.post("/api/layout", json={})                    # takes the order in
        dates = self.app.get("/api/admin/date-files").json["dates"]
        self.assertEqual([(d["due"], d["loaded"]) for d in dates], [(late["date"], 3)])
        pv = self.app.post(f"/api/admin/date-files/{late['date']}/preview", json={}).json
        self.assertEqual(pv["count"], 3)
        self.assertEqual(self.get_status(pv["pdf_url"]), 200)
        self.assertEqual(self.app.post("/api/admin/date-files/kein-datum/preview", json={}).status_code, 400)
        run = self.app.post(f"/api/admin/date-files/{late['date']}/print", json={}).json
        self.assertIn("Batch ", run["message"])
        self.assertEqual({i["status"] for i in run["items"]}, {"printed"})
        self.assertEqual(self.app.get("/api/admin/date-files").json["dates"], [])

    def test_reprint_after_misprint(self):
        up = self.upload(size=(6000, 4000))
        lines = [self.line(up, width_mm=100, height_mm=150), self.line(up, width_mm=130, height_mm=180)]
        r = self.checkout(lines)
        order_no, token = r.json["order_no"], r.json["token"]
        self.app.post(f"/api/orders/{order_no}/pay", json={"token": token, "success": True})
        bad = f"{order_no}-1"
        self.assertEqual(self.app.post("/api/admin/reprint", json={"item_ids": [bad]}).status_code, 400)  # not printed
        self.assertIn("Batch ", self.app.post("/api/run", json={"force": True}).json["message"])

        batch = self.app.get("/api/admin/batches").json[0]
        self.assertEqual(sorted(p["id"] for p in batch["prints"]), [f"{order_no}-1", f"{order_no}-2"])
        self.assertEqual(sorted(i["id"] for i in batch["layout"]["items"]), [f"{order_no}-1", f"{order_no}-2"])
        conn = sqlite3.connect(self.dir / "local" / "autoprint.sqlite")      # a batch from before the layout
        conn.execute("UPDATE batches SET layout=NULL"); conn.commit(); conn.close()
        again = self.app.get("/api/admin/batches").json[0]["layout"]
        self.assertEqual(sorted(i["id"] for i in again["items"]), [f"{order_no}-1", f"{order_no}-2"])
        self.assertEqual(again["page_h"], batch["layout"]["page_h"])
        self.assertEqual(self.app.post("/api/admin/reprint", json={"item_ids": []}).status_code, 400)
        self.assertEqual(self.app.post("/api/admin/reprint", json={"item_ids": ["gibt-es-nicht"]}).status_code, 400)

        r = self.app.post("/api/admin/reprint", json={"item_ids": [bad], "reason": "Streifen"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertIn("nächsten Drucklauf", r.json["message"])
        view = self.app.get(f"/api/orders/{order_no}?token={token}").json
        self.assertEqual([l["state"] for l in view["lines"]], ["printing", "printed"])   # not done yet
        prints = {p["id"]: p for p in self.app.get("/api/admin/batches").json[0]["prints"]}
        self.assertEqual(prints[bad]["reprinted"], [f"{bad}-n1"])
        again = self.app.post("/api/admin/reprint", json={"item_ids": [bad]})      # only once per print
        self.assertEqual(again.status_code, 400)
        self.assertIn("schon einmal nachgedruckt", again.json["error"])

        r = self.app.post("/api/admin/reprint", json={"item_ids": [f"{order_no}-2"], "now": True})
        self.assertIn("Batch ", r.json["message"], r.json)                 # printed at once, with the first one
        view = self.app.get(f"/api/orders/{order_no}?token={token}").json
        self.assertEqual({l["state"] for l in view["lines"]}, {"printed"})
        newest = self.app.get("/api/admin/batches").json[0]
        self.assertEqual(sorted(p["id"] for p in newest["prints"]), [f"{bad}-n1", f"{order_no}-2-n1"])
        self.assertTrue(all(p["reprint"] for p in newest["prints"]))

    def test_cancelled_payment_prints_nothing(self):
        up = self.upload()
        r = self.checkout([self.line(up)]).json
        view = self.app.post(f"/api/orders/{r['order_no']}/pay", json={"token": r["token"], "success": False}).json
        self.assertEqual(view["status"], "cancelled")
        inbox = Path(self.dir / "data" / "inbox")
        self.assertFalse(inbox.exists() and any(inbox.iterdir()))

    def test_checkout_rejects_bad_input(self):
        up = self.upload(size=(600, 400))
        too_small = self.line(up, width_mm=500, height_mm=330, border_mm=0, crop=None)
        self.assertIn("Auflösung", self.checkout([too_small]).json["error"])
        self.assertIn("AGB", self.checkout([self.line(up, width_mm=100, height_mm=66)], terms=False).json["error"])
        bad_customer = {**CUSTOMER, "zip": "80"}
        r = self.checkout([self.line(up, width_mm=100, height_mm=66)], customer=bad_customer)
        self.assertIn("PLZ", r.json["error"])
        self.assertEqual(self.checkout([]).status_code, 400)
        self.assertEqual(self.app.get("/api/orders/2612-9999?email=x@y.ch").status_code, 400)
        self.assertEqual(self.get_status("/shop-thumbs/2612-9999/abc/1.jpg"), 404)

    def test_pickup_days(self):
        admin = lambda days, lead=7: self.app.post("/api/admin/pickup", json={"days": days, "lead_days": lead})  # noqa: E731
        r = admin([{"date": self.day(-1), "windows": "10:00-12:00"},           # past: dropped
                   {"date": self.day(3), "windows": "10:00-12:00"},            # inside the lead time
                   {"date": self.day(12), "windows": "14:00-17:00, 10:00-12:00", "note": "Markt"}])
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual([d["date"] for d in r.json["days"]], [self.day(3), self.day(12)])
        self.assertEqual(r.json["days"][1]["windows"], ["10:00-12:00", "14:00-17:00"])
        self.assertEqual(r.json["bookable"], [self.day(12)])
        dates = self.app.get("/api/pickup/dates").json["dates"]
        self.assertEqual([d["date"] for d in dates], [self.day(12)])

        self.assertIn("Zeitfenster", admin([{"date": self.day(12), "windows": "12:00-10:00"}]).json["error"])
        self.assertIn("Zeitfenster", admin([{"date": self.day(12), "windows": ""}]).json["error"])
        self.assertIn("doppelt", admin([{"date": self.day(12), "windows": "10:00-12:00"}] * 2).json["error"])
        self.assertIn("Datum", admin([{"date": "", "windows": "10:00-12:00"}]).json["error"])
        self.assertEqual(admin([], lead=99).status_code, 400)
        self.assertEqual(len(self.app.get("/api/admin/pickup").json["days"]), 2)  # failed saves change nothing

        up = self.upload()
        line = [self.line(up)]
        self.assertIn("keine Abholung", self.checkout(line, pickup={"date": self.day(3), "window": "10:00-12:00"}).json["error"])
        self.assertIn("Zeitfenster", self.checkout(line, pickup={"date": self.day(12), "window": "08:00-09:00"}).json["error"])
        self.assertIn("Abholtermin", self.checkout(line, pickup=None).json["error"])
        r = self.checkout(line, pickup={"date": self.day(12), "window": "14:00-17:00"})
        self.assertEqual(r.status_code, 200, r.json)
        no, token = r.json["order_no"], r.json["token"]
        self.app.post(f"/api/orders/{no}/pay", json={"token": token, "success": True})
        self.assertEqual(self.app.get("/api/admin/pickup").json["bookings"], {self.day(12): 1})
        self.app.post("/api/layout", json={})                              # the printer takes the order in
        printdb = sqlite3.connect(self.dir / "local" / "autoprint.sqlite")
        self.assertEqual(printdb.execute("SELECT due FROM items WHERE order_id=?", (no,)).fetchone()[0], self.day(12))

        # admin moves the order: any upcoming day, lead time does not apply; the printer learns the new date
        move = lambda p: self.app.post(f"/api/admin/orders/{no}/pickup", json={"pickup": p})  # noqa: E731
        self.assertEqual(move({"date": self.day(3), "window": "10:00-12:00"}).status_code, 200)
        self.assertEqual(printdb.execute("SELECT due FROM items WHERE order_id=?", (no,)).fetchone()[0], self.day(3))
        self.assertEqual(move({"date": self.day(5), "window": "10:00-12:00"}).status_code, 400)
        self.assertEqual(move(None).json, {"pickup_date": None, "pickup_window": None})
        self.assertIsNone(printdb.execute("SELECT due FROM items WHERE order_id=?", (no,)).fetchone()[0])
        printdb.close()

        # no day offered at all: customers can still order, we arrange a date later
        self.assertEqual(admin([]).json["bookable"], [])
        r = self.checkout(line, pickup=None)
        self.assertEqual(r.status_code, 200, r.json)
        view = self.app.get(f"/api/orders/{r.json['order_no']}?token={r.json['token']}").json
        self.assertIsNone(view["pickup_date"])

    def test_upload_rejects_bad_files(self):
        r = self.app.post("/api/upload", data={"file": (io.BytesIO(b"x"), "a.exe")}, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        r = self.app.post("/api/upload", data={"file": (io.BytesIO(b"no image"), "a.jpg")},
                          content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.get_status("/uploads/../x/preview.jpg"), 404)

    def test_prices(self):
        from autoprint.config import load
        from shop import store
        c = load(self.dir / "config.toml")
        price = lambda paper, w, h: store.price_cents(store.settings(c)["prices"][paper], w, h, 0.5)  # noqa: E731
        self.assertEqual(price("canon-pro-luster", 100, 150), 100)       # price points stay exact
        self.assertEqual(price("canon-pro-luster", 297, 210), 400)       # A4 landscape
        self.assertEqual(price("hfa-photorag-308", 420, 594), 4950)      # A2
        self.assertEqual(price("hfa-photorag-308", 594, 841), 6850)      # A1
        self.assertEqual(price("hfa-photorag-308", 90, 130), 350)        # below the smallest: its price
        self.assertEqual(price("hfa-photorag-308", 594, 1682), 13700)    # twice A1: twice the price
        # customers pay it plus 8.1 % VAT, rounded to 5 rappen; the VAT shown is the part in it
        self.assertEqual([store.unit_cents(c, "canon-pro-luster", *x) for x in ((100, 150), (210, 297), (594, 841))], [110, 430, 3460])
        c.raw["pricing"]["prices_include_vat"] = True
        self.assertEqual(store.unit_cents(c, "canon-pro-luster", 210, 297), 400)
        c.raw["pricing"]["prices_include_vat"] = False
        # between two points: on the line by area, rounded to 0.50
        a4, a3 = 210 * 297, 297 * 420
        expected = 11.5 + (300 * 400 - a4) / (a3 - a4) * (26.5 - 11.5)
        self.assertEqual(price("hfa-photorag-308", 300, 400), round(round(expected * 2) / 2 * 100))
        sizes = [(100, 150), (130, 180), (200, 300), (300, 400), (400, 600), (500, 700), (600, 900)]
        for paper in ("canon-pro-luster", "hfa-photorag-308"):
            cents = [price(paper, w, h) for w, h in sizes]
            self.assertEqual(cents, sorted(cents))                       # bigger never cheaper
            self.assertTrue(all(c % 50 == 0 for c in cents))
        self.assertEqual(store.quote(c, [], "pickup")["ok"], False)

    def test_print_request(self):
        up = self.upload()
        r = self.checkout([self.line(up, width_mm=150, height_mm=100)])
        self.app.post(f"/api/orders/{r.json['order_no']}/pay", json={"token": r.json["token"], "success": True})
        self.assertEqual(self.app.post("/api/layout", json={}).status_code, 200)    # taken in, not printed

        # real printer: the request waits in the shared folder for the printer PC
        conf = self.dir / "config.toml"
        conf.write_text(conf.read_text(encoding="utf-8").replace('backend = "dryrun"', 'backend = "windows"'),
                        encoding="utf-8")
        r = self.app.post("/api/print-request", json={})
        self.assertIn("nächsten Lauf", r.json["message"])
        self.assertTrue((self.dir / "data" / "steuerung" / "jetzt_drucken.json").is_file())
        self.assertIsNotNone(self.app.get("/api/queue").json["print_request"])
        self.app.delete("/api/print-request")
        self.assertIsNone(self.app.get("/api/queue").json["print_request"])

        # test mode: prints right away
        conf.write_text(conf.read_text(encoding="utf-8").replace('backend = "windows"', 'backend = "dryrun"'),
                        encoding="utf-8")
        r = self.app.post("/api/print-request", json={})
        self.assertTrue(r.json["message"].startswith("Batch"), r.json)
        self.assertIsNone(self.app.get("/api/queue").json["print_request"])

    def test_icc_upload(self):
        from PIL import ImageCms
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        printer = bytearray(srgb)
        printer[12:16] = b"prtr"
        send = lambda data, name="canon.icc", paper="canon-pro-luster": self.app.post(  # noqa: E731
            f"/api/admin/papers/{paper}/icc", data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")
        self.assertIn("Druckerprofil", send(srgb).json["error"])           # a monitor profile
        self.assertIn("ICC-Profil", send(b"x" * 200).json["error"])
        self.assertIn(".icc", send(bytes(printer), name="profil.pdf").json["error"])
        self.assertEqual(send(bytes(printer), paper="gibts-nicht").status_code, 400)
        r = send(bytes(printer))
        self.assertEqual(r.status_code, 200, r.json)
        luster = next(p for p in r.json["papers"] if p["id"] == "canon-pro-luster")
        self.assertEqual(luster["icc"]["source"], "upload")
        self.assertTrue((self.dir / "data" / "profile" / "canon-pro-luster.icc").is_file())
        r = self.app.delete("/api/admin/papers/canon-pro-luster/icc")
        self.assertIsNone(next(p for p in r.json["papers"] if p["id"] == "canon-pro-luster")["icc"])

    def test_paper_properties(self):
        from autoprint.config import load
        base = "/api/admin/papers/canon-pro-luster"
        paper = lambda: next(p for p in self.app.get("/api/admin/papers").json["papers"] if p["id"] == "canon-pro-luster")  # noqa: E731
        put = lambda **values: self.app.put(f"{base}/media", json=values)  # noqa: E731
        send = lambda name, data=b"ZZZZ": self.app.post(  # noqa: E731
            f"{base}/media-file", data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data")
        self.assertEqual(paper()["media"], {"values": {}, "file": None, "summary": ""})
        self.assertEqual(self.app.get("/api/admin/papers").json["media"]["ext"], ".am1x")

        r = put(weight_gsm="260", thickness_mm="0,261", media_type="Canon Photo Paper Pro Luster", black_ink="PBK",
                cut="auto", core="3", drying_min="", note=" ok ", other="x")
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(paper()["media"]["values"], {
            "weight_gsm": 260, "thickness_mm": 0.261, "media_type": "Canon Photo Paper Pro Luster",
            "black_ink": "PBK", "cut": "auto", "core": "3", "note": "ok"})
        self.assertTrue(paper()["media"]["summary"].startswith("260 g/m² · 0.261 mm · "))
        for bad in ({"thickness_mm": "261"}, {"weight_gsm": "schwer"}, {"weight_gsm": "nan"}, {"cut": "laser"}):
            self.assertEqual(put(**bad).status_code, 400, bad)
        self.assertEqual(self.app.put(f"{base}/media", json=[1]).status_code, 400)
        self.assertEqual(self.app.put("/api/admin/papers/gibts-nicht/media", json={}).status_code, 400)
        self.assertEqual(paper()["media"]["values"]["weight_gsm"], 260)      # refused values change nothing

        self.assertEqual(self.app.get(f"{base}/media-file").status_code, 404)
        self.assertIn(".am1x", send("profil.icc").json["error"])
        self.assertIn("leer", send("x.am1x", b"").json["error"])
        self.assertTrue(send("HFA_CanPro1100_PK_FAPearl.am1x").json["media"]["file"]["foreign"])
        r = send("HFA_CanPro2600_PK_FAPearl.am1x")
        self.assertEqual((r.json["media"]["file"]["name"], r.json["media"]["file"]["foreign"]),
                         ("HFA_CanPro2600_PK_FAPearl.am1x", False))
        self.assertTrue((self.dir / "data" / "profile" / "canon-pro-luster.am1x").is_file())
        r = self.app.get(f"{base}/media-file")
        self.assertEqual(r.data, b"ZZZZ")
        self.assertIn("HFA_CanPro2600_PK_FAPearl.am1x", r.headers["Content-Disposition"])
        r.close()
        put(weight_gsm=250)                                                  # keeps the file, drops emptied values
        self.assertEqual(paper()["media"]["values"], {"weight_gsm": 250})
        self.assertIsNotNone(paper()["media"]["file"])
        self.assertIsNone(self.app.delete(f"{base}/media-file").json["media"]["file"])
        self.assertEqual(paper()["media"]["values"], {"weight_gsm": 250})

        path = self.dir / "data" / "steuerung" / "papiereigenschaften.json"
        path.write_text('{"canon-pro-luster": {"weight_gsm": "x"}}', encoding="utf-8")   # edited by hand
        self.assertEqual(load(self.dir / "config.toml").paper("canon-pro-luster").media, {})
        path.write_text("{kaputt", encoding="utf-8")
        self.assertEqual(paper()["media"]["values"], {})
        self.assertEqual(put(weight_gsm=250).status_code, 400)               # never overwrites a broken file

    def test_paper_catalogue(self):
        from autoprint import catalog, media
        from autoprint.config import ONLINE_PAPER_FIELDS, PAPER_ID, load
        for pid, e in catalog.papers().items():
            self.assertTrue(PAPER_ID.match(pid) and (not e["rolls_mm"] or PAPER_ID.match(f"{pid}-blatt")), pid)
            self.assertEqual(media.clean({k: e.get(k) for k in ("weight_gsm", "thickness_mm", "black_ink")})["weight_gsm"], e["weight_gsm"])
        cfg = load(self.dir / "config.toml")
        for pid, p in catalog.maker_files(cfg)["papers"].items():
            self.assertIn(pid, catalog.papers())
            self.assertIn(p.get("media_type", cfg.model.media.types[0]), cfg.model.media.types)
            self.assertIn(p.get("black_ink", "MBK"), media.CHOICES["black_ink"])
            self.assertTrue("PRO2600" in p["icc"] or "26_46_6600" in p["icc"], pid)
        url = "/api/admin/papers/catalog"
        entry = lambda pid: next(p for p in self.app.get(url).json["papers"] if p["id"] == pid)  # noqa: E731
        self.assertEqual((entry("hfa-photorag-308")["have"], entry("hfa-photorag-308")["fill"]), ([610], [610]))  # papers.toml
        self.assertEqual(entry("ilford-smooth-pearl")["widths"], [610, 432, 0])

        add = lambda *papers: self.app.post(url, json={"papers": list(papers)})  # noqa: E731
        for bad in ([], [{"id": "gibts-nicht"}], [{"id": "ilford-smooth-pearl", "roll_width_mm": 500}],
                    [{"id": "ilford-gloss"}, {"id": "ilford-gloss"}], [{"id": "ilford-gloss"}, "x"]):
            self.assertEqual(add(*bad).status_code, 400, bad)
        self.assertEqual(entry("ilford-gloss")["have"], [])                    # all or nothing
        r = add({"id": "ilford-smooth-pearl"}, {"id": "ilford-smooth-pearl", "roll_width_mm": "432"},
                {"id": "ilford-premium-duo-matt"}, {"id": "hfa-photorag-308"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(r.json["ids"], ["ilford-smooth-pearl", "ilford-smooth-pearl-432", "ilford-premium-duo-matt", "hfa-photorag-308"])
        papers = {p["id"]: p for p in r.json["papers"]}
        self.assertEqual([(papers[i]["roll_width_mm"], papers[i]["use"]) for i in r.json["ids"][:3]],
                         [(610, "intern"), (432, "intern"), (0, "intern")])
        self.assertEqual(papers["ilford-smooth-pearl"]["media"]["values"], {"weight_gsm": 310, "thickness_mm": 0.31, "black_ink": "PBK", "media_type": "Canon Photo Paper Pro Platinum"})
        self.assertEqual(papers["hfa-photorag-308"]["media"]["values"]["media_type"], "Heavyweight Fine Art Paper")
        saved = json.loads((self.dir / "data" / "steuerung" / "papiere.json").read_text(encoding="utf-8"))
        self.assertNotIn("hfa-photorag-308", saved)                            # stays in papers.toml
        self.assertLessEqual(set(saved["ilford-smooth-pearl"]), set(ONLINE_PAPER_FIELDS))

        stock = lambda **body: self.app.post("/api/admin/stock", json=body)  # noqa: E731
        r = stock(kind="buy_roll", paper="ilford-smooth-pearl-432", m=27, chf=90, count=1, start=True)
        self.assertEqual(r.status_code, 200, r.json)
        row = next(p for p in r.json["stock"]["papers"] if p["paper"] == "ilford-smooth-pearl-432")
        self.assertEqual(row["roll"]["remaining_mm"], 27000)
        self.assertEqual(stock(kind="buy_sheets", paper="ilford-premium-duo-matt", format="a4", count=50, chf=40, pack=25).status_code, 200)
        packs = lambda pid: next(p for p in self.app.get("/api/admin/stock").json["stock"]["papers"] if p["paper"] == pid)["packs"]  # noqa: E731
        self.assertEqual(packs("ilford-premium-duo-matt"), {"maker": {}, "own": {"a4": 25}})        # remembered from the purchase
        self.assertEqual(packs("hfa-photorag-308")["maker"], {"a4": 25, "a3": 25, "a3plus": 25, "a2": 25})
        self.assertEqual((catalog.packs("hfa-photorag-500-blatt"), catalog.packs("ilford-smooth-pearl-432")), ({"a2": 20, "610x762": 25}, {}))
        self.assertEqual(stock(kind="buy_sheets", paper="hfa-photorag-308", format="a4", count=50, chf=40, pack="viele").status_code, 400)
        self.assertEqual(self.app.put("/api/admin/papers/hfa-photorag-308/media", json={"weight_gsm": 300}).status_code, 200)
        add({"id": "hfa-photorag-308"})
        self.assertEqual(load(self.dir / "config.toml").paper("hfa-photorag-308").media["weight_gsm"], 300)   # own values stay

    def test_catalogue_brings_the_makers_profile(self):
        from autoprint import catalog
        from autoprint.config import load
        cfg = load(self.dir / "config.toml")
        lib, profiles = catalog.library(cfg), cfg.paths.profiles
        maker = catalog.maker_files(cfg)["papers"]["ilford-gloss"]
        lib.mkdir(parents=True)
        url = "/api/admin/papers/catalog"
        add = lambda pid, w=610: self.app.post(url, json={"papers": [{"id": pid, "roll_width_mm": w}]})  # noqa: E731
        entry = lambda: next(p for p in self.app.get(url).json["papers"] if p["id"] == "ilford-gloss")  # noqa: E731
        self.assertEqual(add("ilford-gloss").status_code, 200)                 # library empty: works without
        self.assertEqual((entry()["icc"], entry()["fill"]), (False, []))
        (lib / maker["icc"]).write_bytes(b"kaputt")
        self.assertEqual(add("ilford-gloss").status_code, 400)                 # a broken profile is never installed
        self.assertFalse((profiles / "ilford-gloss.icc").exists())
        from PIL import ImageCms
        good = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        good[12:16] = b"prtr"
        good = bytes(good)
        (lib / maker["icc"]).write_bytes(good)
        (lib / maker["media_file"]).write_bytes(b"am1x")
        self.assertEqual((entry()["icc"], entry()["fill"]), (True, [610]))     # can be completed afterwards
        self.assertEqual(add("ilford-gloss").status_code, 200)
        paper = load(self.dir / "config.toml").paper("ilford-gloss")
        self.assertEqual((Path(paper.icc).read_bytes(), paper.media["file"]), (good, maker["media_file"]))
        self.assertEqual(entry()["fill"], [])
        (profiles / "ilford-gloss.icc").write_bytes(good + b"eigenes")         # an own profile stays
        add("ilford-gloss")
        self.assertEqual((profiles / "ilford-gloss.icc").read_bytes(), good + b"eigenes")

    def test_prices_for_any_size(self):
        from autoprint.config import load
        from shop import store
        pid = "canon-pro-luster"
        post = lambda prices, **kw: self.app.post("/api/admin/prices", json={"paper": pid, "prices": prices, **kw})  # noqa: E731
        price = lambda w, h: store.price_cents(store.settings(load(self.dir / "config.toml"))["prices"][pid], w, h, 0.5)  # noqa: E731
        new = [[150, 100, 1.3], [200, 300, 5], [400, 600, "25.80"], [500, 700, ""]]
        r = post(new, preview=True).json                                  # only calculated
        row = next(x for x in r["rows"] if (x["w"], x["h"]) == (300, 400))
        self.assertEqual((row["list_cents"], row["sale_cents"], row["own_chf"]), (1200, 1295, None))
        self.assertEqual(price(400, 600), 1550)
        self.assertEqual(post(new).status_code, 200)
        self.assertEqual([price(100, 150), price(600, 400), price(400, 300)], [130, 2580, 1200])   # own prices are not rounded
        self.assertEqual(price(500, 700), 3750)                           # beyond the largest: by area
        papers = [{k: v for k, v in p.items() if k != "prices"} for p in self.app.get("/api/admin/papers").json["papers"]]
        self.assertEqual(self.app.post("/api/admin/papers", json={"papers": papers}).status_code, 200)
        self.assertEqual(price(400, 600), 2580)                           # saving the papers keeps the prices
        for bad in ([], [[100, 150, 0]], [["x", 1, 2]], [[100, 150, 1], [150, 100, 2]], [[200, 300, 5], [150, 400, 6]], "x",
                    [[100, 150, float("nan")]], [[1, 2]]):
            self.assertEqual(post(bad).status_code, 400, bad)
        self.assertEqual(price(400, 600), 2580)

    def test_sheet_paper_in_the_shop(self):
        """A paper without roll: orderable in the sizes a stocked sheet holds, printed at the station."""
        from autoprint import db, manual, stock
        from autoprint.config import load
        pid = self.app.post("/api/admin/papers/new", json={"name": "Baryta Blatt", "kind": "sheet"}).json["id"]
        papers = self.app.get("/api/admin/papers").json["papers"]
        for p in papers:
            if p["id"] == pid:
                p.update(use="shop", prices=[[100, 150, 9]])
        r = self.app.post("/api/admin/papers", json={"papers": papers})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertNotIn(pid, [p["id"] for p in self.app.get("/api/config").json["papers"]])   # no sheets in stock
        self.app.post("/api/admin/stock", json={"kind": "sheet_counts", "paper": pid,
                                                "counts": {"a4": {"count": 5}, "8x10": {"count": 3}}})
        conf = self.app.get("/api/config").json
        baryta = next(p for p in conf["papers"] if p["id"] == pid)
        offered = [conf["sizes"][n] for n in baryta["sizes"]]
        self.assertIn([150.0, 200.0], offered)
        self.assertNotIn([100.0, 150.0], offered)                       # below the smallest sheet (15×20)
        self.assertNotIn([300.0, 400.0], offered)                       # no A3+ or bigger in stock
        up = self.upload()
        q = self.app.post("/api/quote", json={"lines": [self.line(up, paper=pid, width_mm=400, height_mm=300)]}).json
        self.assertIn("kein passendes Blatt", q["lines"][0]["error"])
        q = self.app.post("/api/quote", json={"lines": [self.line(up, paper=pid, width_mm=150, height_mm=100)]}).json
        self.assertIn("erst ab 15 × 20 cm", q["lines"][0]["error"])
        r = self.checkout([self.line(up, paper=pid, width_mm=200, height_mm=150, copies=2)])
        self.assertEqual(r.status_code, 200, r.json)
        order_no, token = r.json["order_no"], r.json["token"]
        self.app.post(f"/api/orders/{order_no}/pay", json={"token": token, "success": True})
        self.app.post("/api/run", json={"force": True})                  # a print run does not print them

        cfg = load(self.dir / "config.toml")
        conn = db.connect(cfg.paths.db)
        try:
            self.assertEqual({r[0] for r in conn.execute("SELECT status FROM items")}, {"station"})
            view = self.app.get(f"/api/orders/{order_no}?token={token}").json
            self.assertIn("Einzelblatt", view["lines"][0]["state_text"])
            waiting = manual.station_view(cfg, conn)["waiting"]
            self.assertEqual([(e["source"], e["page"]["name"], e["count"]) for e in waiting], [("shop", "20×25 cm (8×10″)", 1), ("shop", "20×25 cm (8×10″)", 1)])
            self.assertEqual(manual.take_shop_sheets(cfg, conn), 2)          # unchanged: the same sheets stay
            self.assertEqual([e["id"] for e in manual.station_view(cfg, conn)["waiting"]], [e["id"] for e in waiting])
            self.assertTrue(manual.shop_thumb(cfg, conn, waiting[0]["prints"][0]["photo"]).is_file())
            manual.confirm(cfg, conn, waiting[0]["id"])
            self.assertIn("1 Bogen gedruckt", manual.print_entry(cfg, conn, waiting[0]["id"]))
            self.assertEqual(sorted(r[0] for r in conn.execute("SELECT status FROM items")), ["printed", "station"])
            row = conn.execute("SELECT * FROM items WHERE status='printed'").fetchone()
            batch = conn.execute("SELECT medium FROM batches WHERE batch_id=?", (row["batch_id"],)).fetchone()
            self.assertEqual(batch["medium"], "sheet:8x10")
            counts = {x["format"]: x["count"] for x in next(p for p in stock.overview(cfg, conn)["papers"]
                                                             if p["paper"] == pid)["sheets"]}
            self.assertEqual(counts, {"a4": 5, "8x10": 2})
            manual.station_action(cfg, conn, manual.station_view(cfg, conn)["waiting"][0]["id"], "cancel")
            self.assertEqual(sorted(r[0] for r in conn.execute("SELECT status FROM items")), ["held", "printed"])
            self.assertEqual(manual.station_view(cfg, conn)["waiting"], [])
        finally:
            conn.close()

    def test_paper_book_with_income(self):
        from autoprint import costs, db, stock
        from autoprint.config import load
        from shop import costs as shop_costs, store
        c = load(self.dir / "config.toml")
        conn, sconn = db.connect(c.paths.db), store.connect(c)
        lot = costs.add(conn, "sheet", "canon-pro-luster", "a4", 10, 1000, "open", {"supplier": "=1+1"})
        conn.execute("INSERT INTO batches(batch_id, paper_id, status, created_at, medium, lot_id, paper_cents, ink_cents)"
                     " VALUES('b', 'canon-pro-luster', 'sent', '2026-12-05T10:00:00+00:00', 'sheet:a4', ?, 100, 20)", (lot,))
        conn.execute("UPDATE purchases SET remaining = 9")
        for iid, order, first in (("FK-1-1-k1", "FK-1", None), ("FK-1-1-k2", "FK-1", None), ("FK-1-1-k1-n1", "FK-1", "FK-1-1-k1"), ("e-1", "manuell-x", None)):
            conn.execute("INSERT INTO items(item_id, order_id, paper_id, status, image_path, width_mm, height_mm, created_at, ingested_at, batch_id, reprint_of)"
                         " VALUES(?,?,'canon-pro-luster','printed','x',100,150,'x','x','b',?)", (iid, order, first))
        # 2 prints of 10.81 with 20 % off, VAT 8.1 %: 8.00 net each
        sconn.execute("INSERT INTO orders(order_no, token, status, email, customer, shipping_id, subtotal_cents, shipping_cents, total_cents, vat_cents,"
                      " payment, created_at, paid_at, discount_cents) VALUES('FK-1','t','paid','a@b.ch','{}','x',2162,0,1730,130,'x','x','2026-12-01T10:00:00+00:00',432)")
        sconn.execute("INSERT INTO order_lines VALUES('FK-1', 1, 'u', '{}', 2, 1081)")
        sconn.commit()
        get = lambda: self.app.get("/api/admin/costs").json["book"]                                # noqa: E731
        r = get()["lots"][0]
        self.assertEqual((round(r["income_cents"]), r["income_open"], round(r["profit_cents"])), (1600, 1, 1600 - 100 - 20))
        o = get()["others"][0]
        self.assertEqual((o["order_id"], o["prints"], round(o["cost_cents"]), o["gross_cents"]), ("manuell-x", 1, 30, None))
        self.assertEqual(self.app.post("/api/admin/income", json={"order_id": "FK-1", "chf": 5}).status_code, 400)
        self.assertEqual(self.app.post("/api/admin/income", json={"order_id": "manuell-x", "chf": "x"}).status_code, 400)
        self.assertEqual(self.app.post("/api/admin/income", json={"order_id": "manuell-x", "chf": "10.81"}).status_code, 200)
        r = get()["lots"][0]
        self.assertEqual((round(r["income_cents"]), r["income_open"]), (2600, 0))
        m = self.app.get("/api/admin/print-book").json["months"][0]
        self.assertEqual((round(m["income"]["net_cents"]), round(m["other_income_cents"]), m["other_open"]), (1600, 1000, 0))
        text = self.app.get("/api/admin/paper-book.csv").get_data(as_text=True)
        self.assertIn(";'=1+1;", text)
        self.assertEqual({len(x) for x in shop_costs.book_rows(get()["lots"])}, {len(shop_costs.BOOK_HEAD)})
        self.app.post("/api/admin/income", json={"order_id": "manuell-x", "chf": ""})
        self.assertIsNone(get()["others"][0]["gross_cents"])
        self.assertIsNotNone(stock.overview(c, conn))
        conn.close()
        sconn.close()

    def test_choose_the_printer(self):
        from autoprint import db, planner
        from autoprint.config import load
        folder = self.dir / "printers" / "test-a3"
        folder.mkdir(parents=True)
        toml = ('[printer]\nname = "Testdrucker"\nroll_width_max_mm = 330\n[layout]\nside_margin_mm = 3\n'
                '[ink]\nml_a4 = 2\ntanks = [{ ml = 100, chf = 90 }]\n')
        (folder / "printer.toml").write_text(toml, encoding="utf-8")
        (folder / "papers.toml").write_text('[papers.matt]\nname = "Matt"\nroll_width_mm = 330\n', encoding="utf-8")
        r = self.app.get("/api/admin/printer").json
        self.assertEqual((r["model"], [m["id"] for m in r["models"]]), ("canon-pro-2600", ["canon-pro-2600", "test-a3"]))
        self.assertEqual(self.app.post("/api/admin/printer", json={"model": "../x"}).status_code, 400)
        before = self.app.get("/api/admin/papers").json["papers"]
        self.assertEqual(self.app.post("/api/admin/papers", json={"papers": before}).status_code, 200)
        c = load(self.dir / "config.toml")
        conn = db.connect(c.paths.db)
        db.set_meta(conn, "loaded_paper", "canon-pro-luster")
        conn.execute("INSERT INTO items(item_id, order_id, paper_id, status, image_path, width_mm, height_mm, created_at, ingested_at)"
                     " VALUES('x', 'x', 'canon-pro-luster', 'queued', 'x.jpg', 100, 100, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
        r = self.app.post("/api/admin/printer", json={"model": "test-a3"})        # its paper is missing there
        self.assertEqual(r.status_code, 409, r.json)
        conn.execute("DELETE FROM items")
        r = self.app.post("/api/admin/printer", json={"model": "test-a3"})
        self.assertEqual((r.status_code, r.json["model"]), (200, "test-a3"))
        c = load(self.dir / "config.toml")                                        # the printer PC reads the same
        self.assertEqual((c.layout.side_margin_mm, list(c.papers), planner.loaded_paper(c, conn)), (3, ["matt"], "matt"))
        conn.close()
        ink = self.app.get("/api/admin/stock").json["stock"]["costs"]["ink"]
        self.assertEqual((ink["ml_a4"], ink["cents_ml"]), (2, 90))
        (folder / "printer.toml").write_text(toml.replace("ml_a4 = 2", "ml_a4 = 999"), encoding="utf-8")
        self.assertEqual(load(self.dir / "config.toml").model.id, "canon-pro-2600")   # broken: back to config.toml
        r = self.app.get("/api/admin/printer").json
        self.assertIn("[ink]", r["models"][1]["problem"])
        self.assertEqual(self.app.post("/api/admin/printer", json={"model": "canon-pro-2600"}).status_code, 200)
        self.assertFalse((c.paths.control / "drucker.json").exists())
        self.assertEqual([p["prices"] for p in self.app.get("/api/admin/papers").json["papers"]], [p["prices"] for p in before])

    def test_print_settings(self):
        s = self.app.get("/api/admin/print-settings").json
        self.assertEqual(s["values"]["print_interval_days"], 7)
        r = self.app.post("/api/admin/print-settings", json={"print_interval_days": 3, "maintenance": False,
                                                            "check_times": "8:30"})
        self.assertEqual(r.status_code, 200, r.json)
        v = r.json["values"]
        self.assertEqual((v["print_interval_days"], v["maintenance"], v["check_times"]), (3, False, ["08:30"]))
        self.assertEqual(r.json["defaults"]["print_interval_days"], 7)
        bad = self.app.post("/api/admin/print-settings", json={"print_interval_days": 99})
        self.assertIn("Druckintervall", bad.json["error"])
        r = self.app.post("/api/admin/print-settings", json={"gutter_mm": 5})
        self.assertEqual((r.json["values"]["gutter_mm"], r.json["defaults"]["gutter_mm"]), (5, 8))
        bad = self.app.post("/api/admin/print-settings", json={"gutter_mm": 1})
        self.assertIn("Zwischenraum", bad.json["error"])

    def test_admin_papers(self):
        r = self.app.get("/api/admin/papers").json
        self.assertEqual(r["papers"][0]["prices"][:2], [[100, 150, 1], [210, 297, 4]])
        self.assertEqual(len(r["papers"][0]["sale_cents"]), len(r["sizes"]))
        papers = r["papers"]
        rag = next(p for p in papers if p["id"] == "hfa-photorag-308")
        rag.update(use="intern")
        luster = next(p for p in papers if p["id"] == "canon-pro-luster")
        luster.update(name="Photo Paper Luster", prices=[[100, 150, 2], *luster["prices"][1:]])
        r = self.app.post("/api/admin/papers", json={"papers": papers})
        self.assertEqual(r.status_code, 200, r.json)
        conf = self.app.get("/api/config").json
        self.assertEqual([p["id"] for p in conf["papers"]], ["canon-pro-luster"])
        self.assertEqual(conf["papers"][0]["name"], "Photo Paper Luster")
        self.assertEqual(conf["papers"][0]["prices"][0], 215)           # 10x15 = the changed price plus VAT

        up = self.upload()
        q = self.app.post("/api/quote", json={"lines": [self.line(up, paper="hfa-photorag-308")]}).json
        self.assertIn("nicht erhältlich", q["lines"][0]["error"])

        self.assertEqual(self.app.get("/api/admin/papers").json["papers"][1]["use"], "intern")
        luster.update(use="off")
        self.assertIn("Mindestens ein Papier", self.app.post("/api/admin/papers", json={"papers": papers}).json["error"])
        luster.update(use="shop", prices=[[297, 420, ""]])
        self.assertIn("noch keine Preise", self.app.post("/api/admin/papers", json={"papers": papers}).json["error"])
        bad = [{"id": "gibts-nicht", "use": "shop"}]
        self.assertIn("Papier hinzufügen", self.app.post("/api/admin/papers", json={"papers": bad}).json["error"])

        # a new paper, added in the admin: only sheets, so only internal
        r = self.app.post("/api/admin/papers/new", json={"name": "Baryta Blatt", "kind": "sheet"})
        self.assertEqual(r.status_code, 200, r.json)
        new = next(p for p in r.json["papers"] if p["id"] == r.json["id"])
        self.assertEqual((new["id"], new["use"], new["roll"], new["source"]), ("baryta-blatt", "intern", False, "online"))
        self.assertEqual(self.app.post("/api/admin/papers", json={"papers": [{**new, "use": "shop"}]}).status_code, 400)  # no prices
        self.assertEqual(self.app.post("/api/admin/papers/new", json={"name": "Breit", "roll_width_mm": 5000}).status_code, 400)
        self.assertEqual(self.app.post("/api/admin/papers/new", json={"name": "Baryta Blatt", "kind": "sheet"}).json["id"],
                         "baryta-blatt-2")
        r = self.app.put("/api/admin/papers/baryta-blatt/details", json={"name": "Baryta Rolle", "roll_width_mm": 432,
                                                                        "windows_queue": "PRO-2600 Baryta"})
        self.assertEqual(r.status_code, 200, r.json)
        new = next(p for p in r.json["papers"] if p["id"] == "baryta-blatt")
        self.assertEqual((new["name"], new["roll_width_mm"], new["queues"]["windows_queue"]), ("Baryta Rolle", 432, "PRO-2600 Baryta"))
        self.assertEqual(self.app.put("/api/admin/papers/canon-pro-luster/details", json={"name": "x"}).status_code, 400)
        self.assertNotIn("baryta-blatt-2", [p["id"] for p in self.app.get("/api/queue").json["papers"]])
        self.assertEqual(self.app.post("/api/loaded-paper", json={"paper": "baryta-blatt-2"}).status_code, 400)

    def photo_file(self, size=(1800, 1200)):
        buf = io.BytesIO()
        Image.new("RGB", size, (30, 90, 160)).save(buf, "JPEG")
        buf.seek(0)
        return buf

    def test_events_online(self):
        from autoprint import db, manual
        papers = self.app.get("/api/admin/papers").json["papers"]
        next(p for p in papers if p["id"] == "hfa-photorag-308").update(use="intern")
        self.assertEqual(self.app.post("/api/admin/papers", json={"papers": papers}).status_code, 200)
        v = self.app.post("/api/admin/events", json={"name": "Sommerfest"}).json
        job = v["job"]["id"]
        self.assertEqual({p["id"] for p in v["papers"]}, {"canon-pro-luster", "hfa-photorag-308"})  # intern ones too
        r = self.app.post(f"/api/admin/events/{job}/photos", content_type="multipart/form-data", data={
            "file": [(self.photo_file(), "a.jpg"), (self.photo_file(), "b.jpg")],
            "kind": "roll", "w": "100", "h": "150", "paper": "hfa-photorag-308", "copies": "2"})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual((len(r.json["job"]["photos"]), len(r.json["pool"])), (2, 2))
        pid = r.json["job"]["photos"][0]["id"]
        self.assertEqual(self.get_status(f"/admin-event-thumb/{job}/{pid}"), 200)
        r = self.app.post(f"/api/admin/events/{job}/plan", json={"photo": pid, "kind": "sheet", "w": 100, "h": 150,
                                                                 "format": "a4", "paper": "canon-pro-luster"})
        self.assertEqual(len(r.json["job"]["sheets"]), 1)
        stale = r.json["job"]["layout_rev"] - 1
        r = self.app.put(f"/api/admin/events/{job}", json={"sheets": r.json["job"]["sheets"], "layout_rev": stale})
        self.assertEqual(r.status_code, 409)
        pool = self.app.get("/api/admin/pool").json["pool"]
        self.assertEqual([(p["paper"], p["prints"]) for p in pool], [("hfa-photorag-308", 4)])
        r = self.app.post("/api/admin/pool/hfa-photorag-308/release", json={})
        self.assertEqual(r.status_code, 200, r.json)
        sheet = self.app.get(f"/api/admin/events/{job}").json["job"]["sheets"][0]["id"]
        r = self.app.post(f"/api/admin/events/{job}/release", json={"sheets": [sheet]})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual({x["status"] for x in r.json["releases"]}, {"unterwegs"})
        conn = db.connect(self.cfg.paths.db)
        try:
            waiting = manual.station_view(self.cfg, conn)["waiting"]
        finally:
            conn.close()
        self.assertEqual(sorted(e["kind"] for e in waiting), ["roll", "sheet"])
        self.assertEqual({x["status"] for x in self.app.get(f"/api/admin/events/{job}").json["releases"]}, {"wartet"})
        r = self.app.post(f"/api/admin/events/{job}/preview", json={"sheet": sheet})
        self.assertEqual(self.get_status(r.json["pdf_url"]), 200)

        # stock: in test mode the change happens at once
        r = self.app.post("/api/admin/stock", json={"kind": "sheets", "paper": "canon-pro-luster", "format": "a4",
                                                    "count": 25})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(r.json["stock"]["papers"][0]["sheets"][0]["count"], 25)
        self.assertEqual(self.app.post("/api/admin/stock", json={"kind": "roll", "paper": "x", "m": 1}).status_code, 400)

        # guests
        code = self.app.post(f"/api/admin/events/{job}/submit", json={"open": True}).json["job"]["submit"]["code"]
        self.assertEqual(self.get_status(f"/e/{code}"), 200)
        info = self.app.get(f"/api/einreichen/{code}").json
        self.assertIn("hfa-photorag-308", [p["id"] for p in info["papers"]])
        sub = self.app.post(f"/api/einreichen/{code}", json={"name": "Lea"}).json["id"]
        w, h = info["sizes"][0]
        item = {"paper": "canon-pro-luster", "width_mm": w, "height_mm": h, "copies": 2, "fit": "fill",
                "crop": {"x": 0, "y": 0.1, "w": 1, "h": 0.8}, "border_mm": 0}
        r = self.app.post(f"/api/einreichen/{code}/{sub}/photos", content_type="multipart/form-data",
                          data={"file": (self.photo_file(), "lea.jpg"), "item": json.dumps(item)})
        self.assertEqual(r.status_code, 200, r.json)
        view = self.app.get(f"/api/admin/events/{job}").json                       # on the roll by itself
        self.assertEqual((view["inbox"], [p["copies"] for p in view["pool"] if p["state"] == "pool"]), ([], [2]))
        self.assertEqual(self.app.get("/api/admin/pool").json["pool"][0]["prints"], 2)
        # a paper that is off for the event: asked for, printed after a yes
        self.app.post(f"/api/admin/events/{job}/submit", json={"papers": ["canon-pro-luster"]})
        r = self.app.post(f"/api/einreichen/{code}/{sub}/photos", content_type="multipart/form-data",
                          data={"file": (self.photo_file(), "lea2.jpg"), "item": json.dumps({**item, "paper": "hfa-photorag-308"})})
        self.assertEqual(r.status_code, 200, r.json)
        box = self.app.get(f"/api/admin/events/{job}").json["inbox"]
        self.assertEqual([x["ask"] for x in box], ["open"])
        self.assertEqual(self.app.get("/api/admin/events").json["jobs"][0]["waiting"], 1)
        view = self.app.post(f"/api/admin/events/{job}/answer", json={"photo": box[0]["photo"], "yes": True}).json
        self.assertEqual(view["inbox"], [])
        self.assertIn("hfa-photorag-308", [p["paper"] for p in view["pool"]])
        self.assertEqual(self.app.get(f"/api/einreichen/{code}/{sub}").json["requests"][0]["answer"], "yes")
        self.app.post(f"/api/admin/events/{job}/submit", json={"open": False})
        self.assertEqual(self.app.get(f"/api/einreichen/{code}").status_code, 400)

    def test_event_prices_and_settlement(self):
        from autoprint import costs, db, manual
        from autoprint.config import load
        from shop import accounts, costs as shop_costs, store
        c = load(self.dir / "config.toml")
        conn, sconn = db.connect(c.paths.db), store.connect(c)
        self.app.post("/api/admin/stock", json={"kind": "roll_price", "paper": "canon-pro-luster", "m": 100, "chf": 500})
        job = self.app.post("/api/admin/events", json={"name": "Markt"}).json["job"]["id"]
        url = f"/api/admin/events/{job}"
        code = self.app.post(f"{url}/submit", json={"open": True}).json["job"]["submit"]["code"]
        paper, w, h = "canon-pro-luster", 200, 300
        item = {"paper": paper, "width_mm": w, "height_mm": h, "copies": 2, "fit": "fill", "crop": {"x": 0, "y": 0, "w": 1, "h": 1}, "border_mm": 0}

        def price():
            return self.app.post(f"/api/einreichen/{code}/prices", json={"items": [{"paper": paper, "w": w, "h": h}]}).json["prices"][0]

        def hand_in(sub, **kw):
            return self.app.post(f"/api/einreichen/{code}/{sub}/photos", content_type="multipart/form-data",
                                 data={"file": (self.photo_file(), "a.jpg"), "item": json.dumps({**item, **kw})})

        def guest(name):
            return self.app.post(f"/api/einreichen/{code}", json={"name": name}).json["id"]
        money = lambda: self.app.get(url).json["money"]                                            # noqa: E731
        self.assertEqual((price(), money()["net_cents"]), (0, None))                               # nothing decided: free
        self.app.post(f"{url}/submit", json={"pay": True, "margin": 0})
        unit = store.stock_overview(c)["costs"]
        cost = costs.print_cost(c, unit, paper, w, h)["cents"]
        self.assertEqual(price(), store.gross_cents(c, cost))
        self.app.post(f"{url}/submit", json={"margin": 100})
        full = price()
        self.assertEqual(full, store.unit_cents(c, paper, w, h))
        self.app.post(f"{url}/submit", json={"margin": 50})
        half = price()
        self.assertTrue(store.gross_cents(c, cost) < half < full)
        self.assertEqual(self.app.post(f"{url}/submit", json={"margin": 101}).status_code, 400)
        # never below what it costs
        dear = {"papers": {paper: {"roll_cents_mm": 1000, "fill": {"value": 0.7}, "sheets": {}}}, "ink": unit["ink"]}
        top = shop_costs.event_price(c, {"submit": {"pay": True, "margin": 100}}, dear, paper, w, h)
        self.assertEqual(top, store.gross_cents(c, costs.print_cost(c, dear, paper, w, h)["cents"]))
        info = self.app.get(f"/api/einreichen/{code}")
        self.assertEqual((info.json["pay"], info.json["member"]), (True, None))
        self.assertNotIn("cost", info.get_data(as_text=True).lower())                              # guests see prices only

        lea = guest("Lea")
        self.assertIn("Preis", hand_in(lea, price_cents=1).json["error"])
        self.assertEqual(hand_in(lea, price_cents=half).status_code, 200)
        self.app.post(f"{url}/submit", json={"margin": 100})                                       # agreed prices stay
        # a community member who logs in prints for free, without using the monthly allowance
        accounts.create(sconn, "mia@example.org", "Mia", "passwort-1", "community")
        accounts.create(sconn, "tom@example.org", "Tom", "passwort-1")
        self.app.post("/api/account/login", json={"email": "tom@example.org", "password": "passwort-1"})
        self.assertEqual((price(), self.app.get(f"/api/einreichen/{code}").json["member"]), (full, None))
        self.app.post("/api/account/login", json={"email": "mia@example.org", "password": "passwort-1"})
        self.assertEqual((price(), self.app.get(f"/api/einreichen/{code}").json["member"]), (0, {"name": "Mia"}))
        mia = guest("Mia")
        self.app.post("/api/account/logout")
        self.assertEqual(hand_in(mia, price_cents=0).status_code, 200)
        self.assertEqual(sconn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

        m = money()
        self.assertEqual([(g["name"], g["member"], g["due_cents"], g["open_cents"]) for g in m["guests"]],
                         [("Lea", False, 2 * half, 2 * half), ("Mia", True, 0, 0)])
        self.assertEqual((m["planned_prints"], m["net_cents"], round(m["planned_cents"])), (4, 0, round(4 * cost)))
        m = self.app.post(f"{url}/submissions/{lea}/paid", json={"paid": True}).json["money"]
        self.assertEqual((m["guest_cents"], m["open_cents"]), (2 * half, 0))
        self.assertEqual(self.app.delete(f"{url}/submissions/{lea}").status_code, 400)             # paid: not deleted by mistake
        m = self.app.post(f"{url}/money", json={"chf": 10, "expense": 5}).json["money"]
        net = (2 * half + 1000) * 100 / 108.1
        self.assertAlmostEqual(m["result_cents"], net - 500, places=3)
        self.assertEqual(self.app.post(f"{url}/money", json={"expense": "x"}).status_code, 400)
        # printed: paper and ink are taken from the batch
        conn.execute("INSERT INTO batches(batch_id, paper_id, status, created_at, medium, paper_cents, ink_cents) VALUES('b', ?, 'sent', '2026-12-05T10:00:00+00:00', 'roll', 100, 20)", (paper,))
        conn.execute("INSERT INTO items(item_id, order_id, paper_id, status, image_path, width_mm, height_mm, created_at, ingested_at, batch_id)"
                     " VALUES('e', ?, ?, 'printed', 'x', 200, 300, 'x', 'x', 'b')", (f"manuell-{job}", paper))
        m = money()
        self.assertEqual((m["paper_cents"], m["ink_cents"], m["prints"]), (100, 20, 1))
        self.assertAlmostEqual(m["result_cents"], net - 500 - 120, places=3)
        shutil.rmtree(c.paths.manual / job)                                                        # the event is gone, its money is not
        o = self.app.get("/api/admin/costs").json["book"]["others"][0]
        self.assertEqual((o["name"], o["guest_cents"], o["hand_cents"], o["expense_cents"]), ("Markt", 2 * half, 1000, 500))
        self.assertAlmostEqual(o["profit_cents"], net - 620, places=3)
        conn.close()
        sconn.close()

    def test_admin_login(self):
        os.environ["OPENPRINT_ADMIN_PASSWORD"] = "geheim-12345"
        try:
            import shop.app
            app = importlib.reload(shop.app).app.test_client()
            self.assertEqual(app.get("/api/admin/papers").status_code, 401)
            self.assertEqual(app.get("/api/queue").status_code, 401)
            self.assertEqual(app.get("/admin").status_code, 302)
            self.assertEqual(app.get("/api/config").status_code, 200)
            r = app.get("/admin/login")
            self.assertEqual(r.status_code, 200)
            r.close()
            self.assertEqual(app.post("/api/admin/login", json={"password": "falsch"}).status_code, 401)
            self.assertEqual(app.post("/api/admin/login", json={"password": "geheim-12345"}).status_code, 200)
            self.assertEqual(app.get("/api/admin/papers").status_code, 200)
            app.post("/api/admin/logout")
            self.assertEqual(app.get("/api/admin/papers").status_code, 401)
        finally:
            os.environ.pop("OPENPRINT_ADMIN_PASSWORD", None)


if __name__ == "__main__":
    unittest.main()
