"""Colour pipeline: customer file -> RGB in the paper's output profile.

The printer driver's own colour management stays OFF. We convert every image here with
LittleCMS (via Pillow) straight into the ICC profile of the paper that is loaded. That is
"application managed colour": the same file always prints the same way, and it can be
soft-proofed on screen.

Files without an embedded profile are treated as sRGB, unless the camera noted Adobe RGB in the
EXIF data (cameras do that instead of embedding a profile). CMYK files without a profile are
refused, because any guess would be visibly wrong.

This module also decides which file formats are accepted (FORMATS): the shop, the events, the
guest page, the import at the printer PC and the intake all ask here, so they take the same files.
"""
from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

from .config import Paper

Image.MAX_IMAGE_PIXELS = 400_000_000  # customer files can be large; still guards against bombs

INTENTS = {
    "perceptual": ImageCms.Intent.PERCEPTUAL,
    "relative": ImageCms.Intent.RELATIVE_COLORIMETRIC,
}


class ColorError(ValueError):
    pass


# ---------------------------------------------------------------- file formats

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:  # HEIC (iPhone photos) needs pillow-heif, see requirements.txt
    pass

# name shown -> (Pillow formats, file extensions)
FORMATS = {
    "JPEG": (("JPEG", "MPO"), (".jpg", ".jpeg")),
    "TIFF": (("TIFF",), (".tif", ".tiff")),
    "PNG": (("PNG",), (".png",)),
    "HEIC": (("HEIF",), (".heic", ".heif")),
    "WebP": (("WEBP",), (".webp",)),
    "AVIF": (("AVIF",), (".avif",)),
    "JPEG 2000": (("JPEG2000",), (".jp2", ".j2k")),
    "PSD": (("PSD",), (".psd",)),
}


@lru_cache(maxsize=1)
def available() -> dict:
    """The formats this computer can read (HEIC and AVIF depend on the installed libraries)."""
    Image.init()
    return {name: f for name, f in FORMATS.items() if any(x in Image.OPEN for x in f[0])}


def extensions() -> tuple[str, ...]:
    return tuple(e for _, exts in available().values() for e in exts)


def formats_text() -> str:
    names = list(available())
    return ", ".join(names[:-1]) + " oder " + names[-1]


def accepts(filename: str) -> bool:
    return Path(str(filename)).suffix.lower() in extensions()


def _open(path) -> Image.Image:
    """Only our formats, whatever the extension says (Pillow would also try EPS & co.)."""
    known = [x for names, _ in available().values() for x in names if x in Image.OPEN]
    return Image.open(path, formats=known)


@lru_cache(maxsize=16)
def _profile_from_path(path: str, mtime: float = 0.0) -> ImageCms.ImageCmsProfile:
    return ImageCms.getOpenProfile(path)  # mtime is part of the cache key: a replaced profile is reread


@lru_cache(maxsize=1)
def _srgb() -> ImageCms.ImageCmsProfile:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


def output_profile(paper: Paper) -> ImageCms.ImageCmsProfile:
    if not paper.icc:
        return _srgb()
    if not Path(paper.icc).is_file():
        raise ColorError(f"ICC-Profil für '{paper.id}' fehlt: {paper.icc}")
    return _profile_from_path(paper.icc, Path(paper.icc).stat().st_mtime)


MAX_PROFILE_BYTES = 20 * 1024 * 1024


def check_profile(data: bytes, printer_name: str = "der Drucker") -> str:
    """Accept only an RGB printer (output) profile we can convert sRGB into; return its description."""
    if not data or len(data) > MAX_PROFILE_BYTES:
        raise ColorError("Leere oder zu grosse Datei (höchstens 20 MB)")
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(data))
    except (OSError, ImageCms.PyCMSError):
        raise ColorError("Das ist kein lesbares ICC-Profil") from None
    info = profile.profile
    if info.xcolor_space.strip() != "RGB":
        raise ColorError(f"Das Profil ist für {info.xcolor_space.strip()}, gebraucht wird ein RGB-Druckerprofil"
                         f" ({printer_name} erwartet RGB)")
    if info.device_class.strip() != "prtr":
        raise ColorError("Das ist kein Druckerprofil (Ausgabeprofil), sondern z. B. ein Monitor- oder Arbeitsfarbraum")
    try:
        ImageCms.buildTransform(_srgb(), profile, "RGB", "RGB")
    except ImageCms.PyCMSError as exc:
        raise ColorError(f"Mit diesem Profil lässt sich nicht umrechnen: {exc}") from None
    return (ImageCms.getProfileDescription(profile) or "").strip() or "ohne Beschreibung"


def profile_description(path: str) -> str:
    try:
        return (ImageCms.getProfileDescription(_profile_from_path(path, Path(path).stat().st_mtime)) or "").strip()
    except (OSError, ImageCms.PyCMSError):
        return "nicht lesbar"


def _xyz(x: float, y: float, z: float) -> bytes:
    return b"XYZ " + bytes(4) + struct.pack(">3i", *(round(v * 65536) for v in (x, y, z)))


@lru_cache(maxsize=1)
def adobe_rgb() -> bytes:
    """An ICC profile with the published Adobe RGB (1998) primaries (D50) and gamma 2.19921875."""
    text = b"Adobe RGB (1998) compatible"
    desc = b"desc" + bytes(4) + struct.pack(">I", len(text) + 1) + text + bytes(1 + 4 + 4 + 2 + 1 + 67)
    curve = b"curv" + bytes(4) + struct.pack(">IH", 1, 0x0233)
    tags = [(b"desc", desc), (b"cprt", b"text" + bytes(4) + b"Public Domain\0"),
            (b"wtpt", _xyz(0.95045, 1.0, 1.08905)),
            (b"rXYZ", _xyz(0.60974, 0.31111, 0.01947)), (b"gXYZ", _xyz(0.20528, 0.62567, 0.06087)),
            (b"bXYZ", _xyz(0.14919, 0.06322, 0.74457)), (b"rTRC", curve), (b"gTRC", curve), (b"bTRC", curve)]
    table, body, offset = struct.pack(">I", len(tags)), b"", 128 + 4 + 12 * len(tags)
    for sig, data in tags:
        table += sig + struct.pack(">2I", offset + len(body), len(data))
        body += data + bytes(-len(data) % 4)
    head = struct.pack(">I4sI4s4s4s6H4s4sI4s4sQI3i4s", offset + len(body), bytes(4), 0x02100000, b"mntr", b"RGB ",
                       b"XYZ ", 2026, 1, 1, 0, 0, 0, b"acsp", bytes(4), 0, bytes(4), bytes(4), 0, 0,
                       round(0.9642 * 65536), 65536, round(0.8249 * 65536), bytes(4))
    return head.ljust(128, b"\0") + table + body


def _camera_adobe_rgb(img: Image.Image) -> bool:
    """Cameras set to Adobe RGB embed no profile; they note it in EXIF: interoperability index R03."""
    try:
        exif = img.getexif()
        return (str(exif.get_ifd(0xA005).get(1, "")).strip("\0 ") == "R03"
                or exif.get_ifd(0x8769).get(0xA001) == 2)
    except Exception:  # noqa: BLE001 - broken EXIF data: no statement about the colours
        return False


def _source(img: Image.Image) -> tuple[bytes | None, str]:
    """(ICC profile to use, description) of a file just opened; refuses what cannot be converted
    correctly. Reads only the header, no pixels."""
    if img.mode == "F":
        raise ColorError("32-Bit-Gleitkomma-Bilder (HDR) gehen nicht, bitte mit 16 oder 8 Bit speichern")
    if img.mode == "LAB":
        return None, "Lab"
    icc = img.info.get("icc_profile") or None
    space, name = "", ""
    if icc:
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        except (OSError, ImageCms.PyCMSError) as exc:
            raise ColorError(f"Eingebettetes ICC-Profil ist defekt: {exc}") from exc
        space = profile.profile.xcolor_space.strip()
        name = (ImageCms.getProfileDescription(profile) or "").strip() or f"{space}-Profil"
    if img.mode == "CMYK":
        if space != "CMYK":
            raise ColorError("CMYK-Datei ohne eingebettetes ICC-Profil")
        return icc, name
    grey = img.mode in ("L", "LA", "La", "1") or img.mode.startswith("I")
    if space == "RGB" or (space == "GRAY" and grey):
        return icc, name
    # no profile, or one that does not belong to these pixels (e.g. left over from a conversion)
    if not grey and _camera_adobe_rgb(img):
        return adobe_rgb(), "Adobe RGB (laut Kamera)"
    return None, "sRGB angenommen"


@dataclass
class Info:
    width: int                 # after the EXIF rotation
    height: int
    color: str                 # e.g. "Display P3", for people
    has_profile: bool


def _info(img: Image.Image) -> Info:
    icc, color = _source(img)
    w, h = img.size
    if img.getexif().get(0x0112, 1) in (5, 6, 7, 8):
        w, h = h, w
    return Info(w, h, color, bool(icc) or img.mode == "LAB")


def reason(exc: Exception) -> str:
    """Why a file was refused, for people: our own reasons as they are, Pillow's in plain words."""
    if isinstance(exc, ColorError):
        return str(exc)
    if isinstance(exc, Image.DecompressionBombError):
        return "Bild hat zu viele Pixel"
    return "Datei ist beschädigt oder kein Bild"


def probe(path: Path) -> Info:
    """Size and colour space of an image without decoding it. Raises for files that will not print."""
    with _open(path) as img:
        return _info(img)


def load(path: Path, max_px: int | None = None) -> tuple[Image.Image, bytes | None]:
    """Open an image, apply EXIF rotation, normalise the pixel mode. Returns (image, icc bytes) that
    belong together: RGB, L or CMYK pixels. max_px: a preview is enough, JPEGs are then decoded at
    a reduced size (never smaller than max_px), which is many times faster."""
    with open(path, "rb") as file:        # closed at the end whatever the format: Windows cannot move open files
        return _load(_open(file), max_px)


def _load(img: Image.Image, max_px: int | None) -> tuple[Image.Image, bytes | None]:
    icc, _ = _source(img)
    if max_px and img.format in ("JPEG", "MPO"):
        img.draft(None, (max_px, max_px))
    img = ImageOps.exif_transpose(img)

    if img.mode.startswith("I"):                                  # 16-bit grey
        img = img.point(lambda v: v * (1 / 256)).convert("L")
    elif img.mode == "LAB":                                       # keep more colours than sRGB holds
        transform = ImageCms.buildTransform(ImageCms.createProfile("LAB"), _adobe_profile(), "LAB", "RGB",
                                            renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC)
        return ImageCms.applyTransform(img, transform), adobe_rgb()
    elif img.mode in ("LA", "La"):
        grey = img.convert("LA")
        img = Image.new("L", grey.size, 255)
        img.paste(grey.getchannel("L"), mask=grey.getchannel("A"))
    elif img.mode in ("RGBA", "RGBa", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        img = Image.new("RGB", rgba.size, (255, 255, 255))
        img.paste(rgba, mask=rgba.getchannel("A"))
    elif img.mode == "1":
        img = img.convert("L")
    elif img.mode not in ("RGB", "L", "CMYK"):
        img = img.convert("RGB")
    if img.mode == "L" and icc and ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space.strip() == "RGB":
        img = img.convert("RGB")                                  # a grey picture tagged e.g. with sRGB
    img.load()
    return img, icc


@lru_cache(maxsize=1)
def _adobe_profile() -> ImageCms.ImageCmsProfile:
    return ImageCms.ImageCmsProfile(io.BytesIO(adobe_rgb()))


SCREEN = Paper(id="srgb", name="sRGB", roll_width_mm=0)


def preview(path: Path, px: int) -> tuple[Image.Image, Info]:
    """A small sRGB picture for the screen (longest side px), and the facts about the original."""
    info = probe(path)
    img, icc = load(path, max_px=px)
    img.thumbnail((px, px))
    return to_paper(img, icc, SCREEN), info


def to_paper(img: Image.Image, icc: bytes | None, paper: Paper) -> Image.Image:
    """Convert to RGB in the paper's output profile (or sRGB if the paper has none)."""
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        except (OSError, ImageCms.PyCMSError) as exc:
            raise ColorError(f"Eingebettetes ICC-Profil ist defekt: {exc}") from exc
    else:
        if img.mode == "CMYK":
            raise ColorError("CMYK-Datei ohne eingebettetes ICC-Profil")
        src = _srgb()
        if img.mode == "L":
            img = img.convert("RGB")  # untagged grey: treat as sRGB grey

    flags = ImageCms.Flags.BLACKPOINTCOMPENSATION if paper.bpc else ImageCms.Flags.NONE
    transform = ImageCms.buildTransform(
        src, output_profile(paper), img.mode, "RGB",
        renderingIntent=INTENTS.get(paper.intent, ImageCms.Intent.RELATIVE_COLORIMETRIC),
        flags=flags,
    )
    return ImageCms.applyTransform(img, transform)
