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
        price = lambda paper, w, h: store.unit_cents(c, paper, w, h)  # noqa: E731
        self.assertEqual(price("canon-pro-luster", 100, 150), 100)       # price points stay exact
        self.assertEqual(price("canon-pro-luster", 297, 210), 400)       # A4 landscape
        self.assertEqual(price("hfa-photorag-308", 420, 594), 4950)      # A2
        self.assertEqual(price("hfa-photorag-308", 594, 841), 6850)      # A1
        self.assertEqual(price("hfa-photorag-308", 90, 130), 350)        # below the smallest: its price
        self.assertEqual(price("hfa-photorag-308", 594, 1682), 13700)    # twice A1: twice the price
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

    def test_sheet_paper_in_the_shop(self):
        """A paper without roll: orderable in the sizes a stocked sheet holds, printed at the station."""
        from autoprint import db, manual, stock
        from autoprint.config import load
        pid = self.app.post("/api/admin/papers/new", json={"name": "Baryta Blatt", "kind": "sheet"}).json["id"]
        papers = self.app.get("/api/admin/papers").json["papers"]
        for p in papers:
            if p["id"] == pid:
                p.update(use="shop", prices={k: 9 for k in p["prices"]})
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
        self.assertEqual([f["id"] for f in r["points"]], ["10x15", "a4", "a3", "a2", "a1"])
        self.assertEqual(len(r["papers"][0]["sale_cents"]), len(r["sizes"]))
        papers = r["papers"]
        rag = next(p for p in papers if p["id"] == "hfa-photorag-308")
        rag.update(use="intern")
        luster = next(p for p in papers if p["id"] == "canon-pro-luster")
        luster.update(name="Photo Paper Luster", prices={**luster["prices"], "10x15": 2})
        r = self.app.post("/api/admin/papers", json={"papers": papers})
        self.assertEqual(r.status_code, 200, r.json)
        conf = self.app.get("/api/config").json
        self.assertEqual([p["id"] for p in conf["papers"]], ["canon-pro-luster"])
        self.assertEqual(conf["papers"][0]["name"], "Photo Paper Luster")
        self.assertEqual(conf["papers"][0]["prices"][0], 200)           # 10x15 = the changed price point

        up = self.upload()
        q = self.app.post("/api/quote", json={"lines": [self.line(up, paper="hfa-photorag-308")]}).json
        self.assertIn("nicht erhältlich", q["lines"][0]["error"])

        self.assertEqual(self.app.get("/api/admin/papers").json["papers"][1]["use"], "intern")
        luster.update(use="off")
        self.assertIn("Mindestens ein Papier", self.app.post("/api/admin/papers", json={"papers": papers}).json["error"])
        luster.update(use="shop", prices={**luster["prices"], "a3": ""})
        self.assertIn("A3", self.app.post("/api/admin/papers", json={"papers": papers}).json["error"])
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
        box = self.app.get(f"/api/admin/events/{job}").json["inbox"]
        self.assertEqual(box[0]["default"], "roll")
        r = self.app.post(f"/api/admin/events/{job}/assign", json={"choices": {box[0]["photo"]: "roll"}})
        self.assertEqual(r.json["warnings"], [])
        self.assertEqual(r.json["inbox"], [])
        self.assertEqual(self.app.get("/api/admin/pool").json["pool"][0]["prints"], 2)
        self.app.post(f"/api/admin/events/{job}/submit", json={"open": False})
        self.assertEqual(self.app.get(f"/api/einreichen/{code}").status_code, 400)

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
