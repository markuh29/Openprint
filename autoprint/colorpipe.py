"""Colour pipeline: customer file -> RGB in the paper's output profile.

The printer driver's own colour management stays OFF. We convert every image here with
LittleCMS (via Pillow) straight into the ICC profile of the paper that is loaded. That is
"application managed colour": the same file always prints the same way, and it can be
soft-proofed on screen.

Files without an embedded profile are treated as sRGB. CMYK files without a profile
are refused, because any guess would be visibly wrong.
"""
from __future__ import annotations

import io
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


def load(path: Path) -> tuple[Image.Image, bytes | None]:
    """Open an image, apply EXIF rotation, normalise the pixel mode. Returns (image, icc bytes)."""
    img = Image.open(path)
    icc = img.info.get("icc_profile") or None
    img = ImageOps.exif_transpose(img)

    if img.mode in ("I;16", "I;16B", "I;16L", "I"):
        img = img.point(lambda v: v * (1 / 256)).convert("L")
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        img = flat
    elif img.mode in ("P", "1"):
        img = img.convert("RGB")
    elif img.mode == "CMYK" and not icc:
        raise ColorError("CMYK-Datei ohne eingebettetes ICC-Profil")
    elif img.mode not in ("RGB", "L", "CMYK"):
        img = img.convert("RGB")
    return img, icc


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
