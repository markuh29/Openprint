"""Purchases, cost per print, limits per paper and presets for events."""
from __future__ import annotations

import unittest

from autoprint import config, costs, ingest, intake, limits, manual, runner, stats, stock
from tests.test_autoprint import PipelineTestBase

LUSTER, RAG = "canon-pro-luster", "hfa-photorag-308"


class CostTests(PipelineTestBase):
    def do(self, kind, **data):
        return stock.apply(self.cfg, self.conn, {"kind": kind, **data})

    def lots(self, kind="roll"):
        return [dict(r) for r in self.conn.execute("SELECT * FROM purchases WHERE kind=? ORDER BY id", (kind,))]

    def test_rolls_each_with_their_price(self):
        self.do("buy_roll", paper=LUSTER, mm=30_000, chf=120, count=2, supplier="Muster AG")
        self.assertEqual([x["state"] for x in self.lots()], ["spare", "spare"])
        a, b = (x["id"] for x in self.lots())
        self.do("start_roll", lot=a)
        self.assertEqual(stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"], 30_000)
        stock.use_roll(self.conn, LUSTER, 10_000, "x")
        self.do("start_roll", lot=b, keep_old=True)                    # the first goes back on the shelf
        self.assertEqual([(x["state"], x["remaining"]) for x in self.lots()], [("spare", 20_000), ("active", 30_000)])
        self.do("start_roll", lot=a)                                   # finished with 30 m left: waste
        self.assertEqual([(x["state"], x["remaining"], x["waste"]) for x in self.lots()],
                         [("active", 20_000, 0), ("used", 0, 30_000)])
        self.assertEqual(stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"], 20_000)
        with self.assertRaises(stock.StockError):
            self.do("start_roll", lot=b)
        with self.assertRaises(stock.StockError):                      # in use: only its price can change
            self.do("lot_remove", lot=a)
        self.do("lot_price", lot=a, chf=90)
        self.assertEqual(self.lots()[0]["price_cents"], 9000)
        with self.assertRaises(stock.StockError):                      # every new roll needs its price
            self.do("roll", paper=LUSTER, mm=30_000, new_roll=True)
        for bad in ("", "x", -1, None, float("nan")):
            with self.assertRaises(stock.StockError):
                self.do("buy_roll", paper=LUSTER, mm=30_000, chf=bad)

    def test_price_for_the_roll_already_in_use(self):
        stock.set_roll(self.cfg, self.conn, LUSTER, 12_000)
        with self.assertRaises(stock.StockError):
            self.do("roll_price", paper=LUSTER, mm=10_000, chf=100)     # shorter than its rest
        self.do("roll_price", paper=LUSTER, mm=30_000, chf=120)
        self.assertEqual(self.lots()[0]["remaining"], 12_000)
        self.assertAlmostEqual(costs.prices(self.cfg, self.conn)["papers"][LUSTER]["roll_cents_mm"], 0.4)

    def test_sheets_and_ink(self):
        self.do("buy_sheets", paper=RAG, format="a4", count=10, chf=20)
        self.do("buy_sheets", paper=RAG, format="a4", count=10, chf=40)
        self.do("buy_sheets", paper=RAG, format="custom", width_mm=500, height_mm=250, count=5, chf=30)
        sheets = {s["format"]: s["count"] for s in stock.overview(self.cfg, self.conn)["papers"][1]["sheets"]}
        self.assertEqual(sheets, {"a4": 20, "250x500": 5})
        unit = lambda: costs.prices(self.cfg, self.conn)["papers"][RAG]["sheets"]["a4"]  # noqa: E731
        self.assertAlmostEqual(unit(), 300)                            # 60 CHF for 20 sheets
        stock.use_sheets(self.conn, RAG, "a4", 10, "x")
        self.assertAlmostEqual(unit(), 400)                            # the cheap pack went first
        stock.set_sheets(self.cfg, self.conn, RAG, "a4", 4)            # counted: 6 are missing
        self.assertEqual([x["remaining"] for x in self.lots("sheet")], [0, 4, 5])
        self.do("lot_remove", lot=self.lots("sheet")[2]["id"])
        self.assertEqual({s["format"]: s["count"] for s in stock.overview(self.cfg, self.conn)["papers"][1]["sheets"]}["250x500"], 0)
        self.do("buy_ink", ml=700, chf=350, count=2)
        ink = costs.prices(self.cfg, self.conn)["ink"]
        self.assertEqual((ink["cents_ml"], ink["price_source"], ink["left_ml"]), (50, "bought", 1400))

    def test_roll_book(self):
        self.do("buy_roll", paper=LUSTER, mm=30_000, chf=120, supplier="=Muster", start=True)
        self.do("buy_roll", paper=LUSTER, mm=30_000, chf=150)
        self.add_order(w=210, h=297)
        self.assertIn("Batch", runner.run_once(self.cfg, self.conn))
        length = self.conn.execute("SELECT length_mm FROM batches").fetchone()[0]
        first, second = (x["id"] for x in self.lots())
        roll = lambda n: next(r for r in costs.paper_book(self.cfg, self.conn) if r["id"] == n)     # noqa: E731
        r = roll(first)
        self.assertEqual((r["prints"], r["used"], r["unexplained"], len(r["batches"])), (1, length, 0, 1))
        self.assertAlmostEqual(r["used_cents"], length * 0.4)
        with self.assertRaises(stock.StockError):                      # the rest is still too long for that
            self.do("lot_price", lot=first, chf=100, mm=25_000 + length)
        self.do("roll", paper=LUSTER, mm=20_000)
        self.do("lot_price", lot=first, chf=100, mm=25_000 + length)   # price and length were wrong
        r = roll(first)
        self.assertAlmostEqual(r["used_cents"] + r["left_cents"], 10_000)
        self.assertAlmostEqual(self.conn.execute("SELECT paper_cents FROM batches").fetchone()[0], length * 10_000 / (25_000 + length))
        self.assertEqual((r["supplier"], round(r["unexplained"])), ("=Muster", 5000))                # not named: kept
        self.assertIn("120.00 CHF", " ".join(h["reason"] for h in stock.overview(self.cfg, self.conn)["history"]))
        with self.assertRaises(stock.StockError):
            self.do("lot_price", lot=first, chf=100, mm=15_000)
        self.do("start_roll", lot=second)                              # the old one is finished, 20 m thrown away
        r = roll(first)
        self.assertEqual((r["state"], r["waste"], r["remaining"]), ("used", 20_000, 0))
        self.assertAlmostEqual(r["used_cents"] + r["waste_cents"], 10_000)

    def test_prices_entered_late(self):
        """Paper that was only counted: its price also reaches the last prints on it."""
        self.conn.execute("DELETE FROM stock")
        stock.set_sheets(self.cfg, self.conn, RAG, "a4", 10)
        for n in range(3):
            self.conn.execute("INSERT INTO batches(batch_id, paper_id, status, length_mm, created_at, medium) VALUES(?,?,'sent',297,?,'sheet:a4')",
                              (f"s{n}", RAG, f"2026-12-0{n + 1}T00:00:00+00:00"))
            costs.book(self.cfg, self.conn, f"s{n}")
            stock.use_sheets(self.conn, RAG, "a4", 1, "x")
        sheet = lambda: stock.overview(self.cfg, self.conn)["papers"][1]["sheets"][0]              # noqa: E731
        self.assertEqual((sheet()["count"], sheet()["without_price"]), (7, 7))
        self.assertIn("2 schon gedruckte", self.do("sheet_price", paper=RAG, format="a4", count=9, chf=18))
        self.assertEqual((sheet()["count"], sheet()["without_price"]), (7, 0))
        cents = lambda: [r[0] for r in self.conn.execute("SELECT paper_cents FROM batches ORDER BY batch_id")]   # noqa: E731
        self.assertEqual(cents(), [None, 200, 200])                    # nine bought, seven left: the last two
        self.do("lot_price", lot=self.lots("sheet")[0]["id"], chf=27)
        self.assertEqual(cents(), [None, 300, 300])
        r = costs.paper_book(self.cfg, self.conn)[0]
        self.assertEqual((r["kind"], r["used"], r["printed"], r["unexplained"], r["used_cents"], r["left_cents"]), ("sheet", 2, 2, 0, 600, 2100))
        with self.assertRaises(stock.StockError):
            self.do("sheet_price", paper=RAG, format="a4", count=1, chf=1)
        self.do("buy_sheets", paper=RAG, format="a4", count=10, chf=50)
        self.conn.execute("INSERT INTO batches(batch_id, paper_id, status, length_mm, created_at, medium) VALUES('s9',?,'sent',297,'2026-12-09','sheet:a4')", (RAG,))
        costs.book(self.cfg, self.conn, "s9")
        self.assertEqual(cents()[-1], 300)                             # the oldest pack first, at its own price

    def test_ink_guide_values_of_the_printer(self):
        ink = lambda: costs.prices(self.cfg, self.conn)["ink"]         # noqa: E731
        guide = self.cfg.model.ink
        self.assertEqual((ink()["ml_a4"], ink()["ml_own"], ink()["price_source"]), (guide.ml_a4, False, "model"))
        self.assertAlmostEqual(ink()["cents_ml"], 40)                  # the largest cartridge: 280 CHF for 700 ml
        self.add_order(w=210, h=297)
        self.assertIn("Batch", runner.run_once(self.cfg, self.conn))   # batches are booked with it as well
        self.assertAlmostEqual(self.conn.execute("SELECT ink_cents FROM batches").fetchone()[0], 40 * guide.ml_a4)
        self.do("ink_use", ml_a4="", tank_ml=330, tank_chf=165)        # the price varies, the consumption stays
        self.assertEqual((ink()["cents_ml"], ink()["price_source"], ink()["ml_a4"]), (50, "own", guide.ml_a4))
        self.do("buy_ink", ml=100, chf=60)                             # a purchase counts more
        self.assertEqual((ink()["cents_ml"], ink()["price_source"]), (60, "bought"))
        self.do("ink_use", ml_a4=0.8)
        self.assertEqual((ink()["ml_a4"], ink()["ml_own"], ink()["tank_chf"]), (0.8, True, None))
        with self.assertRaises(stock.StockError):
            self.do("ink_use", tank_ml=0, tank_chf=10)

    def test_cost_of_a_print(self):
        lay = self.cfg.layout
        self.assertEqual((lay.side_margin_mm, lay.gutter_mm, lay.lead_margin_mm + lay.trail_margin_mm), (5, 8, 30))
        self.do("buy_roll", paper=LUSTER, mm=30_000, chf=120, start=True)               # 0.4 rappen per mm of roll
        self.do("buy_ink", ml=700, chf=350)                                              # 50 rappen per ml
        self.do("ink_use", ml_a4=1.0, ml_papers={RAG: 2})
        price = costs.prices(self.cfg, self.conn)
        c = costs.print_cost(self.cfg, price, LUSTER, 210, 297)
        # with its safety margin 218 × 305 mm, on a roll filled to 70 %
        self.assertAlmostEqual(c["paper_cents"], 218 * 305 / 0.7 / 610 * 0.4)
        self.assertAlmostEqual(c["ink_cents"], 50)
        self.assertAlmostEqual(c["alone_paper_cents"], (210 + 30) * 0.4)                 # turned: the shorter way
        self.assertAlmostEqual(costs.print_cost(self.cfg, price, RAG, 210, 297)["ink_ml"], 2)
        self.assertEqual(costs.print_cost(self.cfg, price, RAG, 210, 297)["missing"], ["Papierpreis"])
        self.assertAlmostEqual(costs.print_cost(self.cfg, price, LUSTER, 210, 297, 20)["ink_cents"], 50 * 170 * 257 / (210 * 297))
        self.do("buy_sheets", paper=RAG, format="a3plus", count=10, chf=50)
        c = costs.print_cost(self.cfg, costs.prices(self.cfg, self.conn), RAG, 150, 200)
        self.assertEqual((c["medium"], c["per_sheet"], c["paper_cents"], c["alone_paper_cents"]), ("sheet:a3plus", 4, 500 / (4 * 0.7), 500))
        c = costs.print_cost(self.cfg, price, LUSTER, 600, 900)                          # never more than on its own
        self.assertEqual(c["paper_cents"], c["alone_paper_cents"])

    def test_filling_is_measured(self):
        fill = lambda paper: costs.prices(self.cfg, self.conn)["papers"][paper]["fill"]  # noqa: E731
        self.assertEqual(fill(LUSTER), {"value": 0.7, "source": "start", "batches": 0})
        self.do("fill_start", percent=60)
        self.assertEqual(fill(RAG)["value"], 0.6)
        with self.assertRaises(stock.StockError):
            self.do("fill_start", percent=5)

        def batch(n, paper, length, medium="roll"):
            self.conn.execute("INSERT INTO batches(batch_id, paper_id, status, length_mm, created_at, medium) VALUES(?,?,'sent',?,?,?)",
                              (f"b{n}", paper, length, f"2026-12-{n + 1:02d}T00:00:00+00:00", medium))
            self.add_order(w=292, h=392)                 # 300 × 400 mm with its margin
            intake.run(self.cfg, self.conn)
            self.conn.execute("UPDATE items SET batch_id = ?, status = 'printed' WHERE batch_id IS NULL", (f"b{n}",))
        for n in range(4):
            batch(n, LUSTER, 400)
        batch(9, LUSTER, 400, "sheet:a2")                             # does not count
        self.assertEqual(fill(LUSTER)["source"], "start")
        batch(4, RAG, 800)
        value = 5 * 300 * 400 / (610 * (4 * 400 + 800))
        self.assertEqual((fill(LUSTER)["source"], fill(LUSTER)["batches"]), ("all", 5))
        self.assertAlmostEqual(fill(LUSTER)["value"], value, places=3)
        batch(5, LUSTER, 400)
        self.assertEqual((fill(LUSTER)["source"], fill(LUSTER)["value"]), ("paper", round(120_000 / 244_000, 3)))
        self.assertEqual(fill(RAG)["source"], "all")

    def test_batches_keep_what_they_cost(self):
        self.do("buy_roll", paper=LUSTER, mm=30_000, chf=120, start=True)
        self.do("buy_ink", ml=100, chf=50)
        self.do("ink_use", ml_a4=1)
        self.add_order(w=210, h=297)
        self.assertIn("Batch", runner.run_once(self.cfg, self.conn))
        b = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertAlmostEqual(b["paper_cents"], b["length_mm"] * 0.4)
        self.assertAlmostEqual(b["ink_cents"], 50)
        self.assertAlmostEqual(self.lots()[0]["remaining"], 30_000 - b["length_mm"])
        self.assertAlmostEqual(self.lots("ink")[0]["remaining"], 99)
        m = stats.months(self.cfg, self.conn)[0]
        self.assertEqual((m["cost_cents"]["shop"], m["unpriced"]), (round(b["paper_cents"] + 50), 0))

    def test_changes_from_the_online_admin(self):
        stock.request(self.cfg, {"kind": "buy_roll", "paper": LUSTER, "mm": 30_000, "chf": "119.90", "count": 1, "start": True, "by": "Admin"})
        stock.request(self.cfg, {"kind": "buy_sheets", "paper": LUSTER, "format": "custom", "width_mm": 300, "height_mm": 300,
                                 "count": 7, "chf": 14, "pack": 7})
        with self.assertRaises(stock.StockError):
            stock.request(self.cfg, {"kind": "buy_ink", "ml": 0, "chf": 1})
        runner.run_once(self.cfg, self.conn)
        lots = stock.published(self.cfg)["costs"]["lots"]
        self.assertEqual({(x["kind"], x["price_cents"], x["state"]) for x in lots}, {("roll", 11990, "active"), ("sheet", 1400, "open")})
        self.assertEqual(next(p for p in stock.published(self.cfg)["papers"] if p["paper"] == LUSTER)["packs"]["own"], {"300x300": 7})


class LimitTests(PipelineTestBase):
    def reload(self):
        self.cfg = config.load(self.dir / "config.toml")

    def test_limit_for_all_interfaces(self):
        self.assertEqual(limits.largest(self.cfg, LUSTER), [600, 2970])
        limits.write(self.cfg, {LUSTER: [1200, 500]})
        self.reload()
        self.assertEqual(limits.largest(self.cfg, LUSTER), [500, 1200])
        self.assertIsNone(limits.problem(self.cfg, LUSTER, 1200, 500))
        self.assertIn("50 × 120 cm", limits.problem(self.cfg, LUSTER, 600, 600))
        with self.assertRaises(ingest.IngestError):
            ingest.enqueue(self.cfg, self.conn, ["x.jpg"], {"paper": LUSTER, "width_mm": 600, "height_mm": 600})
        job = manual.new_job(self.cfg, "Fest")
        with self.assertRaises(manual.ManualError):
            manual.plan_photo(self.cfg, job["id"], "p1", {"kind": "roll", "paper": LUSTER, "w": 600, "h": 600})
        limits.write(self.cfg, {LUSTER: None})
        self.reload()
        self.assertEqual(limits.largest(self.cfg, LUSTER), [600, 2970])

    def test_event_limits_free_sizes_and_presets(self):
        st = stock.overview(self.cfg, self.conn)
        jid = manual.new_job(self.cfg, "Fest")["id"]
        job = manual.set_submit(self.cfg, jid, {"open": True, "sizes": [[200, 300], [500, 700]], "papers": [LUSTER],
                                                "limits": {LUSTER: [400, 1000]}})
        paper = manual.guest_info(self.cfg, job, overview=st)["papers"][0]
        self.assertEqual((paper["sizes"], paper["custom"], paper["largest"]), ([0], True, [400, 1000]))

        def ask(job, w, h):
            info = manual.guest_info(self.cfg, job, overview=st)
            return manual._guest_request(info, {"paper": LUSTER, "width_mm": w, "height_mm": h})
        self.assertEqual(ask(job, 987, 333)["w"], 987)
        for bad in ((410, 500), (300, 1010), (40, 300)):
            with self.assertRaises(manual.ManualError):
                ask(job, *bad)
        manual.save_preset(self.cfg, "Gross", jid)
        job = manual.set_submit(self.cfg, jid, {"free_size": False})
        with self.assertRaises(manual.ManualError):
            ask(job, 333, 987)

        other = manual.new_job(self.cfg, "Markt")["id"]
        manual.set_submit(self.cfg, other, {"limits": {RAG: [200, 300]}})
        s = manual.apply_preset(self.cfg, other, "Gross")["submit"]
        self.assertEqual((s["papers"], s["limits"], s["sizes"], s["free_size"], s["open"]),
                         ([LUSTER], {LUSTER: [400, 1000]}, [[200, 300], [500, 700]], True, False))
        self.assertEqual([j["name"] for j in manual.list_jobs(self.cfg)].count("Gross"), 0)
        manual.delete_preset(self.cfg, "Gross")
        with self.assertRaises(manual.ManualError):
            manual.apply_preset(self.cfg, other, "Gross")


if __name__ == "__main__":
    unittest.main()
