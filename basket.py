"""Basket selection: pure functions, no network access.

Every need has a few candidates: idealo's top products for it, each with up to two offers
(its cheapest offer and its fastest-delivering offer). A candidate's cost is the offer price
plus that offer's shipping. From the same candidates we build one basket per goal, each
within budget:

* Best use of budget – spends as close to the budget as possible (to the cent).
* Cheapest           – lowest total, shipping included.
* Best rated         – highest user ratings. Ratings are shrunk towards 4.0 by review count,
                       so a 5.0 from two reviews doesn't beat a 4.6 from 900.
* Best quality       – best test grades (German school grades, 1.0 = best). Products without
                       a test grade count as 4.0.
* Fastest delivery   – earliest date by which everything has arrived.

There are too many combinations to try one by one (3 products x 2 offers per need, up to 15
needs), so the budget-limited goals use a dynamic program over reachable totals in cents.
If even the cheapest combination is over budget, no basket fits and we return that one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from dataclasses import dataclass
from datetime import date

import numpy as np

RATING_PRIOR, RATING_PRIOR_WEIGHT = 4.0, 10   # "unknown" rating; worth 10 reviews
MISSING_GRADE = 4.0                           # "ausreichend"


@dataclass(eq=False)  # compare by identity: the same product can appear with two offers
class Candidate:
    item: str                    # what the user asked for, e.g. "Toaster"
    rank: int                    # 0 = top idealo search result
    name: str
    product_ref: str
    item_type: str
    product_url: str | None
    price: float                 # item price of this offer (EUR)
    shipping: float | None       # None = idealo gave no shipping cost
    shop: str | None
    offer_url: str | None
    delivery: str | None = None  # idealo's text, e.g. "bis Di. 01.12.2026"
    arrives_by: date | None = None
    offer_kind: str = "cheapest" # "cheapest", "fastest" or "cheapest and fastest"
    offers_seen: int = 0
    avg_rating: float | None = None
    review_count: int = 0
    test_grade: float | None = None
    image_url: str | None = None

    @property
    def total(self) -> float:
        return self.price + (self.shipping or 0.0)

    @property
    def adjusted_rating(self) -> float:
        n = self.review_count if self.avg_rating else 0
        return ((self.avg_rating or 0) * n + RATING_PRIOR * RATING_PRIOR_WEIGHT) / (n + RATING_PRIOR_WEIGHT)


@dataclass
class Basket:
    key: str
    title: str
    picks: list[Candidate]
    budget: float
    note: str | None = None

    @property
    def total(self) -> float:
        return round(sum(c.total for c in self.picks), 2)

    @property
    def remaining(self) -> float:
        return round(self.budget - self.total, 2)

    @property
    def fits(self) -> bool:
        return self.total <= self.budget

    @property
    def shipping_complete(self) -> bool:
        return all(c.shipping is not None for c in self.picks)

    @property
    def arrives_by(self) -> date | None:
        """Date by which everything has arrived; None if any offer has no delivery date."""
        dates = [c.arrives_by for c in self.picks]
        return None if not dates or None in dates else max(dates)


GOALS = {
    "closest": "Best use of budget",
    "cheapest": "Cheapest",
    "best_rated": "Best rated",
    "best_quality": "Best quality",
    "fastest": "Fastest delivery",
}


def _cents(x: float) -> int:
    return round(x * 100)


def _optimise(pools: list[list[Candidate]], budget: float, score: Callable[[Candidate], int],
              better: Callable[[int, int], tuple], prune: bool = False) -> list[Candidate]:
    """Pick one candidate per pool within budget, minimising better(total_cents, score_sum).

    For each reachable total we keep only the lowest score sum. That's exact because the
    score is a sum over picks, so the rest of the basket can't care how a total was reached.
    prune=True (only valid when lower score, then lower total, wins) also drops any partial
    basket that costs more than another without scoring better.
    """
    if not prune:
        return _optimise_dense(pools, budget, score, better)
    limit = _cents(budget)
    min_rest = [0] * (len(pools) + 1)   # cheapest cost of pools i.. ; prunes totals that can't fit
    for i in range(len(pools) - 1, -1, -1):
        min_rest[i] = min_rest[i + 1] + min(_cents(c.total) for c in pools[i])
    layers: list[dict[int, tuple[int, int, Candidate | None]]] = [{0: (0, 0, None)}]
    for i, pool in enumerate(pools):
        nxt: dict[int, tuple[int, int, Candidate | None]] = {}
        for total, (s, _, _) in layers[-1].items():
            for c in pool:
                t, s2 = total + _cents(c.total), s + score(c)
                if t + min_rest[i + 1] <= limit and (t not in nxt or s2 < nxt[t][0]):
                    nxt[t] = (s2, total, c)
        if prune:
            kept, best = {}, None
            for t in sorted(nxt):
                if best is None or nxt[t][0] < best:
                    kept[t], best = nxt[t], nxt[t][0]
            nxt = kept
        layers.append(nxt)
    total = min(layers[-1], key=lambda t: better(t, layers[-1][t][0]))
    picks = []
    for layer in reversed(layers[1:]):
        _, total, c = layer[total]
        picks.append(c)
    return picks[::-1]


def _optimise_dense(pools: list[list[Candidate]], budget: float, score: Callable[[Candidate], int],
                    better: Callable[[Any, Any], tuple]) -> list[Candidate]:
    """Same exact search as _optimise, vectorised with numpy for goals that can't be pruned.

    Every total in cents is a slot in an array, so each pool costs a few array operations instead
    of a Python loop over every reachable total (which took ~20 s for 15 needs and a €15,000
    budget). The array is capped at the most the chosen products could cost, so a huge budget
    doesn't make it bigger. `better` must work element-wise on arrays (plain arithmetic does).
    """
    unreachable = np.iinfo(np.int64).max
    costs = [[_cents(c.total) for c in pool] for pool in pools]
    limit = _cents(budget)
    min_rest = [0] * (len(pools) + 1)
    for i in range(len(pools) - 1, -1, -1):
        min_rest[i] = min_rest[i + 1] + min(costs[i])

    best = np.zeros(1, dtype=np.int64)          # best[t] = lowest score sum reaching total t
    choices: list[np.ndarray] = []              # per pool: index of the candidate picked at total t
    max_sum = 0
    for i, pool in enumerate(pools):
        max_sum += max(costs[i])
        cap = min(limit - min_rest[i + 1], max_sum)
        nxt = np.full(cap + 1, unreachable, dtype=np.int64)
        pick = np.full(cap + 1, -1, dtype=np.int16)
        reach = best < unreachable
        for j, c in enumerate(pool):
            cost, span = costs[i][j], min(len(best), cap + 1 - costs[i][j])
            if span <= 0:
                continue
            cand = np.where(reach[:span], best[:span] + score(c), unreachable)
            target = nxt[cost:cost + span]
            improves = cand < target
            target[improves] = cand[improves]
            pick[cost:cost + span][improves] = j
        best = nxt
        choices.append(pick)

    totals = np.flatnonzero(best < unreachable)
    keys = better(totals, best[totals])
    total = int(totals[np.lexsort(keys[::-1])[0]])  # lexsort: last key is primary
    picks = []
    for i in range(len(pools) - 1, -1, -1):
        j = int(choices[i][total])
        picks.append(pools[i][j])
        total -= costs[i][j]
    return picks[::-1]


def _cheapest(pools: list[list[Candidate]]) -> list[Candidate]:
    return [min(pool, key=lambda c: (c.total, c.rank)) for pool in pools]


def build_baskets(candidates_per_item: list[list[Candidate]], budget: float
                  ) -> tuple[dict[str, Basket], Basket | None]:
    """Return ({goal: basket}, None), or ({}, cheapest over-budget basket) when nothing fits."""
    pools = [pool for pool in candidates_per_item if pool]
    if not pools:
        return {}, None
    cheapest = Basket("cheapest", GOALS["cheapest"], _cheapest(pools), budget)
    if not cheapest.fits:
        return {}, cheapest
    every = [c for pool in pools for c in pool]

    def make(key: str, picks: list[Candidate], note: str | None = None) -> Basket:
        return Basket(key, GOALS[key], picks, budget, note)

    baskets = {
        "closest": make("closest", _optimise(
            pools, budget, score=lambda c: c.rank, better=lambda t, s: (-t, s))),
        "cheapest": cheapest,
    }

    rated_note = None if any(c.avg_rating for c in every) else \
        "idealo has no user reviews for these products, so this is simply the cheapest basket."
    baskets["best_rated"] = make("best_rated", _optimise(
        pools, budget, score=lambda c: _cents(5 - c.adjusted_rating), better=lambda t, s: (s, t), prune=True),
        rated_note)

    if not any(c.test_grade for c in every):
        quality_note = ("idealo has no test grades for these products, so this ranks them by "
                        "user ratings instead.")
    elif not all(c.test_grade for c in every):
        quality_note = f"Products without a test grade count as {MISSING_GRADE:.1f} (ausreichend)."
    else:
        quality_note = None
    baskets["best_quality"] = make("best_quality", _optimise(
        pools, budget,
        score=lambda c: _cents(c.test_grade or MISSING_GRADE) * 1000 + _cents(5 - c.adjusted_rating),
        better=lambda t, s: (s, t), prune=True), quality_note)

    # Fastest: try arrival dates from earliest; the first one where a basket fits wins,
    # and among those offers we take the cheapest.
    for deadline in sorted({c.arrives_by or date.max for c in every}):
        on_time = [[c for c in pool if (c.arrives_by or date.max) <= deadline] for pool in pools]
        if all(on_time):
            picks = _cheapest(on_time)
            if sum(_cents(c.total) for c in picks) <= _cents(budget):
                note = None if deadline != date.max else \
                    "Some offers have no delivery date, so the arrival date is unknown."
                baskets["fastest"] = make("fastest", picks, note)
                break
    return baskets, None


def cheaper_alternatives(pool: list[Candidate], chosen: Candidate, limit: int = 2) -> list[Candidate]:
    """Other candidates for the same need that cost less than the chosen one."""
    alts = [c for c in pool if c is not chosen and c.total < chosen.total]
    return sorted(alts, key=lambda c: c.total)[:limit]


def explain(chosen: Candidate, price_note: str | None = None) -> str:
    """Plain-language facts about the pick: search rank, offer choice, ratings, price history."""
    parts = ["Top idealo search match" if chosen.rank == 0 else f"#{chosen.rank + 1} idealo search match"]
    if chosen.offers_seen > 1:
        parts.append(f"{chosen.offer_kind} of {chosen.offers_seen} offers checked")
    if chosen.avg_rating:
        parts.append(f"{chosen.avg_rating:.1f}/5 from {chosen.review_count} user reviews")
    if chosen.test_grade:
        parts.append(f"test grade {chosen.test_grade:.1f}".replace(".", ","))
    text = "; ".join(parts) + "."
    if price_note:
        text += f" {price_note}"
    return text
