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
