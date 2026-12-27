"""Is the resolution enough? Judged by viewing distance: a large print is looked at from further away.

- The eye separates details about one arc minute apart, so a print looks sharp from
  SHARP / dpi centimetres on (200 dpi: 44 cm, 100 dpi: 87 cm).
- Usual distance for a print: its diagonal, at least 40 cm.
- From [shop] warn_dpi on a print is good at any distance. Below, it can still be printed but is
  marked «nicht optimal»: `far` looks sharp from the usual distance, `weak` only from further away.
- Refused (`bad`): not even sharp from 1.5 times the diagonal. The limit is never above [layout]
  min_effective_dpi (so small prints keep that one) and never below min_far_dpi.

The browser counts the same way: printQuality in shop/static/common.js and autoprint/einlesen.html.
"""
from __future__ import annotations

import math

from .config import Config

SHARP = 3438 * 2.54            # dpi x cm; 3438 = 1 / tan(1 arc minute)
NEAR_CM = 40
BEST_DPI = 300
WORDS = {"best": "sehr gut", "good": "gut", "far": "nicht optimal", "weak": "nicht optimal", "bad": "zu gering"}


def rules(cfg: Config) -> dict:
    """What the browser needs to judge by itself."""
    return {"sharp": SHARP, "near_cm": NEAR_CM, "best_dpi": BEST_DPI,
            "good_dpi": float(cfg.raw.get("shop", {}).get("warn_dpi", 200)),
            "max_min_dpi": cfg.layout.min_effective_dpi,
            "min_far_dpi": min(cfg.layout.min_far_dpi, cfg.layout.min_effective_dpi)}


def min_dpi(cfg: Config, w_mm: float, h_mm: float) -> int:
    """The least resolution accepted for a print of this size."""
    r = rules(cfg)
    needed = SHARP / (1.5 * math.hypot(w_mm, h_mm) / 10)
    return math.floor(min(r["max_min_dpi"], max(r["min_far_dpi"], needed)) + 0.5)


def distance_text(cm: float) -> str:
    return f"{math.floor(cm / 5 + 0.5) * 5} cm" if cm < 97.5 else f"{math.floor(cm / 10 + 0.5) / 10:g} m"


def judge(cfg: Config, dpi: float, w_mm: float, h_mm: float) -> dict:
    """{level, word, optimal, note}; note explains the distance when the print is not optimal."""
    r = rules(cfg)
    usual = max(NEAR_CM, math.hypot(w_mm, h_mm) / 10)
    sharp = SHARP / max(dpi, 1)
    if dpi < min_dpi(cfg, w_mm, h_mm):
        level = "bad"
    elif dpi >= r["good_dpi"]:
        level = "best" if dpi >= BEST_DPI else "good"
    else:
        level = "far" if sharp <= usual else "weak"
    optimal = level in ("best", "good")
    note = "" if optimal else f"scharf erst ab ca. {distance_text(sharp)} Abstand"
    return {"level": level, "word": WORDS[level], "optimal": optimal, "note": note}
