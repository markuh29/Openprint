"""Run with:  python -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from unittest import mock

from PIL import Image, ImageCms

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from autoprint import backends, cli, db, intake, planner, render, runner  # noqa: E402
from autoprint.config import load  # noqa: E402
from autoprint.distribute import Item, distribute  # noqa: E402
from autoprint.nesting import DoesNotFit, Rect, pack  # noqa: E402


class NestingTests(unittest.TestCase):
    def check(self, rects, width, gutter, packing):
        by_id = {r.id: r for r in rects}
        self.assertEqual(sorted(p.id for p in packing.placements), sorted(by_id))
        for p in packing.placements:
            r = by_id[p.id]
            self.assertEqual(sorted((p.w, p.h)), sorted((r.w, r.h)))
            self.assertGreaterEqual(p.x, -1e-9)
            self.assertLessEqual(p.x + p.w, width + 1e-9)
            self.assertLessEqual(p.y + p.h, packing.height + 1e-9)
        for a, b in combinations(packing.placements, 2):
            apart = (a.x + a.w + gutter <= b.x + 1e-9 or b.x + b.w + gutter <= a.x + 1e-9 or
                     a.y + a.h + gutter <= b.y + 1e-9 or b.y + b.h + gutter <= a.y + 1e-9)
            self.assertTrue(apart, f"{a} und {b} überlappen oder sind zu nah")
        self.assertTrue(self.guillotine(packing.placements), "lässt sich nicht mit geraden Schnitten trennen")

    def guillotine(self, ps) -> bool:
        """Can these prints be separated by straight cuts right through, one after the other?"""
        if len(ps) <= 1:
            return True
        for lo, hi in ((lambda p: p.x, lambda p: p.x + p.w), (lambda p: p.y, lambda p: p.y + p.h)):
            for cut in sorted({hi(p) for p in ps}):
                a = [p for p in ps if hi(p) <= cut + 1e-9]
                b = [p for p in ps if lo(p) >= cut - 1e-9]
                if a and b and len(a) + len(b) == len(ps):
                    return self.guillotine(a) and self.guillotine(b)
        return False

    def test_holes_are_filled(self):
        # next to the 30x40: one wide print on top, two narrow ones side by side below it.
        # The shelves cannot put two prints side by side inside a column; the guillotine packer can.
        rects = [Rect("big", 300, 400), Rect("wide", 292, 196), Rect("s1", 142, 196), Rect("s2", 142, 196)]
        packing = pack(rects, 600, 8, allow_rotation=False)
        self.assertAlmostEqual(packing.height, 400)
        self.check(rects, 600, 8, packing)

    def test_random_mixes_are_valid(self):
        import random
        sizes = [(200, 300), (300, 400), (400, 500), (150, 200), (300, 300), (210, 297), (600, 400), (100, 150)]
        for seed in range(30):
            rnd = random.Random(seed)
            rects = [Rect(f"r{i}", *rnd.choice(sizes)) for i in range(rnd.randint(1, 14))]
            packing = pack(rects, 600, 8, True, search=20)
            self.check(rects, 600, 8, packing)

    def test_exact_fit_side_by_side(self):
        rects = [Rect("a", 296, 400), Rect("b", 296, 400)]
        packing = pack(rects, 600, 8, allow_rotation=False)
        self.assertAlmostEqual(packing.height, 400)

    def test_rotation_used_when_needed(self):
        packing = pack([Rect("wide", 700, 300)], 600, 8, allow_rotation=True)
        self.assertTrue(packing.placements[0].rotated)
        with self.assertRaises(DoesNotFit):
            pack([Rect("wide", 700, 300)], 600, 8, allow_rotation=False)

    def test_layout_is_deterministic(self):
        rects = [Rect(f"r{i}", 100 + 37 * i % 300, 150 + 53 * i % 250) for i in range(10)]
        self.assertEqual(pack(rects, 600, 8, search=50).placements, pack(rects, 600, 8, search=50).placements)


class DistributeTests(unittest.TestCase):
    SIZES = [(100, 150), (130, 180), (150, 200), (200, 300), (300, 400), (300, 450), (400, 500), (400, 600)]

    def spread(self, items, runs=4):
        return distribute(items, runs, 600, 610, 8, True, lambda p: max(30 + p.height, 200))

    def sample(self, n, latest=3, prefix="a", start=0):
        import random
        rnd = random.Random(n + start)
        return [Item(f"{prefix}{k}", *rnd.choice(self.SIZES), latest=latest, rank=start + k) for k in range(n)]

    def test_every_run_gets_prints(self):
        for n in (8, 12, 20):
            d = self.spread(self.sample(n))
            self.assertEqual(sorted(i for r in d.runs for i in r), sorted(f"a{k}" for k in range(n)))
            self.assertTrue(all(d.runs), d.runs)

    def test_runs_are_roughly_balanced(self):
        items = self.sample(12)
        area = {it.id: it.w * it.h for it in items}
        d = self.spread(items)
        shares = [sum(area[i] for i in r) / sum(area.values()) for r in d.runs]
        self.assertLess(max(shares), 0.5, shares)

    def test_deadlines_are_kept(self):
        items = self.sample(6, latest=0, prefix="now") + self.sample(6, latest=1, prefix="soon") \
            + self.sample(6, latest=3, prefix="late")
        d = self.spread(items)
        for k, ids in enumerate(d.runs):
            for i in ids:
                self.assertLessEqual(k, {"n": 0, "s": 1, "l": 3}[i[0]], (i, k))
        self.assertTrue(all(i in d.runs[0] for i in (f"now{k}" for k in range(6))))

    def test_without_later_dates_everything_goes_now(self):
        d = self.spread(self.sample(5, latest=0))
        self.assertEqual(len(d.runs[0]), 5)

    def test_first_run_is_never_worse_than_plain(self):
        import random
        sizes = [(100, 150)] * 10 + [(130, 180)] * 4 + [(150, 200)] * 3 + [(200, 300)] * 2 + [(300, 400), (300, 450)]

        def first_eff(d, items):
            by = {it.id: it for it in items}
            p = pack([Rect(i, by[i].w, by[i].h) for i in d.runs[0]], 600, 8, True, 100)
            return p.item_area / (610 * max(30 + p.height, 200))
        for seed in (2, 7):
            rnd = random.Random(seed)
            items = [Item(f"i{k}", *rnd.choice(sizes), latest=3, rank=k) for k in range(30)]
            polished = self.spread(items)
            with mock.patch.multiple("autoprint.distribute", FIRST_WEIGHT=1.0, FIRST_SEARCH=0, POLISH_STEPS=0):
                plain = self.spread(items)
            self.assertGreaterEqual(first_eff(polished, items), first_eff(plain, items) - 0.005)
            self.assertTrue(all(polished.runs))

    def test_new_orders_join_the_plan(self):
        items = self.sample(12)
        before = self.spread(items)
        after = self.spread(items + self.sample(3, prefix="b", start=12))
        self.assertEqual(sum(map(len, after.runs)), 15)
        self.assertTrue(all(after.runs))
        self.assertTrue(before.runs[0])


class PipelineTestBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="autoprint-test-"))
        config = (ROOT / "config.toml").read_text(encoding="utf-8")
        config = config.replace('local_dir = ""', 'local_dir = "local"')
        self.assertIn('local_dir = "local"', config)
        # every run is a check and a print run, printing at once (the schedule tests switch this back)
        config = config.replace('check_times = ["09:00"]', 'check_times = []')
        config = config.replace('final_check_minutes = 30', 'final_check_minutes = 0')
        config = config.replace('print_interval_days = 7', 'print_interval_days = 0')
        self.assertIn('check_times = []', config)
        self.assertIn('print_interval_days = 0', config)
        (self.dir / "config.toml").write_text(config, encoding="utf-8")
        self.cfg = load(self.dir / "config.toml")
        self.conn = db.connect(self.cfg.paths.db)
        self.cfg.paths.inbox.mkdir(parents=True)
        self.n = 0
        from autoprint import stock
        for paper in self.cfg.papers:          # plenty of paper (the stock tests set their own)
            stock.set_roll(self.cfg, self.conn, paper, 100_000)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def add_order(self, w=300, h=400, px=None, paper="canon-pro-luster", age_days=0.0, mode="RGB",
                  icc=None, item_id=None, **extra):
        self.n += 1
        item_id = item_id or f"X{self.n}"
        px = px or (round(w / 25.4 * 200), round(h / 25.4 * 200))
        img = Image.new(mode, px, (120, 160, 200) if mode == "RGB" else (10, 20, 30, 0))
        kwargs = {"icc_profile": icc} if icc else {}
        img.save(self.cfg.paths.inbox / f"{item_id}.tif", "TIFF", **kwargs)
        created = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
        order = {"order_id": "O1", "item_id": item_id, "image": f"{item_id}.tif", "width_mm": w,
                 "height_mm": h, "paper": paper, "created_at": created, **extra}
        path = self.cfg.paths.inbox / f"{item_id}.json"
        path.write_text(json.dumps(order), encoding="utf-8")
        past = time.time() - 60
        os.utime(path, (past, past))
        return item_id

    def weekly(self, check_times=None):
        """Switch to the real rhythm: a print run every 7 days."""
        self.cfg.triggers.print_interval_days = 7
        if check_times is not None:
            self.cfg.triggers.check_times = check_times

    def make_run_due(self):
        db.set_meta(self.conn, "last_run_at", (datetime.now(timezone.utc) - timedelta(days=8)).isoformat())

    def status(self, item_id):
        return self.conn.execute("SELECT status FROM items WHERE item_id=?", (item_id,)).fetchone()["status"]


class PrinterModelTests(PipelineTestBase):
    def write_config(self, **replace):
        text = (self.dir / "config.toml").read_text(encoding="utf-8")
        for old, new in replace.items():
            self.assertIn(old, text)
            text = text.replace(old, new)
        (self.dir / "config.toml").write_text(text, encoding="utf-8")

    def test_pro2600_is_the_model(self):
        self.assertEqual(self.cfg.model.id, "canon-pro-2600")
        self.assertEqual(self.cfg.layout.side_margin_mm, 5)               # from printer.toml
        self.assertIn("canon-pro-luster", self.cfg.papers)                 # from the model's papers.toml

    def test_config_overrides_model_layout(self):
        self.write_config(**{"[layout]\n": "[layout]\nside_margin_mm = 7\n"})
        self.assertEqual(load(self.dir / "config.toml").layout.side_margin_mm, 7)

    def test_unknown_model_and_backend(self):
        from autoprint.printers import PrinterModelError
        self.write_config(**{'printer_model = "canon-pro-2600"': 'printer_model = "gibts-nicht"'})
        with self.assertRaisesRegex(PrinterModelError, "canon-pro-2600"):  # lists the known ones
            load(self.dir / "config.toml")
        self.write_config(**{'printer_model = "gibts-nicht"': 'printer_model = "../etc"'})
        with self.assertRaises(PrinterModelError):
            load(self.dir / "config.toml")

    def test_another_printer_next_to_the_config(self):
        folder = self.dir / "printers" / "test-a3"
        folder.mkdir(parents=True)
        (folder / "printer.toml").write_text(
            '[printer]\nname = "Testdrucker A3+"\nroll_width_max_mm = 330\nbackends = ["direct"]\n'
            '[layout]\nside_margin_mm = 3\nmax_length_mm = 1000\n', encoding="utf-8")
        (folder / "papers.toml").write_text(
            '[papers.matt]\nname = "Matt"\nroll_width_mm = 330\n', encoding="utf-8")
        self.write_config(**{'printer_model = "canon-pro-2600"': 'printer_model = "test-a3"',
                             'default_paper = "canon-pro-luster"': 'default_paper = "matt"'})
        cfg = load(self.dir / "config.toml")
        self.assertEqual((cfg.model.name, list(cfg.papers)), ("Testdrucker A3+", ["matt"]))
        self.assertEqual((cfg.layout.side_margin_mm, cfg.layout.max_length_mm), (3, 1000))
        self.assertEqual(cfg.model.backends, ["dryrun", "direct"])         # dryrun always possible
        # the planner and the PDF work the same on the other printer
        self.cfg, conn = cfg, db.connect(cfg.paths.db)
        self.conn.close()
        self.conn = conn
        for _ in range(3):
            self.add_order(w=100, h=150, paper="matt")
        intake.run(cfg, conn)
        plan = planner.plan(cfg, conn, mode="all")
        self.assertEqual(len(plan.item_ids), 3)
        self.assertTrue(all(p.x + p.w <= 330 - 6 + 1e-6 for p in plan.packing.placements))
        self.assertTrue(render.build(cfg, conn, plan, "a3").pdf.is_file())
        # it cannot print via the Windows driver, and a paper wider than its roll is refused
        from autoprint.printers import PrinterModelError
        self.write_config(**{'backend = "dryrun"': 'backend = "windows"'})
        with self.assertRaisesRegex(PrinterModelError, "windows"):
            load(self.dir / "config.toml")
        self.write_config(**{'backend = "windows"': 'backend = "dryrun"'})
        (folder / "papers.toml").write_text('[papers.matt]\nname = "Matt"\nroll_width_mm = 610\n', encoding="utf-8")
        with self.assertRaisesRegex(PrinterModelError, "Rollenbreite"):
            load(self.dir / "config.toml")


class IntakeTests(PipelineTestBase):
    def test_accepts_valid_and_rejects_bad(self):
        ok = self.add_order()
        low = self.add_order(px=(100, 130))
        unknown = self.add_order(paper="does-not-exist")
        too_wide = self.add_order(w=700, h=700)
        cmyk = self.add_order(mode="CMYK")
        (self.cfg.paths.inbox / "broken.json").write_text("{nope", encoding="utf-8")
        os.utime(self.cfg.paths.inbox / "broken.json", (time.time() - 60,) * 2)

        result = intake.run(self.cfg, self.conn)
        self.assertEqual(result.accepted, [ok])
        rejected = {name for name, _ in result.rejected}
        self.assertEqual(rejected, {f"{i}.json" for i in (low, unknown, too_wide, cmyk)} | {"broken.json"})
        self.assertEqual(list(self.cfg.paths.inbox.iterdir()), [])
        self.assertTrue((self.cfg.paths.rejected / f"{low}.reason.txt").is_file())

    def test_duplicate_is_rejected(self):
        self.add_order(item_id="DUP")
        intake.run(self.cfg, self.conn)
        self.add_order(item_id="DUP")  # same id sent again
        result = intake.run(self.cfg, self.conn)
        self.assertEqual(result.accepted, [])
        self.assertIn("gibt es schon", result.rejected[0][1])

    def test_orientation_follows_image_and_copies_expand(self):
        self.add_order(w=300, h=400, px=(3200, 2400), item_id="LAND", copies=2, auto_orient=True)
        self.add_order(w=300, h=400, px=(3200, 2400), item_id="KEEP", fit="fit")
        intake.run(self.cfg, self.conn)
        rows = self.conn.execute("SELECT item_id, width_mm, height_mm FROM items ORDER BY item_id").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [("KEEP", 300, 400), ("LAND-k1", 400, 300), ("LAND-k2", 400, 300)])

    def test_json_before_image_waits(self):
        item = self.add_order()
        image = self.cfg.paths.inbox / f"{item}.tif"
        parked = self.dir / "parked.tif"
        image.rename(parked)                       # JSON synced, image not yet
        result = intake.run(self.cfg, self.conn)
        self.assertEqual((result.accepted, result.rejected), ([], []))
        parked.rename(image)                       # image arrives
        self.assertEqual(intake.run(self.cfg, self.conn).accepted, [item])

    def test_fresh_json_waits(self):
        item = self.add_order()
        os.utime(self.cfg.paths.inbox / f"{item}.json", None)  # just written
        self.assertEqual(intake.run(self.cfg, self.conn).accepted, [])


class RunnerTests(PipelineTestBase):
    def test_prints_only_in_the_weekly_run(self):
        self.weekly()
        small = self.add_order(w=150, h=200)
        big = [self.add_order(w=600, h=400) for _ in range(2)]               # even a well-filled sheet waits
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))  # first check starts the rhythm
        self.assertEqual({self.status(i) for i in big + [small]}, {"queued"})
        self.assertIsNotNone(planner.next_run_at(self.cfg, self.conn))

        self.make_run_due()
        result = runner.run_once(self.cfg, self.conn)
        self.assertIn("Testlauf", result)
        self.assertEqual({self.status(i) for i in big + [small]}, {"printed"})   # no pickup date: all due
        self.assertIsNotNone(db.get_meta(self.conn, "last_print_at"))
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertEqual(batch["status"], "sent")
        self.assertIn("Drucklauf", batch["reason"])
        self.assertTrue(Path(batch["pdf_path"]).is_file())
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))  # next run in 7 days

    def test_later_pickups_are_spread_over_runs(self):
        self.weekly()
        today = datetime.now(timezone.utc).date()
        soon = (today + timedelta(days=6)).isoformat()      # must be printed before next week's run
        later = [(today + timedelta(days=d)).isoformat() for d in (15, 16, 17, 18)]
        runner.run_once(self.cfg, self.conn)                 # rhythm starts before the orders come in
        db.set_meta(self.conn, "last_run_at", (datetime.now(timezone.utc) - timedelta(days=6, hours=23)).isoformat())
        must = self.add_order(w=400, h=300, due=soon)
        others = [self.add_order(w=150, h=100, due=d) for d in later]
        self.make_run_due()
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(must), "printed")
        kept = [i for i in others if self.status(i) == "queued"]
        self.assertTrue(kept)                                # something is left for next week
        self.assertEqual(kept[-1], others[-1])               # and it is the latest pickup date
        reason = self.conn.execute("SELECT reason FROM batches").fetchone()[0]
        self.assertRegex(reason, "(nächsten Lauf|spätere Läufe) verplant")

    def test_run_with_only_later_pickups_prints_the_earliest(self):
        self.weekly()
        today = datetime.now(timezone.utc).date()
        items = [self.add_order(w=200, h=300, due=(today + timedelta(days=20 + n)).isoformat()) for n in range(4)]
        runner.run_once(self.cfg, self.conn)
        self.make_run_due()
        runner.run_once(self.cfg, self.conn)
        states = [self.status(i) for i in items]
        self.assertEqual(states[0], "printed")               # earliest pickup goes now
        self.assertEqual(states[-1], "queued")               # latest stays for a later run

    def test_safety_print_between_runs_only_for_pickup_dates(self):
        self.weekly()
        runner.run_once(self.cfg, self.conn)                 # rhythm starts: next run in 7 days
        plain = self.add_order(w=150, h=200)                 # no date: waits for the run
        tight = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
        urgent = self.add_order(w=150, h=200, due=tight)     # e.g. moved in the admin
        result = runner.run_once(self.cfg, self.conn)
        self.assertTrue(result.startswith("Batch"), result)
        self.assertEqual((self.status(urgent), self.status(plain)), ("printed", "queued"))
        self.assertIn("vor dem nächsten Drucklauf", self.conn.execute("SELECT reason FROM batches").fetchone()[0])

    def test_other_paper_waits(self):
        other = self.add_order(paper="hfa-photorag-308", age_days=30)
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(other), "queued")
        db.set_meta(self.conn, "loaded_paper", "hfa-photorag-308")
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(other), "printed")

    def test_print_request_prints_between_runs(self):
        self.weekly()
        small = self.add_order(w=150, h=200)
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))
        runner.request_print(self.cfg, by="test")
        self.assertIn("Druckanforderung offen", cli.status_text(self.cfg, self.conn))
        self.assertTrue(runner.run_once(self.cfg, self.conn).startswith("Batch"))
        self.assertEqual(self.status(small), "printed")
        self.assertEqual(self.conn.execute("SELECT reason FROM batches").fetchone()[0], "manuell angefordert")
        self.assertIsNone(runner.pending_request(self.cfg))                # used up: prints once only

        runner.request_print(self.cfg)                                     # nothing queued
        self.assertIn("nichts zu drucken", runner.run_once(self.cfg, self.conn))
        self.assertIsNone(runner.pending_request(self.cfg))

    def test_old_print_request_is_ignored(self):
        small = self.add_order(w=150, h=200)
        runner.request_print(self.cfg)
        path = self.cfg.paths.control / runner.REQUEST_FILE
        old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        path.write_text(json.dumps({"requested_at": old}), encoding="utf-8")
        self.weekly()
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))
        self.assertEqual(self.status(small), "queued")
        self.assertFalse(path.exists())

    def test_nozzle_care_strip_when_a_run_has_nothing(self):
        self.weekly()
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))   # starts the rhythm
        self.make_run_due()
        msg = runner.run_once(self.cfg, self.conn)
        self.assertIn("Düsenpflege", msg)
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertEqual(batch["status"], "sent")
        self.assertTrue(Path(batch["pdf_path"]).is_file())
        self.assertIsNotNone(db.get_meta(self.conn, "last_print_at"))
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))   # not again until next run

    def test_nozzle_care_can_be_switched_off(self):
        self.weekly()
        self.cfg.triggers.maintenance = False
        runner.run_once(self.cfg, self.conn)
        self.make_run_due()
        self.assertIn("nichts zu drucken", runner.run_once(self.cfg, self.conn))
        self.assertIsNone(self.conn.execute("SELECT * FROM batches").fetchone())

    def test_admin_settings_override_config(self):
        from autoprint import config as config_mod
        config_mod.write_trigger_overrides(self.cfg, {"print_interval_days": 3, "maintenance": False,
                                                      "check_times": "17:00, 9:00", "unbekannt": 1})
        cfg = load(self.dir / "config.toml")
        self.assertEqual((cfg.triggers.print_interval_days, cfg.triggers.maintenance), (3.0, False))
        self.assertEqual(cfg.triggers.check_times, ["09:00", "17:00"])
        with self.assertRaises(ValueError):
            config_mod.write_trigger_overrides(self.cfg, {"check_times": "25:00"})
        self.assertEqual(cfg.triggers.due_margin_days, 2)                       # untouched: from config.toml
        with self.assertRaises(ValueError):
            config_mod.write_trigger_overrides(self.cfg, {"print_interval_days": 0})
        (self.cfg.paths.control / config_mod.SETTINGS_FILE).write_text("kaputt", encoding="utf-8")
        self.assertEqual(load(self.dir / "config.toml").triggers.print_interval_days, 0)  # broken file: ignored

    def test_gutter_set_in_admin(self):
        from autoprint import config as config_mod
        from autoprint.render import gap_geometry
        config_mod.write_trigger_overrides(self.cfg, {"gutter_mm": 5})
        cfg = load(self.dir / "config.toml")
        self.assertEqual(cfg.layout.gutter_mm, 5)
        self.assertEqual(cfg.triggers.print_interval_days, 0)                    # triggers untouched
        with self.assertRaises(ValueError):
            config_mod.write_trigger_overrides(self.cfg, {"gutter_mm": 2})
        for gutter in (4, 5, 6, 8, 12, 20):
            off, length, size = gap_geometry(gutter, 1.0, 6.0)
            self.assertLessEqual(off + length, gutter / 2 + 1e-9)               # marks stay in their half
            self.assertGreaterEqual(off, 1.0)                                   # and outside the bleed
            self.assertGreaterEqual(size, 4.0)                                  # label still readable
            pad = render.LABEL_PAD_MM
            self.assertLessEqual(1.0 + pad + size * render.PT_MM + pad, gutter - 1.0 + 1e-9)  # above the next bleed
        # a whole batch with 5 mm gaps: prints closer together, PDF still builds
        self.cfg = cfg
        for _ in range(4):
            self.add_order(w=100, h=150)
        intake.run(cfg, self.conn)
        plan = planner.plan(cfg, self.conn, mode="all")
        xs = sorted({p.x for p in plan.packing.placements})
        self.assertTrue(any(abs((b - a) - 105) < 1e-6 or abs((b - a) - 155) < 1e-6 for a, b in zip(xs, xs[1:])), xs)
        files = render.build(cfg, self.conn, plan, "gap5")
        self.assertTrue(files.pdf.is_file())

    def test_print_file_for_pickup_date(self):
        day = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
        other_day = (datetime.now(timezone.utc).date() + timedelta(days=40)).isoformat()
        mine = [self.add_order(w=300, h=400, due=day) for _ in range(8)]
        later = self.add_order(w=100, h=150, due=other_day)
        intake.run(self.cfg, self.conn)
        self.cfg.layout.max_length_mm = 900                      # would need several batches normally
        plan = planner.plan_for_date(self.cfg, self.conn, day)
        self.assertEqual(sorted(plan.item_ids), sorted(mine))
        self.assertGreater(plan.length_mm, 900)                  # one sheet, no split
        self.assertEqual(planner.pending_dates(self.cfg, self.conn)[0], {"due": day, "loaded": 8, "other": 0})

        runner.request_date_print(self.cfg, day)
        self.assertEqual(runner.pending_date_requests(self.cfg), [day])
        message = runner.run_once(self.cfg, self.conn)
        self.assertIn("Batch ", message)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 1)
        status = dict(self.conn.execute("SELECT item_id, status FROM items").fetchall())
        self.assertTrue(all(status[i] == "printed" for i in mine))
        self.assertEqual(status[later], "queued")
        self.assertEqual(runner.pending_date_requests(self.cfg), [])           # done

    def test_reprint_after_misprint(self):
        a, b = self.add_order(w=300, h=400), self.add_order(w=300, h=400)
        self.assertIn("Batch ", runner.run_once(self.cfg, self.conn))
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        layout = json.loads(batch["layout"])                       # where each print sits, for the admin
        self.assertEqual({it["id"] for it in layout["items"]}, {a, b})
        self.assertEqual(layout["page_h"], batch["length_mm"])
        self.assertTrue(all(0 <= it["x"] and it["x"] + it["w"] <= layout["page_w"] for it in layout["items"]))
        pdf_layout = render.layout_from_pdf(Path(batch["pdf_path"]), {a, b})  # older batches: from the PDF
        self.assertEqual(pdf_layout["page_h"], layout["page_h"])
        self.assertEqual(sorted(pdf_layout["items"], key=lambda i: i["id"]),
                         sorted(({k: (round(v, 1) if k != "id" else v) for k, v in i.items()} for i in layout["items"]),
                                key=lambda i: i["id"]))

        with self.assertRaises(runner.ReprintError):
            runner.request_reprint(self.cfg, [])
        runner.request_reprint(self.cfg, [a], "Streifen")
        self.assertEqual(runner.pending_reprints(self.cfg)[0]["item_ids"], [a])
        self.assertEqual(runner.take_reprint_requests(self.cfg, self.conn), [])   # not urgent
        self.assertEqual(runner.pending_reprints(self.cfg), [])
        new = self.conn.execute("SELECT * FROM items WHERE reprint_of=?", (a,)).fetchone()
        orig = self.conn.execute("SELECT * FROM items WHERE item_id=?", (a,)).fetchone()
        self.assertEqual(new["item_id"], f"{a}-n1")
        self.assertEqual(new["status"], "queued")
        for col in ("image_path", "width_mm", "height_mm", "paper_id", "order_id", "due", "label"):
            self.assertEqual(new[col], orig[col], col)
        self.assertIn("Streifen", new["note"])
        self.assertIn("Nachdruck", render.label_text(new, False))
        self.assertNotIn("Nachdruck", render.label_text(orig, False))

        with self.assertRaises(runner.ReprintError):              # the reprint is not printed yet
            runner.create_reprint(self.conn, new["item_id"])
        with self.assertRaisesRegex(runner.ReprintError, "schon einmal nachgedruckt"):   # only once per print
            runner.create_reprint(self.conn, a)
        self.assertEqual(runner.reprinted_as(self.conn, a), f"{a}-n1")
        runner.request_reprint(self.cfg, [b, b])                 # asked twice in one go: once
        self.assertEqual(runner.pending_reprints(self.cfg)[0]["item_ids"], [b])
        with self.assertRaisesRegex(runner.ReprintError, "schon angefordert"):
            runner.request_reprint(self.cfg, [b])
        for req in runner.pending_reprints(self.cfg):
            (self.cfg.paths.control / req["file"]).unlink()
        runner.request_reprint(self.cfg, [b], now=True)          # urgent: the order is printed at once
        self.assertEqual(runner.take_reprint_requests(self.cfg, self.conn), ["O1"])
        self.assertIn("Batch ", runner.run_once(self.cfg, self.conn))
        self.assertEqual(self.status(f"{a}-n1"), "printed")
        self.assertEqual(self.status(f"{b}-n1"), "printed")
        self.assertEqual(self.status(a), "printed")              # the original stays as it was

        self.conn.execute("BEGIN")                               # a reprint of a reprint counts on
        third = runner.create_reprint(self.conn, f"{a}-n1")
        self.conn.execute("COMMIT")
        self.assertEqual(third, f"{a}-n2")                       # (the failed reprint, once)
        self.assertEqual(self.conn.execute("SELECT reprint_from FROM items WHERE item_id=?", (third,)).fetchone()[0],
                         f"{a}-n1")
        self.conn.execute("UPDATE items SET reprint_from=NULL, note='Nachdruck von X9: Streifen' WHERE item_id=?", (third,))
        db._prepared.clear()                                     # like a newly started program:
        db.connect(self.cfg.paths.db).close()                    # older reprints: source from the note
        self.assertEqual(runner.reprinted_as(self.conn, "X9"), third)
        Path(orig["image_path"]).unlink()                        # cleaned up: no reprint any more
        with self.assertRaises(runner.ReprintError):
            runner.create_reprint(self.conn, a)

    def test_uploaded_profile_is_used(self):
        from PIL import ImageCms
        data = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        data[12:16] = b"prtr"
        self.cfg.paths.profiles.mkdir(parents=True)
        (self.cfg.paths.profiles / "canon-pro-luster.icc").write_bytes(bytes(data))
        cfg = load(self.dir / "config.toml")
        self.assertEqual(Path(cfg.paper("canon-pro-luster").icc).name, "canon-pro-luster.icc")
        self.assertEqual(cfg.paper("hfa-photorag-308").icc, "")
        self.add_order(w=600, h=400)
        self.add_order(w=600, h=400)
        self.assertTrue(runner.run_once(cfg, self.conn).startswith("Batch"))

    def test_decides_only_at_check_times(self):
        self.weekly(check_times=["00:00"])                                  # always passed today
        self.add_order(w=150, h=200)
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))   # first run: a check
        self.assertIn("Nächste Prüfung", runner.run_once(self.cfg, self.conn))
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1, hours=1)).isoformat()
        db.set_meta(self.conn, "last_check_at", yesterday)
        self.assertIn("Kein Druck nötig", runner.run_once(self.cfg, self.conn))   # a new day: checks again

    def test_final_check_takes_late_orders(self):
        self.weekly()
        self.cfg.triggers.final_check_minutes = 30
        runner.run_once(self.cfg, self.conn)
        first = [self.add_order(w=600, h=400) for _ in range(2)]
        self.make_run_due()
        self.assertIn("Drucklauf um", runner.run_once(self.cfg, self.conn))
        late = self.add_order(w=150, h=200)                                  # arrives during the grace period
        self.assertIn("Druck geplant", runner.run_once(self.cfg, self.conn))
        self.assertEqual(self.status(first[0]), "queued")
        db.set_meta(self.conn, "print_planned_at", (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
        self.assertTrue(runner.run_once(self.cfg, self.conn).startswith("Batch"))
        self.assertEqual({self.status(i) for i in first + [late]}, {"printed"})

    def test_order_can_be_printed_now(self):
        self.add_order(w=150, h=200, order_id="A1")
        b7 = self.add_order(w=150, h=200, order_id="B7")
        other = self.add_order(w=150, h=200, order_id="C3", paper="hfa-photorag-308")
        self.weekly(check_times=["00:00"])
        runner.run_once(self.cfg, self.conn)                                 # today's check: no run yet
        runner.request_order_print(self.cfg, "B7")
        runner.request_order_print(self.cfg, "C3")
        self.assertTrue(runner.run_once(self.cfg, self.conn).startswith("Batch"))   # not waiting for the check
        self.assertEqual(self.status(b7), "printed")
        self.assertIn("Sofort drucken: Bestellung B7", self.conn.execute("SELECT reason FROM batches").fetchone()[0])
        self.assertEqual(runner.pending_order_requests(self.cfg), ["C3"])     # waits for its paper
        self.assertIn("PAPIER WECHSELN: C3 braucht hfa-photorag-308", cli.status_text(self.cfg, self.conn))
        db.set_meta(self.conn, "loaded_paper", "hfa-photorag-308")
        self.assertTrue(runner.run_once(self.cfg, self.conn).startswith("Batch"))
        self.assertEqual(self.status(other), "printed")
        self.assertEqual(runner.pending_order_requests(self.cfg), [])

    def test_crash_while_sending_is_never_resent(self):
        item = self.add_order(age_days=10)
        self.cfg.triggers.maintenance = False       # the test is about the order, not the colour strip
        with mock.patch.object(backends, "send", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                runner.run_once(self.cfg, self.conn)
        sender = mock.Mock(return_value="ok")
        with mock.patch.object(backends, "send", sender):
            runner.run_once(self.cfg, self.conn)
        sender.assert_not_called()
        self.assertEqual(self.status(item), "held")
        self.assertEqual(self.conn.execute("SELECT status FROM batches").fetchone()["status"], "unknown")

    def test_failed_connection_is_retried(self):
        item = self.add_order(age_days=10)
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("offline", safe_to_retry=True)):
            runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(item), "queued")
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(item), "printed")

    def test_broken_image_is_held_and_rest_prints(self):
        good = self.add_order(age_days=10)
        bad = self.add_order(age_days=10)
        intake.run(self.cfg, self.conn)
        path = Path(self.conn.execute("SELECT image_path FROM items WHERE item_id=?", (bad,)).fetchone()[0])
        path.write_bytes(b"not an image")
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(bad), "held")
        self.assertEqual(self.status(good), "queued")
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(self.status(good), "printed")

    def test_lock_blocks_second_run(self):
        with runner.lock(self.cfg):
            with self.assertRaises(runner.Locked):
                with runner.lock(self.cfg):
                    pass

    def test_lock_of_ended_process_is_removed(self):
        import subprocess
        gone = subprocess.Popen([sys.executable, "-c", "pass"]); gone.wait()   # a pid that has ended
        self.cfg.paths.lockfile.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.paths.lockfile.write_text(str(gone.pid))
        with runner.lock(self.cfg):                            # killed run: the lock is taken over
            self.assertEqual(self.cfg.paths.lockfile.read_text(), str(os.getpid()))
        self.cfg.paths.lockfile.write_text(str(os.getpid()))  # a living process keeps it
        with self.assertRaises(runner.Locked):
            with runner.lock(self.cfg):
                pass

    def test_adobe_rgb_image_is_converted(self):
        adobe = Path("/System/Library/ColorSync/Profiles/AdobeRGB1998.icc")
        if not adobe.is_file():
            self.skipTest("AdobeRGB-Profil nur auf macOS vorhanden")
        item = self.add_order(age_days=10, icc=adobe.read_bytes())
        self.assertIn("Testlauf", runner.run_once(self.cfg, self.conn))
        self.assertEqual(self.status(item), "printed")


class CropBorderTests(PipelineTestBase):
    def test_crop_and_border_end_up_in_pdf(self):
        from autoprint import render
        item = self.add_order(w=300, h=400, px=(4000, 3000), age_days=10, border_mm=20,
                              crop={"x": 0.25, "y": 0.0, "w": 0.5625, "h": 1.0})
        intake.run(self.cfg, self.conn)
        row = self.conn.execute("SELECT * FROM items WHERE item_id=?", (item,)).fetchone()
        self.assertEqual((row["width_mm"], row["height_mm"], row["border_mm"]), (300, 400, 20))  # no auto swap
        img, ox, oy, bw, bh = render._prepare_image(row, False, self.cfg)
        self.assertEqual((ox, oy, bw, bh), (20, 20, 260, 360))      # picture area inside the white border
        self.assertAlmostEqual(img.width / img.height, 260 / 360, places=2)

    def test_bad_crop_or_border_rejected(self):
        self.add_order(crop={"x": 0.5, "y": 0, "w": 0.8, "h": 1})
        self.add_order(border_mm=200)
        self.add_order(fit="fit", crop={"x": 0, "y": 0, "w": 1, "h": 1})
        result = intake.run(self.cfg, self.conn)
        self.assertEqual(result.accepted, [])
        self.assertEqual(len(result.rejected), 3)

    def test_low_resolution_after_crop_rejected(self):
        # 2400 px wide image, only 10 % of it used for 300 mm: about 32 dpi
        self.add_order(w=300, h=400, px=(2400, 3200), crop={"x": 0, "y": 0, "w": 0.1, "h": 0.1})
        self.assertIn("Auflösung", intake.run(self.cfg, self.conn).rejected[0][1])

    def test_resolution_by_viewing_distance(self):
        from autoprint import quality
        self.assertEqual([quality.min_dpi(self.cfg, *s) for s in ((100, 150), (210, 297), (300, 400), (500, 700), (900, 600))],
                         [150, 150, 116, 68, 60])
        level = lambda dpi, w, h: quality.judge(self.cfg, dpi, w, h)["level"]  # noqa: E731
        self.assertEqual([level(d, 600, 900) for d in (300, 200, 100, 70, 59)], ["best", "good", "far", "weak", "bad"])
        self.assertEqual(level(180, 100, 150), "weak")           # seen from close by: distance does not help
        self.assertIn("ca. 85 cm", quality.judge(self.cfg, 100, 600, 900)["note"])
        self.add_order(w=500, h=700, px=(1500, 2100))            # 76 dpi: fine for a large print ...
        self.add_order(w=200, h=300, px=(787, 1181))             # ... 100 dpi not for a small one
        result = intake.run(self.cfg, self.conn)
        self.assertEqual((len(result.accepted), len(result.rejected)), (1, 1))
        self.cfg.layout.min_far_dpi = 150                        # one limit for all sizes, as before
        self.assertEqual(quality.min_dpi(self.cfg, 600, 900), 150)


class CleanupTests(PipelineTestBase):
    def test_old_files_go_recent_and_unprinted_stay(self):
        from autoprint import cleanup
        old_item = self.add_order(age_days=10)
        runner.run_once(self.cfg, self.conn)               # prints old_item (time trigger)
        waiting = self.add_order(w=150, h=200)
        intake.run(self.cfg, self.conn)
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        old_store = Path(self.conn.execute("SELECT image_path FROM items WHERE item_id=?",
                                           (old_item,)).fetchone()[0]).parent
        new_store = Path(self.conn.execute("SELECT image_path FROM items WHERE item_id=?",
                                           (waiting,)).fetchone()[0]).parent

        self.assertEqual(cleanup.run(self.cfg, self.conn), [])              # nothing is old yet
        later = datetime.now(timezone.utc) + timedelta(days=90)
        removed = cleanup.run(self.cfg, self.conn, dry=True, now=later)
        self.assertIn(str(self.cfg.paths.batches / batch["batch_id"]), removed)
        self.assertIn(str(old_store), removed)
        self.assertTrue(old_store.exists())                                 # dry run deletes nothing
        cleanup.run(self.cfg, self.conn, now=later)
        self.assertFalse(old_store.exists())
        self.assertFalse((self.cfg.paths.batches / batch["batch_id"]).exists())
        self.assertTrue(new_store.exists())                                 # not printed: kept

    def test_unknown_batch_is_kept(self):
        from autoprint import cleanup
        self.add_order(age_days=10)
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("abbruch", safe_to_retry=False)):
            runner.run_once(self.cfg, self.conn)
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertEqual(batch["status"], "unknown")
        cleanup.run(self.cfg, self.conn, now=datetime.now(timezone.utc) + timedelta(days=365))
        self.assertTrue((self.cfg.paths.batches / batch["batch_id"]).exists())


class CliTests(PipelineTestBase):
    def test_run_writes_status_and_backup(self):
        from autoprint import cli
        self.add_order(age_days=10)
        with mock.patch("sys.stdout"):
            cli.main(["--config", str(self.dir / "config.toml"), "run"])
        self.assertIn("Letzter Lauf", (self.cfg.paths.status / "status.txt").read_text(encoding="utf-8"))
        self.assertTrue((self.cfg.paths.status / "letzter_batch.png").is_file())
        backup = db.connect(self.cfg.paths.backup / "autoprint-backup.sqlite")
        self.assertEqual(backup.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)
        backup.close()
        self.assertFalse(str(self.cfg.paths.db).startswith(str(self.cfg.paths.store.parent)))


class UiTests(PipelineTestBase):
    """The printer PC interface (python -m autoprint ui)."""

    def setUp(self):
        super().setUp()
        import threading
        from autoprint import ui
        self.server = ui.make_server(self.dir / "config.toml", port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, path, body=None, headers=None):
        import urllib.error
        import urllib.request
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                raw = res.read()
                return res.status, (json.loads(raw) if "json" in res.headers["Content-Type"] else raw)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_status_after_a_scheduled_run(self):
        from autoprint import cli
        self.add_order(age_days=10)
        with mock.patch("sys.stdout"):
            cli.main(["--config", str(self.dir / "config.toml"), "run"])
        code, s = self.call("/api/status")
        self.assertEqual(code, 200)
        self.assertFalse(s["scheduler_late"])
        self.assertTrue(s["last_run_message"].startswith("Batch"))
        self.assertEqual(s["counts"]["canon-pro-luster"], {"printed": 1})
        batch = s["batches"][0]
        self.assertTrue(batch["preview"] and batch["pdf"])
        self.assertEqual(batch["items"], 1)
        code, png = self.call(f"/batch/{batch['batch_id']}/preview")
        self.assertEqual((code, png[:4]), (200, b"\x89PNG"))
        code, pdf = self.call(f"/batch/{batch['batch_id']}/pdf")
        self.assertEqual((code, pdf[:4]), (200, b"%PDF"))
        code, page = self.call("/")
        self.assertIn(b"Druck-PC", page)
        self.assertEqual(self.call("/api/log")[0], 200)
        self.assertTrue(self.call("/api/plan")[1]["lines"])

    def test_small_screen_styles_on_every_page(self):
        code, css = self.call("/klein.css")
        self.assertEqual(code, 200)
        self.assertIn(b"@media", css)
        for page in ("/", "/einlesen", "/station"):
            self.assertIn(b'href="/klein.css"', self.call(page)[1], page)

    def test_scheduler_late_without_runs(self):
        self.assertTrue(self.call("/api/status")[1]["scheduler_late"])

    def test_set_paper(self):
        code, res = self.call("/api/paper", {"paper": "hfa-photorag-308"})
        self.assertEqual(code, 200, res)
        self.assertEqual(planner.loaded_paper(self.cfg, self.conn), "hfa-photorag-308")
        self.assertEqual(self.call("/api/paper", {"paper": "gibts-nicht"})[0], 400)
        self.assertEqual(planner.loaded_paper(self.cfg, self.conn), "hfa-photorag-308")

    def test_unknown_batch_confirm_or_release(self):
        a = self.add_order()
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("abbruch", safe_to_retry=False)):
            runner.run_once(self.cfg, self.conn)
        s = self.call("/api/status")[1]
        self.assertEqual([h["item_id"] for h in s["held"]], [a])
        batch_id = s["batches"][0]["batch_id"]
        self.assertEqual(s["batches"][0]["status"], "unknown")
        code, res = self.call("/api/mark-printed", {"batch_id": batch_id})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.status(a), "printed")
        self.assertEqual(self.call("/api/mark-printed", {"batch_id": batch_id})[0], 400)   # only unknown ones
        self.assertEqual(self.call("/api/release", {"id": a})[0], 400)                     # nothing held

        b = self.add_order()
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("abbruch", safe_to_retry=False)):
            runner.run_once(self.cfg, self.conn)
        batch_id = self.conn.execute("SELECT batch_id FROM items WHERE item_id=?", (b,)).fetchone()[0]
        code, res = self.call("/api/release", {"id": batch_id})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.status(b), "queued")

    def test_refuses_other_sites_and_foreign_files(self):
        code, _ = self.call("/api/paper", {"paper": "hfa-photorag-308"}, {"Origin": "https://example.com"})
        self.assertEqual(code, 403)
        self.assertNotEqual(planner.loaded_paper(self.cfg, self.conn), "hfa-photorag-308")
        self.assertEqual(self.call("/vorschau/..%2Fconfig.toml")[0], 404)
        self.assertEqual(self.call("/batch/gibts-nicht/pdf")[0], 404)

    def test_job_runs_the_command_line(self):
        self.add_order(age_days=10)
        code, res = self.call("/api/job", {"kind": "run"})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.call("/api/job", {"kind": "preview"})[0], 400)    # one at a time
        for _ in range(600):
            job = self.call("/api/job")[1]
            if not job["running"]:
                break
            time.sleep(0.1)
        self.assertEqual(job["code"], 0, job["output"])
        self.assertIn("Batch", job["output"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM batches WHERE status='sent'").fetchone()[0], 1)
        self.assertEqual(self.call("/api/job", {"kind": "rm -rf"})[0], 400)

    def test_login_with_password(self):
        import urllib.error
        import urllib.request
        from autoprint import ui
        ui.set_password(self.cfg, "geheim1234")
        self.assertEqual(self.call("/api/status")[0], 401)
        self.assertEqual(self.call("/api/paper", {"paper": "hfa-photorag-308"})[0], 401)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.build_opener(NoRedirect).open(self.base + "/manuell")
        self.assertEqual(ctx.exception.code, 303)
        self.assertTrue(ctx.exception.headers["Location"].startswith("/login"))
        self.assertEqual(self.call("/login")[0], 200)

        self.assertEqual(self.call("/api/login", {"password": "falsch"})[0], 401)
        req = urllib.request.Request(self.base + "/api/login", data=json.dumps({"password": "geheim1234"}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as res:
            cookie = res.headers["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", res.headers["Set-Cookie"])
        code, s = self.call("/api/status", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertTrue(s["auth"]["password"])
        self.call("/api/logout", {}, headers={"Cookie": cookie})
        self.assertEqual(self.call("/api/status", headers={"Cookie": cookie})[0], 401)

    def test_too_many_wrong_passwords(self):
        from autoprint import ui
        ui.set_password(self.cfg, "geheim1234")
        with mock.patch("autoprint.ui.time.sleep"):
            for _ in range(5):
                self.call("/api/login", {"password": "falsch"})
            self.assertEqual(self.call("/api/login", {"password": "geheim1234"})[0], 429)

    def test_without_password_only_on_this_computer(self):
        from autoprint import ui
        self.assertTrue(ui.is_local("127.0.0.1") and ui.is_local("::1"))
        self.assertFalse(ui.is_local("192.168.1.20"))
        with mock.patch("autoprint.ui.is_local", return_value=False):
            self.assertEqual(self.call("/api/status")[0], 403)

    def test_station_over_http(self):
        from autoprint import manual, stock
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a4", 10)
        job = manual.new_job(self.cfg, "Event")
        p = EventTests.photo(self, job)
        manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "sheet", "w": 100, "h": 150, "copies": 2,
                                                         "format": "a4", "paper": "canon-pro-luster"})
        sid = manual.load_job(self.cfg, job["id"])["sheets"][0]["id"]
        [eid] = manual.release_sheets(self.cfg, job["id"], [sid])
        code, v = self.call("/api/station")
        self.assertEqual(code, 200, v)
        [e] = v["waiting"]
        self.assertEqual((e["id"], e["count"], e["kind"]), (eid, 2, "sheet"))
        self.assertIn("A4", e["load"]["text"])
        self.assertIsNone(e["stock"])
        self.assertEqual(self.call("/api/status")[1]["station_waiting"], 1)
        code, img = self.call(f"/station-thumb/{job['id']}/{p['id']}")
        self.assertEqual((code, img[:2]), (200, b"\xff\xd8"))
        code, r = self.call(f"/api/station/{eid}/confirm", {})
        self.assertEqual(code, 200, r)
        for _ in range(600):
            v = self.call("/api/station")[1]
            if not v["job"]["running"]:
                break
            time.sleep(0.1)
        self.assertEqual(v["job"]["code"], 0, v["job"]["output"])
        self.assertEqual([d["status"] for d in v["done"]], ["gedruckt"])
        self.assertEqual(manual.release_state(self.cfg, manual.load_job(self.cfg, job["id"]))[0]["status"], "gedruckt")
        self.assertEqual(self.call("/api/stock")[1]["papers"][0]["sheets"][0]["count"], 9)
        self.assertEqual(self.call("/api/station/xyz/confirm", {})[0], 400)
        code, r = self.call("/api/stock", {"kind": "roll", "paper": "canon-pro-luster", "m": "12.5", "new_roll": True})
        self.assertEqual(code, 400, r)                                             # a new roll needs its price
        code, r = self.call("/api/stock", {"kind": "roll", "paper": "canon-pro-luster", "m": "12.5", "new_roll": True, "chf": 90})
        self.assertEqual(code, 200, r)
        self.assertEqual(stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"], 12500)
        code, r = self.call("/api/paper", {"paper": "hfa-photorag-308", "roll_m": "8"})
        self.assertEqual(code, 200, r)
        self.assertIn("8.00 m", r["message"])


class EventTests(PipelineTestBase):
    """Events («Anlässe», manual.py): online layout, roll pool, releases, the station at the printer."""

    def photo(self, job, px=(1800, 1200), name="foto.jpg"):
        import io
        from autoprint import manual
        buf = io.BytesIO()
        Image.new("RGB", px, (200, 120, 40)).save(buf, "JPEG")
        data = buf.getvalue()
        return manual.add_photo(self.cfg, job["id"], name, io.BytesIO(data), len(data))

    def station(self):
        from autoprint import manual
        return manual.station_view(self.cfg, self.conn)

    def print_all(self):
        from autoprint import manual
        out = []
        for e in self.station()["waiting"]:
            manual.confirm(self.cfg, self.conn, e["id"])
            out.append(manual.print_entry(self.cfg, self.conn, e["id"]))
        return out

    def test_first_connections_at_the_same_time(self):
        """A page asks for several things at once: each column is added once, no request fails."""
        import sqlite3
        import threading
        from concurrent.futures import ThreadPoolExecutor
        path = self.dir / "alt.sqlite"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA)
        old.close()
        start = threading.Barrier(8)

        def first(_):
            start.wait()
            conn = db.connect(path)
            try:
                return "pack" in {r["name"] for r in conn.execute("PRAGMA table_info(purchases)")}
            finally:
                conn.close()
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(first, range(8))), [True] * 8)
        conn = db.connect(path)
        db.add_columns(conn, db.MIGRATIONS)
        conn.close()

    def test_roll_pool_collects_events_until_released(self):
        from autoprint import manual, stock
        a, b = manual.new_job(self.cfg, "Weihnachtsmarkt"), manual.new_job(self.cfg, "Jubiläum")
        pa, pb = self.photo(a), self.photo(b, px=(1200, 1800))
        job = manual.plan_photo(self.cfg, a["id"], pa["id"], {"kind": "roll", "w": 100, "h": 150, "copies": 6,
                                                              "paper": "canon-pro-luster"})
        self.assertEqual((job["pool"][0]["w"], job["pool"][0]["h"]), (150, 100))   # turned to the landscape photo
        manual.plan_photo(self.cfg, b["id"], pb["id"], {"kind": "roll", "w": 200, "h": 300, "copies": 2,
                                                        "paper": "canon-pro-luster"})
        manual.plan_photo(self.cfg, b["id"], pb["id"], {"kind": "roll", "w": 200, "h": 300, "paper": "hfa-photorag-308"})
        pool = {p["paper"]: p for p in manual.roll_pool(self.cfg)}
        self.assertEqual((pool["canon-pro-luster"]["prints"], len(pool["canon-pro-luster"]["jobs"])), (8, 2))
        self.assertGreater(pool["canon-pro-luster"]["length_mm"], 300)
        [shown] = pool["canon-pro-luster"]["layout"]
        self.assertEqual(len(shown["items"]), 8)
        self.assertAlmostEqual(shown["used"], (6 * 150 * 100 + 2 * 200 * 300) / (610 * shown["length_mm"]), 3)
        runner.run_once(self.cfg, self.conn)                       # the weekly runs leave the pool alone
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)

        eid = manual.release_roll(self.cfg, "canon-pro-luster", "Admin")
        self.assertTrue((self.cfg.paths.control / "manuell" / f"{eid}.json").is_file())
        self.assertEqual([p["paper"] for p in manual.roll_pool(self.cfg)], ["hfa-photorag-308"])
        with self.assertRaises(manual.ManualError):
            manual.release_roll(self.cfg, "canon-pro-luster")      # nothing waiting any more
        self.assertEqual(manual.release_state(self.cfg, manual.load_job(self.cfg, a["id"]))[0]["status"], "unterwegs")
        [e] = self.station()["waiting"]
        self.assertEqual((e["kind"], e["count"], e["load"]["change"]), ("roll", 8, False))
        [(plan, *_)] = manual._roll_plans(self.cfg, manual._queue_load(self.cfg)["entries"][0])   # printed as the page showed it
        lay = self.cfg.layout
        self.assertEqual([(i["x"], i["y"], i["w"], i["h"], i["rot"]) for i in shown["items"]],
                         [(round(p.x + lay.side_margin_mm, 1), round(p.y + lay.lead_margin_mm, 1), p.w, p.h, p.rotated)
                          for p in plan.packing.placements])
        self.assertEqual({(p["event"], p["copies"]) for p in e["prints"]}, {("Weihnachtsmarkt", 6), ("Jubiläum", 2)})
        self.assertFalse((self.cfg.paths.control / "manuell" / f"{eid}.json").exists())   # taken over
        self.assertEqual(manual.release_state(self.cfg, manual.load_job(self.cfg, a["id"]))[0]["status"], "wartet")
        before = stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"]
        self.print_all()
        rows = self.conn.execute("SELECT status, order_id, label FROM items").fetchall()
        self.assertEqual(len(rows), 8)
        self.assertEqual({r["order_id"] for r in rows}, {f"manuell-{a['id']}", f"manuell-{b['id']}"})
        self.assertEqual({r["status"] for r in rows}, {"printed"})
        self.assertIsNone(planner.plan(self.cfg, self.conn, datetime.now(timezone.utc), mode="all"))  # not queued
        length = self.conn.execute("SELECT SUM(length_mm) FROM batches WHERE batch_id LIKE '%anlass%'").fetchone()[0]
        self.assertAlmostEqual(stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"], before - length)
        self.assertEqual(manual.release_state(self.cfg, manual.load_job(self.cfg, b["id"]))[0]["status"], "gedruckt")
        # a reprint of an event print goes into the normal queue, and keeps the photo
        iid = self.conn.execute("SELECT item_id FROM items WHERE order_id=?", (f"manuell-{a['id']}",)).fetchone()[0]
        self.conn.execute("BEGIN")
        runner.create_reprint(self.conn, iid)
        self.conn.execute("COMMIT")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items WHERE status='queued'").fetchone()[0], 1)
        with self.assertRaises(manual.ManualError):
            manual.delete_job(self.cfg, self.conn, a["id"])

    def test_single_sheets_checks_release_and_sheet_stock(self):
        from autoprint import manual, stock
        job = manual.new_job(self.cfg, "A4")
        p = self.photo(job, px=(1200, 1800))
        job = manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "sheet", "w": 100, "h": 150, "copies": 3,
                                                               "format": "a4", "paper": "hfa-photorag-308"})
        self.assertEqual([len(s["items"]) for s in job["sheets"]], [2, 1])   # two 10x15 per A4, the third on a new sheet
        pg = manual.check(self.cfg, job)[0]["page"]
        self.assertEqual((pg["w"], pg["h"]), (210, 297))
        # bleed + crop marks (8 mm gap: 1 + 1 + 2 mm) inside the 3 mm the printer cannot print, the bottom 23 mm
        self.assertEqual((pg["x0"], pg["y0"], pg["x1"], pg["y1"]), (3 + 4, 3 + 4, 210 - 3 - 4, 297 - 23 - 4))
        sheets = job["sheets"]
        sheets[0]["items"][1].update(x=sheets[0]["items"][0]["x"], y=sheets[0]["items"][0]["y"] + 50)  # overlap
        sheets[1]["items"][0]["y"] = 200                                         # into the bottom margin
        job = manual.update(self.cfg, job["id"], {"sheets": sheets, "layout_rev": job["layout_rev"]})
        check = manual.check(self.cfg, job)
        self.assertIn("Zwei Drucke überlappen", check[0]["errors"])
        self.assertTrue(any("bedruckbaren" in e for e in check[1]["errors"]))
        with self.assertRaises(manual.Conflict):                                 # another device changed it meanwhile
            manual.update(self.cfg, job["id"], {"sheets": sheets, "layout_rev": job["layout_rev"] - 1})
        with self.assertRaises(manual.ManualError):
            manual.release_sheets(self.cfg, job["id"], [sheets[0]["id"]])
        job = manual.arrange(self.cfg, job["id"])
        self.assertEqual([len(s["items"]) for s in job["sheets"]], [2, 1])
        self.assertTrue(all(not c["errors"] for c in manual.check(self.cfg, job)))
        ids = [s["id"] for s in job["sheets"]]
        manual.release_sheets(self.cfg, job["id"], ids)
        with self.assertRaises(manual.ManualError):
            manual.release_sheets(self.cfg, job["id"], ids[:1])                  # already waiting at the printer
        waiting = self.station()["waiting"]
        self.assertEqual([e["sheet_no"] for e in waiting], [1, 2])               # in the order released
        self.assertIn("nicht eingetragen", waiting[0]["stock"])                  # no A4 PhotoRag entered yet
        with self.assertRaises(manual.ManualError):
            manual.confirm(self.cfg, self.conn, waiting[0]["id"])
        stock.set_sheets(self.cfg, self.conn, "hfa-photorag-308", "a4", 1)
        with mock.patch.object(backends, "send", wraps=backends.send) as send:
            manual.confirm(self.cfg, self.conn, waiting[0]["id"])
            manual.print_entry(self.cfg, self.conn, waiting[0]["id"])
        self.assertTrue(send.call_args.kwargs["sheet"])
        self.assertFalse(send.call_args.kwargs["borderless"])
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertEqual((batch["paper_id"], batch["status"], batch["medium"]), ("hfa-photorag-308", "sent", "sheet:a4"))
        from autoprint import stats
        month = stats.months(self.cfg, self.conn)[0]
        self.assertEqual((month["sheet"], month["sheets_used"][0]["format_name"], month["sheets_used"][0]["count"]),
                         (2, "A4", 1))
        self.assertEqual(len(json.loads(batch["layout"])["items"]), 2)
        self.assertIn("Nur noch 0 Blatt", self.station()["waiting"][0]["stock"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 1)
        self.assertEqual(manual.loaded_paper(self.cfg, self.conn), "canon-pro-luster")   # a sheet leaves the roll

    def test_failed_send_never_enters_the_queue(self):
        from autoprint import manual
        job = manual.new_job(self.cfg, "x")
        p = self.photo(job)
        manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "roll", "w": 100, "h": 150, "paper": "canon-pro-luster"})
        manual.release_roll(self.cfg, "canon-pro-luster")
        [e] = self.station()["waiting"]
        manual.confirm(self.cfg, self.conn, e["id"])
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("weg", safe_to_retry=False)):
            with self.assertRaises(manual.ManualError):
                manual.print_entry(self.cfg, self.conn, e["id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT status FROM batches").fetchone()[0], "unknown")
        self.assertEqual(manual.release_state(self.cfg, manual.load_job(self.cfg, job["id"]))[0]["status"], "unklar")
        self.assertEqual(manual.station_action(self.cfg, self.conn, e["id"], "done"), "Als gedruckt bestätigt")
        self.assertEqual(self.station()["done"][0]["status"], "gedruckt")
        # a failure that is safe to retry: back to waiting, then into the pool again from the online side
        manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "roll", "w": 100, "h": 150, "paper": "canon-pro-luster"})
        eid = manual.release_roll(self.cfg, "canon-pro-luster")
        [e] = self.station()["waiting"]
        manual.confirm(self.cfg, self.conn, e["id"])
        with mock.patch.object(backends, "send", side_effect=backends.SendFailed("Drucker aus", safe_to_retry=True)):
            with self.assertRaises(manual.ManualError):
                manual.print_entry(self.cfg, self.conn, e["id"])
        with self.assertRaises(manual.ManualError):
            manual.station_action(self.cfg, self.conn, e["id"], "cancel")       # not waiting: retry or give back online
        job = manual.back_to_pool(self.cfg, job["id"], eid)
        self.assertEqual([p_["release"] for p_ in job["pool"] if p_["photo"] == p["id"]][-1], None)

    def test_print_runs_wait_for_the_roll(self):
        from autoprint import stock
        self.add_order(w=300, h=400)
        stock.set_roll(self.cfg, self.conn, "canon-pro-luster", 1200)        # 1.2 m: the run would cut into the reserve
        message = runner.run_once(self.cfg, self.conn)
        self.assertIn("Wartet auf Papier", message)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT status FROM items").fetchone()[0], "queued")
        self.assertIn("Reserve", stock.blocked(self.conn)["message"])
        self.assertIn("Wartet auf Papier", runner.run_once(self.cfg, self.conn))   # tries again at every tick
        stock.set_roll(self.cfg, self.conn, "canon-pro-luster", 900, checked=True)  # someone measured 90 cm
        self.assertIsNone(stock.blocked(self.conn))
        message = runner.run_once(self.cfg, self.conn)
        self.assertIn("Batch", message)
        roll = stock.overview(self.cfg, self.conn)["papers"][0]["roll"]
        length = self.conn.execute("SELECT length_mm FROM batches").fetchone()[0]
        self.assertAlmostEqual(roll["remaining_mm"], 900 - length)
        self.assertIsNone(roll["checked_mm"])                                 # a check is good for one print
        self.add_order(w=100, h=150)
        self.assertIn("Wartet auf Papier", runner.run_once(self.cfg, self.conn))
        stock.set_roll(self.cfg, self.conn, "canon-pro-luster", 30_000, new_roll=True)
        self.assertIn("Batch", runner.run_once(self.cfg, self.conn))
        self.conn.execute("DELETE FROM stock")                                 # never entered: nothing printed
        self.add_order(w=100, h=150)
        self.assertIn("nicht eingetragen", runner.run_once(self.cfg, self.conn))

    def test_stock_from_the_admin_and_the_command_line(self):
        from autoprint import stock
        stock.request(self.cfg, {"kind": "roll", "paper": "hfa-photorag-308", "mm": 15000, "new_roll": True, "chf": 150, "by": "Admin"})
        stock.request(self.cfg, {"kind": "sheets", "paper": "hfa-photorag-308", "format": "a3plus", "count": 20, "add": True})
        with self.assertRaises(stock.StockError):
            stock.request(self.cfg, {"kind": "roll", "paper": "gibts-nicht", "mm": 1})
        self.assertEqual(len(stock.pending(self.cfg)), 2)
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(stock.pending(self.cfg), [])
        rag = next(p for p in stock.published(self.cfg)["papers"] if p["paper"] == "hfa-photorag-308")
        self.assertEqual((rag["roll"]["remaining_mm"], rag["sheets"][0]["count"]), (15000, 20))
        self.assertEqual(cli.main(["--config", str(self.dir / "config.toml"), "stock", "--sheets", "hfa-photorag-308",
                                   "a3plus", "-5", "--add"]), 0)
        self.assertEqual(stock.overview(self.cfg, self.conn)["papers"][1]["sheets"][0]["count"], 15)
        log = self.conn.execute("SELECT reason FROM stock_log ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.assertEqual(log, "Blätter dazu")

        # the list in «Lager»: several formats at once, counted or added; all or nothing
        counts = lambda: {x["format"]: x["count"] for x in stock.overview(self.cfg, self.conn)["papers"][1]["sheets"]}  # noqa: E731
        stock.request(self.cfg, {"kind": "sheet_counts", "paper": "hfa-photorag-308",
                                 "counts": {"a4": {"count": 50}, "15x20": {"count": 12}, "a3plus": {"count": 10, "add": True}}})
        runner.run_once(self.cfg, self.conn)
        self.assertEqual(counts(), {"a4": 50, "15x20": 12, "a3plus": 25})
        with self.assertRaises(stock.StockError):
            stock.apply(self.cfg, self.conn, {"kind": "sheet_counts", "paper": "hfa-photorag-308",
                                              "counts": {"a4": {"count": 5}, "15x20": {"count": -20, "add": True}}})
        with self.assertRaises(stock.StockError):
            stock.request(self.cfg, {"kind": "sheet_counts", "paper": "hfa-photorag-308", "counts": {"a4": {"count": "x"}}})
        self.assertEqual(counts(), {"a4": 50, "15x20": 12, "a3plus": 25})
        self.assertIn("15×20 cm (6×8″): 12", stock.apply(self.cfg, self.conn, {"kind": "sheet_counts", "paper": "hfa-photorag-308",
                                                                              "counts": {"15x20": {"count": 12}}}))
        spec = self.cfg.model.sheets
        self.assertEqual(manual_first_format := spec.formats[0].id, "15x20")
        self.assertTrue(all(f.width_mm >= spec.width_min_mm and f.width_mm * f.height_mm <= 420 * 594 for f in spec.formats))

    def test_borderless(self):
        from autoprint import manual, stock
        job = manual.new_job(self.cfg, "Randlos")
        p = self.photo(job, px=(3000, 2000))
        job = manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "sheet", "w": 210, "h": 297, "format": "a4",
                                                               "paper": "canon-pro-luster", "borderless": True})
        pg = manual.check(self.cfg, job)[0]["page"]
        self.assertEqual((pg["x0"], pg["y0"], pg["x1"], pg["y1"], pg["borderless"]), (0, 0, 210, 297, True))
        with self.assertRaises(manual.ManualError):                         # borderless on the roll: one side = roll width
            manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "roll", "w": 300, "h": 400, "borderless": True,
                                                            "paper": "canon-pro-luster"})
        manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "roll", "w": 610, "h": 400, "borderless": True,
                                                        "paper": "canon-pro-luster"})
        manual.release_roll(self.cfg, "canon-pro-luster")
        with mock.patch.object(backends, "send", wraps=backends.send) as send:
            self.print_all()
        self.assertTrue(send.call_args.kwargs["borderless"])
        batch = self.conn.execute("SELECT * FROM batches").fetchone()
        self.assertEqual(batch["length_mm"], 400)
        self.assertAlmostEqual(stock.overview(self.cfg, self.conn)["papers"][0]["roll"]["remaining_mm"], 100_000 - 400)

    def test_guests_hand_in_photos(self):
        import io
        from autoprint import manual, stock
        job = manual.new_job(self.cfg, "Fest")
        with self.assertRaises(manual.ManualError):
            manual.job_by_code(self.cfg, "ABCDEF")
        job = manual.set_submit(self.cfg, job["id"], {"open": True, "sizes": [[150, 100], [200, 150]], "papers": ["canon-pro-luster"]})
        code = job["submit"]["code"]
        st = lambda: stock.overview(self.cfg, self.conn)  # noqa: E731
        info = manual.guest_info(self.cfg, manual.job_by_code(self.cfg, code.lower()), overview=st())
        self.assertEqual((info["sizes"], [p["id"] for p in info["papers"]]), ([[100, 150], [150, 200]], ["canon-pro-luster", "hfa-photorag-308"]))
        self.assertEqual([p["ask"] for p in info["papers"]], [False, True])       # switched off, but in stock: ask
        self.assertEqual(manual.guest_info(self.cfg, job)["papers"], [])          # stock unknown: nothing offered
        with self.assertRaises(manual.ManualError):
            manual.new_submission(self.cfg, code, "  ")
        sub = manual.new_submission(self.cfg, code, "Anna", "für Oma")
        buf = io.BytesIO()
        Image.new("RGB", (1500, 1000)).save(buf, "JPEG")
        data = buf.getvalue()

        def add(**item):
            item = {"paper": "canon-pro-luster", "width_mm": 150, "height_mm": 100, "fit": "fill", **item}
            return manual.add_guest_photo(self.cfg, code, sub["id"], "a.jpg", io.BytesIO(data), len(data), item,
                                          overview=st())
        for bad in ({"width_mm": 700, "height_mm": 800}, {"width_mm": 40, "height_mm": 60}, {"paper": "gibt-es-nicht"}, {"border_mm": 45},
                    {"crop": {"x": 0.5, "y": 0, "w": 0.8, "h": 1}}, {"fit": "fit", "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}):
            with self.assertRaises(manual.ManualError):
                add(**bad)
        add(copies=3, border_mm=10, crop={"x": 0.1, "y": 0, "w": 0.8, "h": 0.9})   # landscape, as chosen
        add(width_mm=150, height_mm=200, fit="fit")                                  # portrait on a landscape photo
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a4", 20)
        job = manual.load_job(self.cfg, job["id"])
        box = manual.inbox(self.cfg, job, st())
        self.assertEqual([x["default"] for x in box], ["roll", "roll"])
        self.assertEqual([t["id"] for t in box[0]["targets"]], ["roll"])           # 10×15: too small for a sheet
        self.assertIn("sheet:a4", [t["id"] for t in box[1]["targets"]])            # 15×20: A4 sheets are in stock too
        job, problems = manual.assign(self.cfg, job["id"], {box[0]["photo"]: "roll", box[1]["photo"]: "sheet:a4"}, st())
        self.assertEqual(problems, [])
        self.assertEqual([(p["w"], p["h"], p["copies"], p["border_mm"], p["crop"]["x"]) for p in job["pool"]],
                         [(150, 100, 3, 10, 0.1)])
        self.assertEqual([(s["medium"]["format"], s["items"][0]["w"], s["items"][0]["h"]) for s in job["sheets"]],
                         [("a4", 150, 200)])
        self.assertEqual(manual.plan_submissions(self.cfg, job["id"], overview=st())[0]["pool"], job["pool"])  # only once

        # the prints come out with crop and border
        manual.release_roll(self.cfg, "canon-pro-luster")
        self.assertIn("1 Bogen gedruckt", self.print_all()[0])
        from autoprint import stats
        month = stats.months(self.cfg, self.conn)[0]
        self.assertEqual((month["events"], month["roll"], month["sizes"][0]["label"]), (3, 3, "10 × 15 cm"))
        row = self.conn.execute("SELECT border_mm, crop FROM items WHERE order_id = ?", (f"manuell-{job['id']}",)).fetchone()
        self.assertEqual((row["border_mm"], json.loads(row["crop"])["w"]), (10, 0.8))

        manual.set_submit(self.cfg, job["id"], {"open": False})
        with self.assertRaises(manual.ManualError):
            manual.new_submission(self.cfg, code, "Ben")
        with self.assertRaises(manual.ManualError):                               # printed: stays
            manual.remove_submission(self.cfg, job["id"], sub["id"])

    def guest_print(self, code, sub, **item):
        import io
        from autoprint import manual, stock
        buf = io.BytesIO()
        Image.new("RGB", (3000, 2000)).save(buf, "JPEG")
        buf.seek(0)
        return manual.add_guest_photo(self.cfg, code, sub, "a.jpg", buf, len(buf.getvalue()),
                                      {"paper": "hfa-photorag-308", "width_mm": 300, "height_mm": 200, "fit": "fill", **item},
                                      overview=stock.overview(self.cfg, self.conn))["id"]

    def test_guests_ask_for_papers_switched_off(self):
        from autoprint import manual, stock
        st = stock.overview(self.cfg, self.conn)
        jid = manual.new_job(self.cfg, "Fest")["id"]
        with self.assertRaises(manual.ManualError):
            manual.set_submit(self.cfg, jid, {"papers": []})
        code = manual.set_submit(self.cfg, jid, {"open": True, "sizes": [[200, 300]], "papers": ["canon-pro-luster"]})["submit"]["code"]
        sub = manual.new_submission(self.cfg, code, "Anna")["id"]
        a, b = self.guest_print(code, sub), self.guest_print(code, sub)
        answers = lambda: [r["answer"] for r in manual.guest_requests(self.cfg, code, sub)]  # noqa: E731
        self.assertEqual(answers(), ["open", "open"])
        self.assertEqual(manual.guest_requests(self.cfg, code, "sfremd"), [])
        job, problems = manual.assign(self.cfg, jid, {a: "roll"}, st)              # not without a yes
        self.assertEqual((job["pool"], len(problems)), ([], 1))
        self.assertEqual(manual.plan_submissions(self.cfg, jid, overview=st)[0]["pool"], [])
        manual.answer_request(self.cfg, jid, a, True)
        manual.answer_request(self.cfg, jid, b, False)
        manual.set_submit(self.cfg, jid, {"open": False})
        self.assertEqual(answers(), ["yes", "no"])
        job, problems = manual.plan_submissions(self.cfg, jid, overview=st)
        self.assertEqual(([p["photo"] for p in job["pool"]], problems), ([a], []))
        with self.assertRaises(manual.ManualError):                               # already on the roll
            manual.answer_request(self.cfg, jid, a, False)
        manual.answer_request(self.cfg, jid, b, True)                              # changed their mind
        self.assertEqual(len(manual.plan_submissions(self.cfg, jid, overview=st)[0]["pool"]), 2)
        # the admin's own photos only on papers that are on; what is planned stays editable
        own = self.photo(manual.load_job(self.cfg, jid))
        req = {"kind": "roll", "w": 200, "h": 300, "fit": "fill"}
        with self.assertRaises(manual.ManualError):
            manual.plan_photo(self.cfg, jid, own["id"], {**req, "paper": "hfa-photorag-308"})
        manual.plan_photo(self.cfg, jid, own["id"], {**req, "paper": "canon-pro-luster"})

    def test_guest_prints_go_to_roll_or_sheets_by_themselves(self):
        from autoprint import manual, stock
        view = lambda: stock.overview(self.cfg, self.conn)  # noqa: E731
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a4", 20)
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a3plus", 5)
        jid = manual.new_job(self.cfg, "Fest")["id"]
        code = manual.set_submit(self.cfg, jid, {"open": True, "sizes": [[150, 200]], "kind": "ask"})["submit"]["code"]
        sub = manual.new_submission(self.cfg, code, "Anna")["id"]
        a = self.guest_print(code, sub, paper="canon-pro-luster", width_mm=200, height_mm=150)
        b = self.guest_print(code, sub, width_mm=200, height_mm=150)                # Photo Rag: only the roll
        job = manual.auto_assign(self.cfg, jid, view())
        self.assertEqual([p["photo"] for p in job["pool"]], [b])                    # the other could go both ways
        self.assertEqual([x["photo"] for x in manual.inbox(self.cfg, job, view())], [a])
        manual.set_submit(self.cfg, jid, {"kind": "roll"})
        rev = manual.load_job(self.cfg, jid)["layout_rev"]
        job = manual.auto_assign(self.cfg, jid, view())
        self.assertEqual(([p["photo"] for p in job["pool"]], job["layout_rev"]), ([b, a], rev))   # open pages stay valid
        # changing or removing one row leaves prints alone that came in meanwhile
        first, second = job["pool"]
        job = manual.update(self.cfg, jid, {"pool": [{"id": first["id"], "copies": 4}], "pool_remove": []})
        self.assertEqual([p["copies"] for p in job["pool"]], [4, 1])
        job = manual.update(self.cfg, jid, {"pool": [], "pool_remove": [first["id"]]})
        self.assertEqual([p["id"] for p in job["pool"]], [second["id"]])
        # over to sheets: the smallest in stock, and back
        job = manual.move_item(self.cfg, jid, second["id"], {"kind": "sheet"}, view())
        self.assertEqual((job["pool"], [s["medium"]["format"] for s in job["sheets"]]), ([], ["a4"]))
        job = manual.move_item(self.cfg, jid, job["sheets"][0]["items"][0]["id"], {"kind": "roll"}, view())
        self.assertEqual([p["paper"] for p in job["pool"]], ["canon-pro-luster"])

    def test_switch_between_roll_and_sheet(self):
        from autoprint import manual, stock
        view = lambda: stock.overview(self.cfg, self.conn)  # noqa: E731
        jid = manual.new_job(self.cfg, "Fest")["id"]
        code = manual.set_submit(self.cfg, jid, {"open": True, "sizes": [[150, 200]]})["submit"]["code"]
        sub = manual.new_submission(self.cfg, code, "Anna")["id"]
        self.guest_print(code, sub, paper="canon-pro-luster", width_mm=200, height_mm=150, copies=3)
        job = manual.auto_assign(self.cfg, jid, view())
        pid = job["pool"][0]["id"]
        self.assertEqual(manual.view(self.cfg, job, overview=view())["switches"], {})      # no sheets of this paper
        with self.assertRaises(manual.ManualError):
            manual.move_item(self.cfg, jid, pid, {"kind": "sheet"}, view())
        self.assertEqual(manual.load_job(self.cfg, jid)["pool"][0]["copies"], 3)            # nothing lost
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a4", 5)
        self.assertIn("A4", manual.view(self.cfg, job, overview=view())["switches"][pid])
        job = manual.move_item(self.cfg, jid, pid, {"kind": "sheet", "copies": 1}, view())  # just one of them
        on_sheet = [i for s in job["sheets"] for i in s["items"]]
        self.assertEqual((job["pool"][0]["copies"], [(i["w"], i["h"]) for i in on_sheet]), (2, [(200, 150)]))
        self.assertEqual(manual.view(self.cfg, job, overview=view())["switches"][on_sheet[0]["id"]], "Rolle")
        job = manual.move_item(self.cfg, jid, on_sheet[0]["id"], {"kind": "roll"}, view())  # back: one row, no empty sheet
        self.assertEqual(([p["copies"] for p in job["pool"]], job["sheets"]), ([3], []))
        job = manual.move_item(self.cfg, jid, job["pool"][0]["id"], {"kind": "sheet"}, view())
        self.conn.execute("DELETE FROM stock WHERE format = ''")
        iid = job["sheets"][0]["items"][0]["id"]
        self.assertNotIn(iid, manual.view(self.cfg, job, overview=view())["switches"])
        with self.assertRaises(manual.ManualError):                                          # no roll
            manual.move_item(self.cfg, jid, iid, {"kind": "roll"}, view())

    def test_crop_and_border_survive_changes(self):
        from autoprint import manual, stock
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a4", 20)
        st = stock.overview(self.cfg, self.conn)
        jid = manual.new_job(self.cfg, "Fest")["id"]
        code = manual.set_submit(self.cfg, jid, {"open": True, "sizes": [[150, 200]]})["submit"]["code"]
        sub, crop = manual.new_submission(self.cfg, code, "Anna")["id"], {"x": 0.2, "y": 0.1, "w": 0.6, "h": 0.6}
        look = dict(paper="canon-pro-luster", width_mm=200, height_mm=150, border_mm=10, crop=crop)
        a, b = self.guest_print(code, sub, **look), self.guest_print(code, sub, **look)
        moved = {"x": 0.3, "y": 0.2, "w": 0.5, "h": 0.5}
        job = manual.set_crop(self.cfg, jid, a, {"crop": moved, "w": 150, "h": 200})  # in the inbox, turned
        self.assertEqual([(p["request"]["crop"], p["request"]["w"]) for p in job["photos"]], [(moved, 150), (crop, 200)])
        job, problems = manual.assign(self.cfg, jid, {a: "sheet:a4", b: "roll"}, st)
        self.assertEqual(problems, [])
        with self.assertRaises(manual.ManualError):                               # assigned: no longer in the inbox
            manual.set_crop(self.cfg, jid, a, {"crop": crop})
        plain = lambda i: {k: v for k, v in i.items() if k not in ("crop", "border_mm")}  # noqa: E731
        sheets = [{**s, "items": [{**plain(i), "x": i["x"] + 5} for i in s["items"]]} for s in job["sheets"]]
        job = manual.update(self.cfg, jid, {"sheets": sheets, "layout_rev": job["layout_rev"]})
        item = job["sheets"][0]["items"][0]
        self.assertEqual((item["crop"], item["border_mm"]), (moved, 10))
        job = manual.set_crop(self.cfg, jid, item["id"], {"crop": crop})
        self.assertEqual(job["sheets"][0]["items"][0]["crop"], crop)
        job = manual.set_crop(self.cfg, jid, job["pool"][0]["id"], {"crop": moved})
        self.assertEqual((job["pool"][0]["crop"], job["pool"][0]["border_mm"]), (moved, 10))
        for bad in ({"crop": {"x": 0.9, "y": 0, "w": 0.5, "h": 1}}, {"crop": moved, "w": 300, "h": 400}):
            with self.assertRaises(manual.ManualError):
                manual.set_crop(self.cfg, jid, item["id"], bad)
        sheets = [{**s, "items": [{**plain(i), "fit": "fit"} for i in s["items"]]} for s in job["sheets"]]
        job = manual.update(self.cfg, jid, {"sheets": sheets, "layout_rev": job["layout_rev"]})
        self.assertIsNone(job["sheets"][0]["items"][0].get("crop"))                # the whole picture: no crop

    def test_capacity(self):
        from autoprint import manual, stock
        self.conn.execute("DELETE FROM stock")
        stock.set_roll(self.cfg, self.conn, "canon-pro-luster", 11_000)            # 1 m of it is the reserve
        stock.set_sheets(self.cfg, self.conn, "canon-pro-luster", "a3plus", 5)
        cap = manual.capacity(self.cfg, stock.overview(self.cfg, self.conn))
        self.assertEqual([c["paper"] for c in cap], ["canon-pro-luster"])
        size = next(s for s in cap[0]["sizes"] if (s["w"], s["h"]) == (200, 300))
        self.assertEqual(size["roll"], int(10_000 * 610 * 0.7 // (208 * 308)))
        self.assertEqual(size["sheet"], 5 * manual.sheet_fits(self.cfg, "canon-pro-luster", "a3plus", 200, 300))

    def test_guests_get_only_what_is_in_stock(self):
        import io
        from autoprint import config, manual, stock
        config.write_online_papers(self.cfg, {"baryta-a": {"name": "Baryta Blatt", "roll_width_mm": 0, "intern": True}})
        self.cfg = config.load(self.dir / "config.toml")
        self.assertFalse(self.cfg.papers["baryta-a"].roll)
        self.assertEqual(self.cfg.papers["baryta-a"].source, "online")
        job = manual.new_job(self.cfg, "Vernissage")
        job = manual.set_submit(self.cfg, job["id"], {"open": True, "sizes": [[100, 150], [150, 200], [200, 300], [400, 500]]})
        st = lambda: stock.overview(self.cfg, self.conn)  # noqa: E731
        offer = lambda: {p["id"]: p["sizes"] for p in manual.guest_info(self.cfg, job, overview=st())["papers"]}  # noqa: E731
        self.assertNotIn("baryta-a", offer())                                     # no sheets yet
        self.assertEqual(offer()["canon-pro-luster"], [0, 1, 2, 3])                # the roll takes every size
        self.assertEqual(next(p for p in st()["papers"] if p["paper"] == "baryta-a")["state"], "blatt")
        with self.assertRaises(stock.StockError):
            stock.set_roll(self.cfg, self.conn, "baryta-a", 10_000)
        with self.assertRaises(manual.ManualError):                               # no roll: no pool
            manual.add_to_pool(self.cfg, manual.load_job(self.cfg, job["id"]), self.photo(job), 100, 150, "baryta-a")
        stock.set_sheets(self.cfg, self.conn, "baryta-a", "a4", 10)
        stock.set_sheets(self.cfg, self.conn, "baryta-a", "a3plus", 2)
        self.assertEqual(offer()["baryta-a"], [1, 2])          # 10×15 below the smallest sheet, 40×50 on none
        stock.set_sheets(self.cfg, self.conn, "baryta-a", "a3plus", 0)
        self.assertEqual(offer()["baryta-a"], [1])                                 # 20×30 needed the A3+ sheets
        stock.set_roll(self.cfg, self.conn, "canon-pro-luster", 500)               # roll in the reserve
        self.assertNotIn("canon-pro-luster", offer())

        code = job["submit"]["code"]
        sub = manual.new_submission(self.cfg, code, "Mia")
        buf = io.BytesIO()
        Image.new("RGB", (1000, 1500)).save(buf, "JPEG")
        data = buf.getvalue()
        manual.add_guest_photo(self.cfg, code, sub["id"], "m.jpg", io.BytesIO(data), len(data),
                               {"paper": "baryta-a", "width_mm": 150, "height_mm": 200, "copies": 2}, overview=st())
        with self.assertRaises(manual.ManualError):                               # below the smallest sheet
            manual.add_guest_photo(self.cfg, code, sub["id"], "m.jpg", io.BytesIO(data), len(data),
                                   {"paper": "baryta-a", "width_mm": 100, "height_mm": 150}, overview=st())
        box = manual.inbox(self.cfg, manual.load_job(self.cfg, job["id"]), st())
        self.assertEqual(([t["id"] for t in box[0]["targets"]], box[0]["default"]), (["sheet:a4"], "sheet:a4"))
        job, problems = manual.plan_submissions(self.cfg, job["id"], overview=st())
        self.assertEqual(problems, [])
        self.assertEqual([(s["medium"]["paper"], s["medium"]["format"], len(s["items"])) for s in job["sheets"]],
                         [("baryta-a", "a4", 1), ("baryta-a", "a4", 1)])

    def test_preview_and_cleanup(self):
        from autoprint import cleanup, manual
        job = manual.new_job(self.cfg, "Vorschau")
        p = self.photo(job)
        job = manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "sheet", "w": 130, "h": 180, "format": "a4",
                                                               "paper": "canon-pro-luster"})
        pdf = manual.preview(self.cfg, job["id"], job["sheets"][0]["id"])
        self.assertTrue(pdf.is_file())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        old = time.time() - 70 * 86400
        os.utime(self.cfg.paths.manual / job["id"] / "job.json", (old, old))
        cleanup.run(self.cfg, self.conn)
        self.assertFalse((self.cfg.paths.manual / job["id"]).exists())

    def test_too_big_and_bad_files(self):
        import io
        from autoprint import manual
        job = manual.new_job(self.cfg, "x")
        p = self.photo(job)
        with self.assertRaises(manual.ManualError):
            manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "sheet", "w": 300, "h": 400, "format": "a4",
                                                            "paper": "canon-pro-luster"})
        with self.assertRaises(manual.ManualError):
            manual.plan_photo(self.cfg, job["id"], p["id"], {"kind": "roll", "w": 700, "h": 900, "paper": "canon-pro-luster"})
        self.assertEqual(manual.load_job(self.cfg, job["id"])["pool"], [])
        with self.assertRaises(manual.ManualError):
            manual.add_photo(self.cfg, job["id"], "x.jpg", io.BytesIO(b"kaputt"), 6)
        with self.assertRaises(manual.ManualError):
            manual.add_photo(self.cfg, job["id"], "x.exe", io.BytesIO(b"MZ"), 2)
        with self.assertRaises(manual.ManualError):
            manual.load_job(self.cfg, "../../etc")


class PlannerTests(PipelineTestBase):
    def test_full_batch_leaves_rest_queued(self):
        for _ in range(12):
            self.add_order(w=600, h=400)
        intake.run(self.cfg, self.conn)
        plan = planner.plan(self.cfg, self.conn, mode="run")
        self.assertLessEqual(plan.length_mm, self.cfg.layout.max_length_mm)
        self.assertGreater(plan.left_over, 0)

    def test_full_run_prints_further_batches(self):
        for _ in range(12):
            self.add_order(w=600, h=400)
        self.assertEqual(runner.run_once(self.cfg, self.conn).count("Batch "), 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items WHERE status='queued'").fetchone()[0], 0)

    def test_pickup_dates_decide_what_is_due(self):
        self.weekly()
        now = datetime.now(timezone.utc)
        soon = (now.date() + timedelta(days=4)).isoformat()
        later = (now.date() + timedelta(days=30)).isoformat()
        far = self.add_order(w=600, h=400, due=later)
        urgent = self.add_order(w=600, h=400, due=soon)                      # arrives last
        intake.run(self.cfg, self.conn)
        plan = planner.plan(self.cfg, self.conn, now, mode="run", next_run=now + timedelta(days=7))
        self.assertEqual(plan.item_ids[0], urgent)                           # most urgent first
        self.assertNotIn(far, plan.item_ids)                                 # last later one is kept
        self.assertIsNone(planner.plan(self.cfg, self.conn, now, mode="safety", next_run=now + timedelta(days=1)))
        safety = planner.plan(self.cfg, self.conn, now, mode="safety", next_run=now + timedelta(days=7))
        self.assertEqual(safety.item_ids, [urgent])

        bad = self.add_order(due="bald")
        self.assertEqual(intake.run(self.cfg, self.conn).rejected[0][0], f"{bad}.json")

    def test_paper_change_warning(self):
        soon = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
        self.add_order(paper="hfa-photorag-308", due=soon)
        self.weekly()
        intake.run(self.cfg, self.conn)
        need = planner.paper_change_needed(self.cfg, self.conn)
        self.assertEqual([(n["paper_id"], n["due"]) for n in need], [("hfa-photorag-308", soon)])
        self.assertIn("PAPIER WECHSELN", cli.status_text(self.cfg, self.conn))


if __name__ == "__main__":
    unittest.main()
