"""File formats, colour spaces and the import at the printer PC."""
from __future__ import annotations

import io
import json
import struct
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from PIL import Image, ImageCms

from autoprint import cli, colorpipe, ingest, intake, runner
from tests.test_autoprint import PipelineTestBase

SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def psd(size=(40, 30), rgb=(200, 100, 50)) -> bytes:
    """The smallest flat RGB Photoshop file (Pillow cannot write PSD)."""
    w, h = size
    head = struct.pack(">4sH6sHIIHH", b"8BPS", 1, bytes(6), 3, h, w, 8, 3)
    return head + bytes(12) + struct.pack(">H", 0) + b"".join(bytes([c]) * (w * h) for c in rgb)


def camera_exif() -> bytes:
    """EXIF of a camera set to Adobe RGB (Pillow does not write the interoperability part)."""
    entry = lambda tag, kind, n, value: struct.pack(">HHI", tag, kind, n) + value  # noqa: E731
    ifd0 = struct.pack(">H", 1) + entry(0x8769, 4, 1, struct.pack(">I", 26)) + bytes(4)
    exif = (struct.pack(">H", 2) + entry(0xA001, 3, 1, struct.pack(">HH", 0xFFFF, 0))
            + entry(0xA005, 4, 1, struct.pack(">I", 56)) + bytes(4))
    interop = struct.pack(">H", 1) + entry(1, 2, 4, b"R03\0") + bytes(4)
    return b"Exif\0\0MM\0*" + struct.pack(">I", 8) + ifd0 + exif + interop


class ColorTests(PipelineTestBase):
    def save(self, name, img, fmt, **kw):
        path = self.dir / name
        img.save(path, fmt, **kw)
        return path

    def near(self, a, b, tolerance=3):
        self.assertTrue(all(abs(x - y) <= tolerance for x, y in zip(a, b)), f"{a} != {b}")

    def test_every_format_opens(self):
        color = (200, 100, 50)
        img = Image.new("RGB", (40, 30), color)
        writers = {"JPEG": "JPEG", "TIFF": "TIFF", "PNG": "PNG", "HEIC": "HEIF", "WebP": "WEBP", "AVIF": "AVIF",
                   "JPEG 2000": "JPEG2000"}
        for name in colorpipe.available():
            path = self.dir / f"bild{colorpipe.FORMATS[name][1][0]}"
            if name == "PSD":
                path.write_bytes(psd())
            else:
                img.save(path, writers[name], quality=95)
            small, info = colorpipe.preview(path, 20)
            self.assertEqual((info.width, info.height, max(small.size)), (40, 30, 20), name)
            self.near(small.getpixel((5, 5)), color, 6)
        self.assertIn("HEIC", colorpipe.available(), "pillow-heif fehlt (requirements.txt)")

    def test_only_known_formats_whatever_the_name_says(self):
        path = self.dir / "falsch.jpg"
        Image.new("RGB", (40, 30)).save(path, "EPS")             # would start Ghostscript
        with self.assertRaises(Exception):
            colorpipe.probe(path)

    def test_adobe_rgb_noted_by_the_camera(self):
        path = self.save("kamera.jpg", Image.new("RGB", (40, 30), (200, 100, 50)), "JPEG", exif=camera_exif(), quality=100)
        small, info = colorpipe.preview(path, 20)
        self.assertIn("Adobe RGB", info.color)
        self.near(small.getpixel((3, 3)), (227, 100, 42), 4)      # more saturated than read as sRGB
        plain = self.save("ohne.jpg", Image.new("RGB", (40, 30), (200, 100, 50)), "JPEG", quality=100)
        self.assertEqual(colorpipe.probe(plain).color, "sRGB angenommen")

    def test_grey_lab_and_transparent_images(self):
        cases = {
            "grau_srgb.tif": (Image.new("L", (40, 30), 128), {"icc_profile": SRGB}, (128,) * 3),
            "grau16.tif": (Image.new("I;16", (40, 30), 128 * 256), {}, (128,) * 3),
            "alpha.png": (Image.new("LA", (40, 30), (0, 0)), {}, (255,) * 3),
            "farbe_alpha.png": (Image.new("RGBA", (40, 30), (200, 100, 50, 255)), {"icc_profile": SRGB}, (200, 100, 50)),
            "lab.tif": (Image.new("LAB", (40, 30), (255, 128, 128)), {}, (255,) * 3),
        }
        for name, (img, kw, expected) in cases.items():
            path = self.save(name, img, "PNG" if name.endswith("png") else "TIFF", **kw)
            small, _ = colorpipe.preview(path, 20)
            self.assertEqual(small.mode, "RGB")
            self.near(small.getpixel((3, 3)), expected)

    def test_refused_with_a_reason(self):
        cmyk = self.save("cmyk.tif", Image.new("CMYK", (40, 30)), "TIFF", icc_profile=SRGB)  # not its profile
        hdr = self.save("hdr.tif", Image.new("F", (40, 30)), "TIFF")
        for path, text in ((cmyk, "CMYK"), (hdr, "HDR")):
            with self.assertRaisesRegex(colorpipe.ColorError, text):
                colorpipe.probe(path)

    def test_preview_of_rotated_jpeg(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        path = self.save("quer.jpg", Image.new("RGB", (4000, 3000)), "JPEG", exif=exif)
        small, info = colorpipe.preview(path, 300)
        self.assertEqual((info.width, info.height), (3000, 4000))
        self.assertEqual(small.size, (225, 300))


class IngestTests(PipelineTestBase):
    CHOICE = {"paper": "canon-pro-luster", "width_mm": 200, "height_mm": 300, "border_mm": 0, "copies": 2, "label": "Anna"}

    def photo(self, name="a.jpg", px=(3000, 2000), fmt="JPEG"):
        self.cfg.paths.ingest.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", px, (120, 90, 60)).save(self.cfg.paths.ingest / name, fmt)
        return name

    def test_from_folder_to_print(self):
        self.photo("a.jpg")
        self.photo("b.heic", fmt="HEIF")
        self.photo("klein.jpg", px=(300, 200))
        (self.cfg.paths.ingest / "notiz.txt").write_text("x")
        self.assertEqual([f["name"] for f in ingest.files(self.cfg)], ["a.jpg", "b.heic", "klein.jpg"])
        r = ingest.enqueue(self.cfg, self.conn, ["a.jpg", "b.heic", "klein.jpg", "../config.toml"], self.CHOICE)
        self.assertEqual(len(r["items"]), 2)
        self.assertIn("Auflösung", r["problems"][0]["error"])
        self.assertIn("liegt nicht", r["problems"][1]["error"])
        self.assertEqual([f["name"] for f in ingest.files(self.cfg)], ["klein.jpg"])     # the refused one stays
        self.assertEqual(ingest.waiting(self.cfg), 2)
        self.assertIn("Batch ", runner.run_once(self.cfg, self.conn))
        rows = self.conn.execute("SELECT * FROM items ORDER BY item_id").fetchall()
        self.assertEqual({r["status"] for r in rows}, {"printed"})
        self.assertEqual(len(rows), 4)                                                   # 2 photos, 2 copies
        self.assertEqual((rows[0]["width_mm"], rows[0]["height_mm"], rows[0]["label"]), (300, 200, "Anna"))
        from autoprint import stats
        self.assertEqual(stats.months(self.cfg, self.conn)[0]["local"], 4)

    def test_crop_chosen_by_hand(self):
        for n in "abc":
            self.photo(f"{n}.jpg")
        crop = {"x": 0.3, "y": 0.0, "w": 0.4, "h": 0.9}
        looks = {"a.jpg": {"crop": crop, "width_mm": 200, "height_mm": 300},       # portrait from a landscape photo
                 "b.jpg": {"crop": crop, "width_mm": 400, "height_mm": 300}}       # not the chosen size
        r = ingest.enqueue(self.cfg, self.conn, ["a.jpg", "b.jpg", "c.jpg"], {**self.CHOICE, "copies": 1, "looks": looks})
        self.assertEqual([p["name"] for p in r["problems"]], ["b.jpg"])
        self.assertEqual(len(intake.run(self.cfg, self.conn).accepted), 2)
        rows = {r["width_mm"]: r["crop"] for r in self.conn.execute("SELECT * FROM items")}
        self.assertEqual(json.loads(rows[200]), crop)
        self.assertIsNone(rows[300])                                               # c: turned to the photo, centred

    def test_command_keeps_the_originals(self):
        stick = self.dir / "stick"
        stick.mkdir()
        for n in "ab":
            Image.new("RGB", (3000, 2000)).save(stick / f"{n}.jpg")
        config = str(self.dir / "config.toml")
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            code = cli.main(["--config", config, "import", str(stick), "--paper", "canon-pro-luster", "--size", "20x30"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(len(list(stick.glob("*.jpg"))), 2)
        self.assertEqual(len(intake.run(self.cfg, self.conn).accepted), 2)

    def test_page(self):
        import threading
        from autoprint import ui
        server = ui.make_server(self.dir / "config.toml", port=0)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def call(path, data=None, method=None, headers=None):
            body = json.dumps(data).encode() if isinstance(data, dict) else data
            req = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    raw = res.read()
                    return res.status, json.loads(raw) if "json" in res.headers["Content-Type"] else raw
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())
        try:
            self.assertEqual(call("/einlesen")[0], 200)
            buf = io.BytesIO()
            Image.new("RGB", (3000, 2000)).save(buf, "JPEG")
            put = lambda name, data=buf.getvalue(), **kw: call(  # noqa: E731
                "/api/einlesen?name=" + urllib.parse.quote(name), data, "PUT", **kw)
            self.assertEqual(put("Tür.jpg"), (200, {"name": "Tür.jpg"}))
            self.assertEqual(put("Tür.jpg")[1]["name"], "Tür (2).jpg")                  # nothing is overwritten
            self.assertEqual(put("../../x.jpg")[1]["name"], "x.jpg")                    # stays in the folder
            self.assertEqual(put("a.exe")[0], 400)
            self.assertEqual(put("kaputt.jpg", b"kein Bild")[0], 400)
            self.assertEqual(put("b.jpg", headers={"Origin": "http://boese.example"})[0], 403)
            listed = call("/api/einlesen")[1]
            self.assertEqual([f["name"] for f in listed["files"]], ["Tür (2).jpg", "Tür.jpg", "x.jpg"])
            self.assertEqual(call("/einlesen-thumb/" + urllib.parse.quote("Tür.jpg"))[1][:2], b"\xff\xd8")
            self.assertEqual(call("/einlesen-thumb/" + urllib.parse.quote("../autoprint.sqlite", safe=""))[0], 400)
            r = call("/api/einlesen", {"names": ["x.jpg"], **self.CHOICE})[1]
            self.assertEqual((len(r["items"]), r["problems"]), (1, []))
            self.assertEqual(call("/api/einlesen/entfernen", {"names": ["Tür.jpg"]})[0], 200)
            self.assertEqual(len(call("/api/einlesen")[1]["files"]), 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
