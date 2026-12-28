#!/usr/bin/env python3
"""Fetch the paper makers' ICC profiles and media files (.am1x) for the papers in the catalogue.

    ~/.venvs/autoprint/bin/python tools/profile_holen.py

They go to profile/hersteller/ in the shared folder; the admin copies them to a paper when it is added
from the catalogue. The files belong to the makers: never commit them. What to fetch is in
printers/<model>/papierprofile.toml. Files that are there already are not fetched again.
"""
import io
import os
import re
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoprint import catalog, colorpipe, config, media  # noqa: E402

HAHNEMUEHLE = "https://www.hahnemuehle.com/de/icc-download/dl/{}.icc"
ILFORD = "https://ilford.com/ilford-profiles/"


def get(url: str, form: list | None = None) -> bytes:
    data = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data, {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def main() -> int:
    cfg = config.load(Path(os.environ.get("AUTOPRINT_CONFIG", "config.toml")))
    maker, folder = catalog.maker_files(cfg), catalog.library(cfg)
    wanted = {p[k] for p in maker["papers"].values() for k in ("icc", "media_file") if k in p}
    missing = {n for n in wanted if not (folder / n).is_file()}
    print(f"{len(wanted) - len(missing)} von {len(wanted)} Dateien sind schon da ({folder})")
    folder.mkdir(parents=True, exist_ok=True)

    def unpack(content: bytes) -> None:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            for entry in z.infolist():
                name = entry.filename.replace("\\", "/").rsplit("/", 1)[-1]
                if name not in missing or not 0 < entry.file_size <= media.MAX_FILE_BYTES:
                    continue
                data = z.read(entry)
                if name.endswith(".icc"):
                    colorpipe.check_profile(data, cfg.model.name)
                tmp = folder / (name + ".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, folder / name)
                missing.discard(name)
                print("  geholt:", name, flush=True)

    def attempt(label: str, fetch) -> None:
        try:
            unpack(fetch())
        except (OSError, zipfile.BadZipFile, colorpipe.ColorError) as exc:
            print(f"  {label}: {exc}")

    for name, number in maker.get("hahnemuehle", {}).items():
        if name in missing:
            attempt(name, lambda n=number: get(HAHNEMUEHLE.format(n)))

    def ilford(model: str) -> bytes:
        page = get(ILFORD + "multi-load-selected-profiles-via-ajax.php",
                   [("paper_select", "galerie"), ("brand_select", "canon"), ("model_select", model)]).decode("utf-8", "replace")
        rows = [(n, i) for n, i in re.findall(r"<td>([^<]+\.(?:icc|am1x))</td>.*?value='(\d+)' id=", page, re.S) if n in missing]
        if not rows:
            raise OSError("keine passenden Dateien auf der Seite von Ilford gefunden")
        form = [f for n, i in rows for f in (("profile_id[]", n), ("fileId[]", i))]
        return get(ILFORD + "v2-createzip.php", form + [("createzip", "DOWNLOAD SELECTED PROFILES")])

    for model in maker.get("ilford", {}).get("models", []):
        ext = ".am1x" if "am1x" in model else ".icc"
        if any(n.startswith("ILFORD_") and n.endswith(ext) for n in missing):
            print(f"Ilford {model} (rund 50 MB) ...", flush=True)
            attempt(model, lambda m=model: ilford(m))
    for name in sorted(missing):
        print("FEHLT:", name)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
