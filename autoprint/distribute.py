"""Spread the queued prints over the coming print runs.

Every print may go into any run that is still in time for its pickup date (prints without a date
must go now). Among all such assignments we look for the one with the best score:

    score = Σ_k  w^k · efficiency(run k) · fill(run k)   −   Σ_k  w^k · EMPTY_PENALTY   (empty runs)

    fill = min(1, print area of run k / fair share),   fair share = total print area / runs

with w < 1, so the current run counts most and later runs a little less each. The fill factor
keeps the runs balanced: a run with one print that happens to fit the roll perfectly is not
"good" if it holds a third of its share. An empty run would only print a colour strip for the
nozzles, hence the penalty: if possible every run gets something.
A tiny extra term prefers early pickup dates in early runs when everything else is equal.

Search, in three steps:
1. Plain distribution: a greedy start (most constrained prints first, each into the run that gains
   most), then moving single prints and swapping pairs while the score improves.
2. Run 0 first: run 0 is the one printed now, so from here on it counts FIRST_WEIGHT times as much
   and is packed more thoroughly. Simulated annealing moves prints into and out of run 0; the best
   few choices (and the plain one) are checked with thorough packing and the best is kept. So run 0
   is never worse than in step 1, and the later runs still count, so enough good prints stay.
3. With run 0 fixed, the later runs are improved once more among themselves.

Only run 0 is printed; at the next run everything is distributed again, including orders that
came in meanwhile.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .nesting import DoesNotFit, Rect, pack

FIRST_WEIGHT = 5.0      # run 0 (the one printed now) counts this much more than a run would otherwise
FIRST_SEARCH = 10       # packing search for run 0 while distributing (more = better sheets, slower)
WEIGHT = 0.7            # each later run counts 70 % of the one before
EMPTY_PENALTY = 1.0     # an empty run costs as much as a perfectly used one gains
TIE_BREAK = 1e-3        # prefer early pickup dates early, when nothing else differs
MAX_EVALUATIONS = 6000  # packings per distribution (each well under 1 ms)
POLISH_STEPS = 1500     # extra moves that only try to fill run 0 better (simulated annealing)
ANNEAL_START = 0.02     # accept a step that is this much worse with probability 1/e (early) …
ANNEAL_END = 0.0005     # … and this much worse at the end
CANDIDATES = 8          # best run-0 choices that are checked again with thorough packing
CHECK_SEARCH = 100      # packing search for that check (the printed sheet uses 300)


@dataclass
class Item:
    id: str
    w: float
    h: float
    latest: int          # last run index that is still in time (0 = must go now)
    rank: int = 0        # 0 = earliest pickup date; used only to break ties


@dataclass
class Distribution:
    runs: list[list[str]]        # item ids per run, run 0 = now
    efficiency: list[float]      # per run, 0 for an empty run
    length_mm: list[float]
    score: float


class _Evaluator:
    def __init__(self, items: dict[str, Item], usable_mm: float, roll_mm: float, gutter: float,
                 rotation: bool, sheet_length):
        self.items, self.usable, self.roll = items, usable_mm, roll_mm
        self.gutter, self.rotation, self.sheet_length = gutter, rotation, sheet_length
        self.cache: dict[frozenset, tuple[float, float]] = {}
        self.evaluations = 0
        self.share = 1.0     # fair share of print area per run, set by distribute()
        self.first_weight, self.first_search = 1.0, 0   # plain distribution first, see distribute()

    def run(self, ids: frozenset, search: int = 0) -> tuple[float, float]:
        """(efficiency, sheet length) of one run."""
        if not ids:
            return 0.0, 0.0
        key = (ids, search)
        if key not in self.cache:
            self.evaluations += 1 + search // 4
            rects = [Rect(i, self.items[i].w, self.items[i].h) for i in sorted(ids)]
            try:
                packing = pack(rects, self.usable, self.gutter, self.rotation, search)
            except DoesNotFit:
                self.cache[key] = (0.0, float("inf"))
            else:
                length = self.sheet_length(packing)
                self.cache[key] = (packing.item_area / (self.roll * length), length)
        return self.cache[key]

    def score(self, runs: list[set], first_search: int | None = None) -> float:
        first_search = self.first_search if first_search is None else first_search
        total = 0.0
        for k, ids in enumerate(runs):
            weight = WEIGHT ** k * (self.first_weight if k == 0 else 1.0)
            if ids:
                area = sum(self.items[i].w * self.items[i].h for i in ids)
                fill = min(1.0, area / self.share)
                total += weight * self.run(frozenset(ids), first_search if k == 0 else 0)[0] * fill
                total -= TIE_BREAK * sum(k / (self.items[i].rank + 1) for i in ids)
            else:
                total -= weight * EMPTY_PENALTY
        return total


def distribute(items: list[Item], runs: int, usable_mm: float, roll_mm: float, gutter: float,
               rotation: bool, sheet_length, seed: int = 0) -> Distribution:
    """Assign every item to one of `runs` runs (0 … item.latest)."""
    runs = max(1, runs)
    by_id = {it.id: it for it in items}
    ev = _Evaluator(by_id, usable_mm, roll_mm, gutter, rotation, sheet_length)
    ev.share = max(1.0, sum(it.w * it.h for it in items) / runs)
    assign: list[set] = [set() for _ in range(runs)]
    where: dict[str, int] = {}

    def latest(it: Item) -> int:
        return max(0, min(it.latest, runs - 1))

    # greedy start: prints that must go now, then the most constrained / largest first
    for it in sorted(items, key=lambda it: (latest(it), -it.w * it.h, it.id)):
        best_k, best = 0, None
        for k in range(latest(it) + 1):
            assign[k].add(it.id)
            s = ev.score(assign)
            assign[k].discard(it.id)
            if best is None or s > best + 1e-12:
                best_k, best = k, s
        assign[best_k].add(it.id)
        where[it.id] = best_k

    rng = random.Random(seed)
    current = _improve(ev, assign, where, by_id, latest, rng, ev.score(assign), keep_first=False)
    if runs > 1:
        # from this plain distribution on, run 0 counts most and is packed more thoroughly; the
        # plain result stays a candidate, so run 0 can only get better
        ev.first_weight, ev.first_search = FIRST_WEIGHT, FIRST_SEARCH
        current = _anneal_first(ev, assign, where, by_id, latest, rng, ev.score(assign))
        current = _improve(ev, assign, where, by_id, latest, rng, current, keep_first=True)

    effs, lengths = [], []
    for ids in assign:
        eff, length = ev.run(frozenset(ids), CHECK_SEARCH if not effs else 0)
        effs.append(eff)
        lengths.append(length)
    return Distribution(runs=[sorted(ids) for ids in assign], efficiency=effs, length_mm=lengths,
                        score=current)


def _move(assign, where, iid, k):
    assign[where[iid]].discard(iid)
    assign[k].add(iid)
    where[iid] = k


def _improve(ev, assign, where, by_id, latest, rng, current, keep_first: bool) -> float:
    """Hill climbing: move one print, or swap two prints between runs, while the score improves.
    keep_first: leave run 0 as it is (used after it has been polished)."""
    budget = ev.evaluations + MAX_EVALUATIONS
    order = [i for i in by_id if not (keep_first and where[i] == 0)]
    first = 1 if keep_first else 0
    improved = True
    while improved and ev.evaluations < budget and order:
        improved = False
        rng.shuffle(order)
        for iid in order:
            for k in range(first, latest(by_id[iid]) + 1):
                src = where[iid]
                if k == src:
                    continue
                _move(assign, where, iid, k)
                s = ev.score(assign)
                if s > current + 1e-9:
                    current, improved = s, True
                else:
                    _move(assign, where, iid, src)
            if ev.evaluations >= budget:
                break
        for _ in range(len(order)):
            if ev.evaluations >= budget or len(order) < 2:
                break
            a, b = rng.sample(order, 2)
            ka, kb = where[a], where[b]
            if ka == kb or kb > latest(by_id[a]) or ka > latest(by_id[b]):
                continue
            _move(assign, where, a, kb)
            _move(assign, where, b, ka)
            s = ev.score(assign)
            if s > current + 1e-9:
                current, improved = s, True
            else:
                _move(assign, where, a, ka)
                _move(assign, where, b, kb)
    return current


def _anneal_first(ev, assign, where, by_id, latest, rng, current) -> float:
    """Run 0 is the one printed now: fill it as well as possible.

    Simulated annealing over moves into and out of run 0 (and swaps). Early on a slightly worse
    step may be taken to get out of a dead end; the best assignment seen is kept. The later runs
    stay in the score, so enough prints for good later sheets remain."""
    movable = [i for i in by_id if latest(by_id[i]) > 0]
    if not movable:
        return current
    # best distinct run-0 choices seen: frozenset(run 0) -> (score, assignment)
    seen: dict[frozenset, tuple[float, dict]] = {frozenset(assign[0]): (current, dict(where))}

    def remember(s: float) -> None:
        key = frozenset(assign[0])
        if key in seen and seen[key][0] >= s:
            return
        if len(seen) >= CANDIDATES + 1 and key not in seen:
            worst = min(seen, key=lambda k: seen[k][0])
            if seen[worst][0] >= s:
                return
            del seen[worst]
        seen[key] = (s, dict(where))

    for step in range(POLISH_STEPS):
        temp = ANNEAL_START * (ANNEAL_END / ANNEAL_START) ** (step / max(1, POLISH_STEPS - 1))
        inside = [i for i in movable if where[i] == 0]
        outside = [i for i in movable if where[i] != 0]
        kind = rng.random()
        if outside and (kind < 0.35 or not inside):
            j = rng.choice(outside)
            moves = [(j, 0)]
        elif inside and (kind < 0.6 or not outside):
            i = rng.choice(inside)
            moves = [(i, rng.randint(1, latest(by_id[i])))]
        else:
            i, j = rng.choice(inside), rng.choice(outside)
            k = where[j] if where[j] <= latest(by_id[i]) else rng.randint(1, latest(by_id[i]))
            moves = [(j, 0), (i, k)]
        undo = [(iid, where[iid]) for iid, _ in moves]
        for iid, k in moves:
            _move(assign, where, iid, k)
        s = ev.score(assign)
        if s >= current or rng.random() < math.exp((s - current) / temp):
            current = s
            remember(s)
        else:
            for iid, k in reversed(undo):
                _move(assign, where, iid, k)

    # the quick packing used above can flatter a sheet: check the candidates with thorough packing
    def thorough(snapshot: dict) -> float:
        for iid, k in snapshot.items():
            if where[iid] != k:
                _move(assign, where, iid, k)
        return ev.score(assign, CHECK_SEARCH)
    best = max(seen.values(), key=lambda v: (thorough(v[1]), v[0]))
    thorough(best[1])
    return ev.score(assign)
