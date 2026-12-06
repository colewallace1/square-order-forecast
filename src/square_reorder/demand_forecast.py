# Copied byte for byte from the original buying planner (src/fina_coach/demand_forecast.py, commit 2112205a).
# Kept identical so results match the original's; read CONTRIBUTING.md before editing.
# SPA-nnn and research paths in comments refer to the original planner's tracker and notes.
"""Deterministic hurdle-geometric demand forecasts for replenishment planning.

This is the production port of the frozen Cycle 37A forecast core.  The module
is deliberately free of database and model-runtime concerns: callers provide
strict-exposure observations and receive versioned probability parameters.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import math
from typing import Iterable, Mapping, Sequence


FORECAST_VERSION = "hurdle-geometric-cycle37a.v4"
CALIBRATION_VERSION = "cycle39-completed-surface-2026-08-19.v1"
HISTORY_DAYS = 168
# SPA-403: the recency half-life moved from 28 to 42 days on the ledger-day
# training surface (v4). The retrospective in
# agent-harness/research/2026-09-02-spa403-ledger-training.md carries the read.
HALF_LIFE_DAYS = 42.0
ROOT_DOW_PRIOR_DAYS = 56.0
CATEGORY_PRIOR_DAYS = 28.0
CROSS_STORE_PRIOR_DAYS = 14.0
LOCAL_ITEM_PRIOR_DAYS = 14.0
TRACKER_HALVES = 3
TRACKER_HALF_DAYS = 14
TRACKER_SUPPORT_FLOOR = 5.0
TRACKER_DEADBAND = 0.05
TRACKER_SHRINK = 60.0
TRACKER_CAP = (0.7, 1.4)
NO_C2 = "__NO_C2__"
NO_C3 = "__NO_C3__"
EPS = 1e-8


Counts = tuple[float, float, float]


@dataclass(frozen=True)
class DemandObservation:
    sellable_item_id: int
    location_id: int
    inventory_date: date
    demand_units: float
    c2: str = NO_C2
    c3: str = NO_C3


@dataclass(frozen=True)
class ItemForecast:
    sellable_item_id: int
    location_id: int
    model_name: str
    occurrence_probabilities: tuple[float, ...]
    geometric_q: float
    tracker_multiplier: float
    local_effective_days: float
    cross_store_effective_days: float
    taxonomy_effective_days: float

    @property
    def expected_units(self) -> tuple[float, ...]:
        return tuple(value / self.geometric_q for value in self.occurrence_probabilities)


def _add(left: Counts, right: Counts) -> Counts:
    return tuple(a + b for a, b in zip(left, right, strict=True))  # type: ignore[return-value]


def _subtract(total: Counts | None, part: Counts | None) -> Counts:
    total = total or (0.0, 0.0, 0.0)
    part = part or (0.0, 0.0, 0.0)
    result = tuple(max(0.0, a - b) for a, b in zip(total, part, strict=True))
    return result  # type: ignore[return-value]


def _update_p(parent: float, counts: Counts, strength: float) -> float:
    exposure, positive, _ = counts
    return (parent * strength + positive) / (strength + exposure)


def _update_pq(parent_p: float, parent_q: float, counts: Counts, strength: float) -> tuple[float, float]:
    exposure, positive, excess = counts
    p = (parent_p * strength + positive) / (strength + exposure)
    q = (parent_q * strength + positive) / (strength + positive + excess)
    return p, q


class ForecastContext:
    """Weighted sufficient statistics for one target store and fit origin."""

    def __init__(self, target_location_id: int, origin: date) -> None:
        self.target_location_id = target_location_id
        self.origin = origin
        self.root: Counts = (0.0, 0.0, 0.0)
        self.root_dow: dict[int, Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.c2: dict[str, Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.c2_c3: dict[tuple[str, str], Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.item_c2: dict[tuple[int, str], Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.item_c2_c3: dict[tuple[int, str, str], Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.local: dict[int, Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.local_dow: dict[tuple[int, int], Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.local_28: dict[int, Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.local_dow_28: dict[tuple[int, int], Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))
        self.cross: dict[int, Counts] = defaultdict(lambda: (0.0, 0.0, 0.0))

    def add(self, observation: DemandObservation) -> None:
        age = (self.origin - observation.inventory_date).days
        if age < 0 or age >= HISTORY_DAYS:
            return
        weight = 0.5 ** (age / HALF_LIFE_DAYS)
        positive = weight if observation.demand_units > 0 else 0.0
        excess = weight * max(observation.demand_units - 1.0, 0.0)
        counts = (weight, positive, excess)
        item = observation.sellable_item_id
        c2 = observation.c2 or NO_C2
        c3 = observation.c3 or NO_C3
        if observation.location_id != self.target_location_id:
            self.cross[item] = _add(self.cross[item], counts)
            return
        dow = observation.inventory_date.weekday()
        self.root = _add(self.root, counts)
        self.root_dow[dow] = _add(self.root_dow[dow], counts)
        self.c2[c2] = _add(self.c2[c2], counts)
        self.c2_c3[(c2, c3)] = _add(self.c2_c3[(c2, c3)], counts)
        self.item_c2[(item, c2)] = _add(self.item_c2[(item, c2)], counts)
        self.item_c2_c3[(item, c2, c3)] = _add(self.item_c2_c3[(item, c2, c3)], counts)
        self.local[item] = _add(self.local[item], counts)
        self.local_dow[(item, dow)] = _add(self.local_dow[(item, dow)], counts)
        if age < 28:
            raw_counts = (
                1.0,
                1.0 if observation.demand_units > 0 else 0.0,
                max(observation.demand_units - 1.0, 0.0),
            )
            self.local_28[item] = _add(self.local_28[item], raw_counts)
            self.local_dow_28[(item, dow)] = _add(
                self.local_dow_28[(item, dow)], raw_counts
            )

    def _root_for_item(self, item: int) -> tuple[float, float, tuple[float, ...]]:
        exposure, positive, excess = _subtract(self.root, self.local.get(item))
        root_p = (0.5 + positive) / (1.0 + exposure)
        root_q = (0.5 + positive) / (1.0 + positive + excess)
        dow_p = []
        for dow in range(7):
            counts = _subtract(self.root_dow.get(dow), self.local_dow.get((item, dow)))
            dow_p.append(_update_p(root_p, counts, ROOT_DOW_PRIOR_DAYS))
        factors = [value / max(root_p, 1e-12) for value in dow_p]
        average = sum(factors) / 7.0
        return root_p, root_q, tuple(value / average for value in factors)

    def forecast(
        self,
        *,
        item: int,
        c2: str,
        c3: str,
        future_dates: Sequence[date],
        model_name: str,
        tracker_multiplier: float = 1.0,
        occurrence_probability_cap: float | None = None,
    ) -> ItemForecast:
        """Return the versioned forecast for one item at this store.

        ``occurrence_probability_cap`` is the SPA-397 phantom-residual guard:
        when suspect zero-sale days were removed from exposure, the item's
        occurrence probability may not rise above its pre-run rate. ``None``
        (the default) leaves the frozen Cycle 37A arithmetic untouched.
        """

        root_p, root_q, dow_factor = self._root_for_item(item)
        parent_p, parent_q = root_p, root_q
        taxonomy_days = 0.0
        cross_days = 0.0
        if model_name == "latest":
            c2_leave_item = _subtract(self.c2.get(c2), self.item_c2.get((item, c2)))
            c3_peer = _subtract(
                self.c2_c3.get((c2, c3)),
                self.item_c2_c3.get((item, c2, c3)),
            )
            c2_siblings = _subtract(c2_leave_item, c3_peer)
            if c2 != NO_C2:
                parent_p, parent_q = _update_pq(parent_p, parent_q, c2_siblings, CATEGORY_PRIOR_DAYS)
                taxonomy_days += c2_siblings[0]
            if c3 != NO_C3:
                parent_p, parent_q = _update_pq(parent_p, parent_q, c3_peer, CATEGORY_PRIOR_DAYS)
                taxonomy_days += c3_peer[0]
            cross = self.cross.get(item, (0.0, 0.0, 0.0))
            parent_p, parent_q = _update_pq(parent_p, parent_q, cross, CROSS_STORE_PRIOR_DAYS)
            cross_days = cross[0]

        local = self.local.get(item, (0.0, 0.0, 0.0))
        item_p, item_q = _update_pq(parent_p, parent_q, local, LOCAL_ITEM_PRIOR_DAYS)
        if occurrence_probability_cap is not None and model_name == "latest":
            item_p = min(item_p, float(occurrence_probability_cap))
        item_p = min(max(item_p, EPS), 1.0 - EPS)
        item_q = min(max(item_q, EPS), 1.0 - EPS)
        if model_name == "latest":
            p_days = [item_p * dow_factor[value.weekday()] * tracker_multiplier for value in future_dates]
        elif model_name == "trailing_28":
            exposure, positive, excess = self.local_28.get(item, (0.0, 0.0, 0.0))
            item_p = (0.5 + positive) / (1.0 + exposure)
            item_q = (0.5 + positive) / (1.0 + positive + excess)
            p_days = [item_p for _ in future_dates]
        elif model_name == "same_weekday":
            exposure, positive, excess = self.local_28.get(item, (0.0, 0.0, 0.0))
            item_p = (0.5 + positive) / (1.0 + exposure)
            item_q = (0.5 + positive) / (1.0 + positive + excess)
            p_days = [
                _update_p(item_p, self.local_dow_28.get((item, value.weekday()), (0.0, 0.0, 0.0)), 4.0)
                for value in future_dates
            ]
        else:
            raise ValueError(f"unsupported forecast model: {model_name}")
        p_days = tuple(min(max(value, EPS), 1.0 - EPS) for value in p_days)
        return ItemForecast(
            sellable_item_id=item,
            location_id=self.target_location_id,
            model_name=model_name,
            occurrence_probabilities=p_days,
            geometric_q=item_q,
            tracker_multiplier=tracker_multiplier,
            local_effective_days=local[0],
            cross_store_effective_days=cross_days,
            taxonomy_effective_days=taxonomy_days,
        )


def build_contexts(
    observations: Iterable[DemandObservation],
    *,
    target_location_ids: Sequence[int],
    origin: date,
) -> dict[int, ForecastContext]:
    contexts = {location: ForecastContext(location, origin) for location in target_location_ids}
    for observation in observations:
        for context in contexts.values():
            context.add(observation)
    return contexts


def daily_quantile(p: float, q: float, level: float) -> int:
    if level <= 1.0 - p:
        return 0
    remainder = 1.0 - q
    if remainder <= 1e-14:
        return 1
    return max(1, math.ceil(math.log((1.0 - level) / p) / math.log(remainder)))


def compound_pmf(probabilities: Sequence[float], q: float, tolerance: float = 1e-11) -> tuple[float, ...]:
    """Exact sum PMF, mixing positive-day counts with negative binomials."""

    if not probabilities:
        return (1.0,)
    q = min(max(q, EPS), 1.0 - EPS)
    positive_days = [1.0]
    for p in probabilities:
        updated = [0.0] * (len(positive_days) + 1)
        for count, mass in enumerate(positive_days):
            updated[count] += mass * (1.0 - p)
            updated[count + 1] += mass * p
        positive_days = updated

    # Build each negative-binomial component by recurrence and stop only when
    # the weighted omitted mass is below the declared tolerance.
    result = [positive_days[0]]
    omitted = 1.0 - positive_days[0]
    failures = 0
    component_mass = [q**count if count else 1.0 for count in range(len(positive_days))]
    cumulative = [0.0 for _ in component_mass]
    while omitted > tolerance and len(result) < 10_001:
        units = failures + 1
        result.append(0.0)
        for count in range(1, len(positive_days)):
            if units < count:
                continue
            component_failures = units - count
            if component_failures == 0:
                mass = component_mass[count]
            else:
                prior = component_mass[count]
                mass = prior * (component_failures + count - 1) / component_failures * (1.0 - q)
                component_mass[count] = mass
            result[units] += positive_days[count] * mass
            cumulative[count] += mass
        failures += 1
        omitted = sum(
            positive_days[count] * max(0.0, 1.0 - cumulative[count])
            for count in range(1, len(positive_days))
        )
    if omitted > tolerance:
        raise RuntimeError(
            "hurdle-geometric PMF exceeded the 10,001-unit support limit; "
            "refusing to renormalize omitted demand tail mass"
        )
    mass = sum(result)
    if mass <= 0 or not math.isfinite(mass):
        raise RuntimeError("invalid hurdle-geometric PMF")
    return tuple(value / mass for value in result)


def compound_pmf_prefixes(
    probabilities: Sequence[float],
    q: float,
    tolerance: float = 1e-11,
) -> tuple[tuple[float, ...], ...]:
    """Return each growing-prefix PMF without refitting every prior day.

    Extending a hurdle-geometric sum by one day can be evaluated in one pass:
    the geometric convolution at unit ``n`` is the prior convolution times
    ``1-q`` plus ``q`` times the previous PMF at ``n-1``.  This preserves the
    exact model while avoiding a complete ``compound_pmf`` rebuild for every
    daily planning checkpoint.
    """

    q = min(max(q, EPS), 1.0 - EPS)
    current: tuple[float, ...] = (1.0,)
    prefixes: list[tuple[float, ...]] = []
    for probability in probabilities:
        p = float(probability)
        if not 0.0 <= p <= 1.0 or not math.isfinite(p):
            raise ValueError("occurrence probabilities must be finite values from 0 to 1")
        remainder = 1.0 - q
        geometric_convolution = 0.0
        updated: list[float] = []
        cumulative = 0.0
        units = 0
        while len(updated) < 10_001:
            prior_mass = current[units] if units < len(current) else 0.0
            if units == 0:
                mass = (1.0 - p) * prior_mass
            else:
                preceding = current[units - 1] if units - 1 < len(current) else 0.0
                geometric_convolution = (
                    remainder * geometric_convolution + q * preceding
                )
                mass = (1.0 - p) * prior_mass + p * geometric_convolution
            updated.append(mass)
            cumulative += mass
            if units >= len(current) - 1 and 1.0 - cumulative <= tolerance:
                break
            units += 1
        omitted = max(0.0, 1.0 - cumulative)
        if omitted > tolerance:
            raise RuntimeError(
                "hurdle-geometric prefix PMF exceeded the 10,001-unit support "
                "limit; refusing to renormalize omitted demand tail mass"
            )
        total = sum(updated)
        if total <= 0 or not math.isfinite(total):
            raise RuntimeError("invalid hurdle-geometric prefix PMF")
        current = tuple(value / total for value in updated)
        prefixes.append(current)
    return tuple(prefixes)


def pmf_quantile(pmf: Sequence[float], level: float) -> int:
    cumulative = 0.0
    for units, probability in enumerate(pmf):
        cumulative += probability
        if cumulative + 1e-15 >= level:
            return units
    return len(pmf) - 1


def tail_probability(pmf: Sequence[float], available_units: float) -> float:
    threshold = math.floor(available_units)
    if threshold < 0:
        return 1.0
    return max(0.0, 1.0 - sum(pmf[: threshold + 1]))


def service_percentile_for_horizon(days: int) -> float:
    """Raw mapping to the ~90% objective on the completed evidence surface.

    Cycle 39 (SPA-375): completing the quiet-month evidence deflates
    occurrence chain-wide, so the arm steps up one level to keep the same
    physical units on live items — P90 for short windows, P95 beyond —
    ratified seasonal-provisional (fit Jan-May 2026, validated May-Jul)
    with a winter re-read scheduled in SPA-375 acceptance.
    """

    if days <= 14:
        return 0.90
    return 0.95


def service_arm(level: float) -> str:
    return f"P{round(level * 100):02d}"


def rounded_order_quantity(raw_need: int, order_step_units: float) -> int:
    if raw_need <= 0:
        return 0
    if order_step_units <= 0 or not math.isclose(
        order_step_units, round(order_step_units), abs_tol=1e-9
    ):
        raise ValueError("order step must be a positive whole number of selling units")
    step = int(round(order_step_units))
    return math.ceil(raw_need / step) * step


def future_dates(origin: date, horizon_days: int) -> tuple[date, ...]:
    return tuple(origin + timedelta(days=offset) for offset in range(1, horizon_days + 1))
