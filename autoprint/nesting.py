"""Guillotine nesting on a roll: fixed width, minimise length.

Two packers, and the shorter layout wins:

- Shelves: strips across the full roll width; a shelf is split into columns, and a column
  holds prints stacked on top of each other.
- Guillotine: every placed print splits its free area into two smaller free areas with one
  straight cut, again and again. This also fills holes, e.g. two 10x15 side by side next to
  a 20x30, which the shelves cannot.

Both only make layouts in which every print can be freed with straight cuts through the
gutters, one after the other (guillotine cuts).

Coordinates are in mm: x runs across the roll, y runs along the feed direction.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable, Iterable


@dataclass(frozen=True)
class Rect:
    id: str
    w: float  # trim width as ordered
    h: float  # trim height as ordered


@dataclass(frozen=True)
class Placement:
    id: str
    x: float
    y: float
    w: float        # placed width (swapped if rotated)
    h: float        # placed height
    rotated: bool


@dataclass
class Packing:
    placements: list[Placement]
    height: float   # from the first trim edge to the last trim edge
    strategy: str = ""

    @property
    def item_area(self) -> float:
        return sum(p.w * p.h for p in self.placements)


class DoesNotFit(ValueError):
    pass


@dataclass
class _Column:
    x: float
    width: float
    used: float = 0.0
    items: list[tuple[str, float, float, float, bool]] = field(default_factory=list)  # id, y, w, h, rot


@dataclass
class _Shelf:
    y: float
    height: float
    used_width: float = 0.0
    columns: list[_Column] = field(default_factory=list)


def _orientations(r: Rect, gutter: float, allow_rotation: bool):
    yield r.w + gutter, r.h + gutter, False
    if allow_rotation and r.w != r.h:
        yield r.h + gutter, r.w + gutter, True


def _pack_once(rects: list[Rect], width: float, gutter: float, allow_rotation: bool, new_shelf: str) -> Packing:
    bin_w = width + gutter  # footprints include one gutter; the trick leaves none at the outer edges
    shelves: list[_Shelf] = []
    total = 0.0

    for r in rects:
        best = None  # (score, action, args)
        for fw, fh, rot in _orientations(r, gutter, allow_rotation):
            if fw > bin_w + 1e-9:
                continue
            for s in shelves:
                for c in s.columns:
                    if fw <= c.width + 1e-9 and c.used + fh <= s.height + 1e-9:
                        cand = ((0, (c.width - fw) * fh), "stack", (c, fw, fh, rot))
                        best = cand if best is None or cand[0] < best[0] else best
                if fw <= bin_w - s.used_width + 1e-9 and fh <= s.height + 1e-9:
                    cand = ((1, (s.height - fh) * fw), "column", (s, fw, fh, rot))
                    best = cand if best is None or cand[0] < best[0] else best
            score = fh if new_shelf == "low" else -fh
            cand = ((2, score), "shelf", (None, fw, fh, rot))
            best = cand if best is None or cand[0] < best[0] else best

        if best is None:
            raise DoesNotFit(f"{r.id} ({r.w:g}x{r.h:g} mm) passt nicht auf {width:g} mm Breite")

        _, action, (target, fw, fh, rot) = best
        pw, ph = (r.h, r.w) if rot else (r.w, r.h)
        if action == "stack":
            c = target
            c.items.append((r.id, c.used, pw, ph, rot))
            c.used += fh
        elif action == "column":
            s = target
            c = _Column(x=s.used_width, width=fw, used=fh, items=[(r.id, 0.0, pw, ph, rot)])
            s.columns.append(c)
            s.used_width += fw
        else:
            s = _Shelf(y=total, height=fh, used_width=fw)
            s.columns.append(_Column(x=0.0, width=fw, used=fh, items=[(r.id, 0.0, pw, ph, rot)]))
            shelves.append(s)
            total += fh

    placements = [
        Placement(id=iid, x=c.x, y=s.y + dy, w=w, h=h, rotated=rot)
        for s in shelves for c in s.columns for (iid, dy, w, h, rot) in c.items
    ]
    height = max(total - gutter, 0.0) if placements else 0.0
    return Packing(placements=placements, height=height)


_BIG = 1e9   # the roll is endless for the packer


def _guillotine_once(rects: list[Rect], width: float, gutter: float, allow_rotation: bool,
                     choice: str, split: str) -> Packing:
    """Guillotine packing with free rectangles (no merging, so every layout stays guillotine-cut).

    choice: where a print goes. "hole" prefers the free area it fills best, "low" the lowest spot.
    split:  how the rest of the free area is cut: "across" (rest of the row stays as high as the
            print), "along" (the column under the print stays as wide as the print) or "short"
            (cut along the shorter leftover side).
    """
    bin_w = width + gutter
    free: list[list[float]] = [[0.0, 0.0, bin_w, _BIG]]
    placements: list[Placement] = []
    top = 0.0
    for r in rects:
        best = None
        for fw, fh, rot in _orientations(r, gutter, allow_rotation):
            for k, (x, y, w, h) in enumerate(free):
                if fw > w + 1e-9 or fh > h + 1e-9:
                    continue
                grow = max(0.0, y + fh - top)            # how much longer the sheet gets
                if choice == "hole":
                    score = (grow, min(w - fw, h - fh) if h < _BIG else _BIG, y, x)
                else:
                    score = (grow, y + fh, x, w - fw)
                if best is None or score < best[0]:
                    best = (score, k, fw, fh, rot)
        if best is None:
            raise DoesNotFit(f"{r.id} ({r.w:g}x{r.h:g} mm) passt nicht auf {width:g} mm Breite")
        _, k, fw, fh, rot = best
        x, y, w, h = free.pop(k)
        pw, ph = (r.h, r.w) if rot else (r.w, r.h)
        placements.append(Placement(id=r.id, x=x, y=y, w=pw, h=ph, rotated=rot))
        top = max(top, y + fh)
        rw, bh = w - fw, h - fh                          # leftover right of and below the print
        # the endless rest of the roll is always cut across, so a full-width strip stays free below
        across = h >= _BIG or split == "across" or (split == "short" and rw < bh)
        if across:   # cut across the roll under the print: right part as high as the print
            parts = [[x + fw, y, rw, fh], [x, y + fh, w, bh]]
        else:        # cut along the roll beside the print: right part keeps the full height
            parts = [[x + fw, y, rw, h], [x, y + fh, fw, bh]]
        free.extend(p for p in parts if p[2] > 1e-9 and p[3] > 1e-9)
    height = max(top - gutter, 0.0) if placements else 0.0
    return Packing(placements=placements, height=height)


GUILLOTINE_FAST = (("hole", "across"), ("low", "short"))
GUILLOTINE_ALL = tuple((c, s) for c in ("hole", "low") for s in ("across", "along", "short"))


SORTS: dict[str, Callable[[Rect], tuple]] = {
    "long-side": lambda r: (-max(r.w, r.h), -min(r.w, r.h)),
    "area": lambda r: (-r.w * r.h, -max(r.w, r.h)),
    "short-side": lambda r: (-min(r.w, r.h), -max(r.w, r.h)),
    "perimeter": lambda r: (-(r.w + r.h), -max(r.w, r.h)),
}


def pack(rects: Iterable[Rect], width: float, gutter: float = 0.0, allow_rotation: bool = True,
         search: int = 0) -> Packing:
    """Return the shortest layout found.

    Tries fixed orderings and both shelf policies; with search > 0 it then tries that many
    random orderings as well. The random generator is seeded from the item ids, so the same
    queue always gives the same layout.
    """
    rects = list(rects)
    if not rects:
        return Packing(placements=[], height=0.0, strategy="empty")
    best: Packing | None = None

    def keep(result: Packing, name: str) -> None:
        nonlocal best
        result.strategy = name
        if best is None or result.height < best.height - 1e-9:
            best = result

    def consider(ordered: list[Rect], name: str, guillotine=GUILLOTINE_FAST) -> None:
        for policy in ("low", "high"):
            keep(_pack_once(ordered, width, gutter, allow_rotation, policy), f"{name}/{policy}")
        for choice, split in guillotine:
            keep(_guillotine_once(ordered, width, gutter, allow_rotation, choice, split), f"{name}/g-{choice}-{split}")

    for sort_name, key in SORTS.items():
        consider(sorted(rects, key=lambda r: (key(r), r.id)), sort_name, GUILLOTINE_ALL if search else GUILLOTINE_FAST)

    if search > 0:
        rng = random.Random("|".join(sorted(r.id for r in rects)))
        base = sorted(rects, key=lambda r: r.id)
        for i in range(search):
            ordered = base[:]
            rng.shuffle(ordered)
            consider(ordered, f"random#{i}")
    return best
