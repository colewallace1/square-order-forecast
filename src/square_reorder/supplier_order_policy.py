# Copied byte for byte from the original buying planner (src/fina_coach/supplier_order_policy.py, commit 2112205a).
# Kept identical so results match the original's; read CONTRIBUTING.md before editing.
# SPA-nnn and research paths in comments refer to the original planner's tracker and notes.
"""Hybrid supplier sizing for the weekly buying plan.

Supplier quantities pool chain demand above protected, reachable store floors.
Warehouse-to-store review remains daily and is simulated only to decide how
much supplier inventory must reach the Warehouse. Vendor minimums classify the
resulting cart as place-now or wait-for-minimum; they never increase item need.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import math
from typing import Any, Iterable, Mapping, Sequence

from .demand_forecast import pmf_quantile
from .warehouse_supply import (
    allocate_scarce_warehouse,
    simulate_timed_service,
    timed_top_up_need,
)


@dataclass(frozen=True)
class StoreSupplyState:
    location_id: int
    service_level: float
    on_hand_units: float
    fixed_inbound_by_day: Mapping[int, float]
    daily_pmfs: tuple[tuple[float, ...], ...]


@dataclass(frozen=True)
class CaseCostInputs:
    """SPA-398 cost inputs for the case deferral and marginal-case tests.

    ``carrying_rate_annual`` and the decline signal are operator policy;
    ``decline_signal`` is 1.0 when the item shows a decline (dead-stock
    exposure applies to the whole surplus cost) and 0.0 otherwise.
    """

    unit_cost_cents: int
    gross_margin_cents: int
    carrying_rate_annual: float
    decline_signal: float = 0.0
    decline_reason: str | None = None
    max_weeks_to_sell: float = 104.0


@dataclass(frozen=True)
class CaseCostTest:
    """Outcome of the SPA-398 cost comparison on one supplier decision.

    ``state`` is one of ``case_kept`` (the cost test favoured buying),
    ``case_deferred`` (the chain test passed at zero and waiting is cheaper
    than carrying the surplus), ``marginal_case_dropped`` (the N-th case did
    not earn its carrying cost, the order sits below the selected service
    arm), or ``not_applicable`` (no pack rounding to judge).
    """

    state: str
    chain_passes_at_zero: bool
    selected_rounded_units: int
    final_rounded_units: int
    deferred_units: int
    below_selected_arm: bool
    chain_weekly_rate_units: float
    floor_shortfall_units: int
    floor_shortfall_by_store: Mapping[int, int]
    expected_lost_units_if_deferred: float | None
    expected_lost_margin_cents: float | None
    surplus_units: int | None
    weeks_to_sell_surplus: float | None
    surplus_carrying_cost_cents: float | None
    dead_stock_exposure_cents: float | None
    decline_reason: str | None


@dataclass(frozen=True)
class SupplierQuantityDecision:
    state: str
    exact_units: int | None
    rounded_units: int | None
    chain_service_target: float
    chain_target_units: int
    base_supply_units: float
    post_receipt_unfilled_floor_units: int | None
    # Populated by the planner's governed counterfactual: the exact supplier
    # need with Warehouse supply removed, and the marginal credit contributed
    # by that supply. The core sizing function remains reusable on either
    # side of the comparison.
    gross_gap_units: int | None = None
    warehouse_credit_units: int | None = None
    cost_test: CaseCostTest | None = None
    # SPA-398: why the cost test could or could not run ('complete',
    # 'margin_unavailable', 'unit_cost_unavailable',
    # 'decline_evidence_unavailable'); set by the planner.
    cost_input_state: str | None = None


@dataclass(frozen=True)
class CartConstraintEvaluation:
    state: str
    checkout_eligible: bool
    minimum_value: float | None
    minimum_unit: str | None
    achieved_value: float | None
    gap: float | None
    total_units: int
    total_spend_cents: int | None
    total_cases: float | None
    reason_codes: tuple[str, ...]


def evaluate_cart_constraints(
    lines: Sequence[Mapping[str, Any]],
    *,
    minimum_value: float | None,
    minimum_unit: str | None,
) -> CartConstraintEvaluation:
    """Evaluate checkout constraints from normalized supplier line quantities.

    This function is the shared authority for full planning and lightweight
    term-impact previews. It never changes order quantities to reach a cart
    minimum; it only classifies the normalized cart it receives.
    """

    ordering_lines = [line for line in lines if int(line.get("rounded") or 0) > 0]
    total_units = sum(int(line.get("rounded") or 0) for line in ordering_lines)
    total_spend_cents = (
        sum(int(line["spend"]) for line in ordering_lines)
        if ordering_lines and all(line.get("spend") is not None for line in ordering_lines)
        else None
    )
    total_cases = (
        sum(
            float(line["rounded"]) / float(line["order_quantity"])
            for line in ordering_lines
        )
        if ordering_lines
        and all(
            line.get("order_quantity_type") == "cases"
            and line.get("order_quantity")
            and float(line["order_quantity"]) > 0
            for line in ordering_lines
        )
        else None
    )
    unit = str(minimum_unit or "") or None
    minimum = float(minimum_value) if minimum_value is not None else None
    reason_codes: list[str] = []
    achieved: float | None = None

    if not ordering_lines:
        reason_codes.append("empty_cart")
    if minimum is None or unit is None:
        reason_codes.append("minimum_evidence_missing")
    elif not math.isfinite(minimum) or minimum < 0:
        reason_codes.append("minimum_value_invalid")
    elif unit == "dollars":
        if total_spend_cents is None:
            reason_codes.append("unit_cost_missing")
        else:
            achieved = total_spend_cents / 100.0
    elif unit == "cases":
        if total_cases is None:
            reason_codes.append("case_quantity_missing")
        else:
            achieved = total_cases
    elif unit == "units":
        achieved = float(total_units)
    elif unit == "none":
        achieved = 0.0
    else:
        reason_codes.append("unsupported_minimum_unit")

    gap = (
        max(minimum - achieved, 0.0)
        if minimum is not None and achieved is not None
        else None
    )
    if achieved is not None and minimum is not None:
        reason_codes.append("minimum_met" if gap is not None and gap <= 1e-9 else "minimum_not_met")
    checkout_eligible = bool(
        total_units > 0
        and achieved is not None
        and minimum is not None
        and gap is not None
        and gap <= 1e-9
    )
    if checkout_eligible:
        state = "eligible"
    elif achieved is not None and gap is not None:
        state = "below_minimum" if gap > 1e-9 else "empty"
    else:
        state = "unverified"
    return CartConstraintEvaluation(
        state=state,
        checkout_eligible=checkout_eligible,
        minimum_value=minimum,
        minimum_unit=unit,
        achieved_value=achieved,
        gap=gap,
        total_units=total_units,
        total_spend_cents=total_spend_cents,
        total_cases=total_cases,
        reason_codes=tuple(reason_codes),
    )


def convolve_pmfs(pmfs: Iterable[Sequence[float]]) -> tuple[float, ...]:
    result: tuple[float, ...] = (1.0,)
    for pmf in pmfs:
        updated = [0.0] * (len(result) + len(pmf) - 1)
        for left_units, left_mass in enumerate(result):
            for right_units, right_mass in enumerate(pmf):
                updated[left_units + right_units] += left_mass * float(right_mass)
        result = tuple(updated)
    mass = sum(result)
    if mass <= 0 or not math.isfinite(mass):
        raise ValueError("invalid demand probability mass")
    return tuple(value / mass for value in result)


def _cdf_at(pmf: Sequence[float], units: float) -> float:
    threshold = math.floor(units)
    if threshold < 0:
        return 0.0
    return min(1.0, sum(float(value) for value in pmf[: threshold + 1]))


def _expected_path_floor_schedule(
    *,
    stores: Sequence[StoreSupplyState],
    horizon_days: int,
    transfer_shelf_ready_days: int,
    warehouse_opening_units: int,
    warehouse_fixed_inbound_by_day: Mapping[int, float],
    supplier_receipt_day: int,
    supplier_units: int,
) -> dict[str, Any]:
    store_inventory = {
        store.location_id: float(store.on_hand_units) for store in stores
    }
    scheduled: dict[int, dict[int, float]] = {
        store.location_id: defaultdict(float) for store in stores
    }
    warehouse = float(warehouse_opening_units)
    unfilled_post_receipt = 0
    unfilled_by_store: dict[int, int] = defaultdict(int)

    def review(review_day: int) -> None:
        nonlocal warehouse, unfilled_post_receipt
        arrival_day = review_day + transfer_shelf_ready_days
        if arrival_day > horizon_days:
            return
        rows: list[dict[str, Any]] = []
        for store in stores:
            end_day = min(review_day + transfer_shelf_ready_days + 1, horizon_days)
            absolute_days = list(range(review_day + 1, end_day + 1))
            pmfs = tuple(store.daily_pmfs[day - 1] for day in absolute_days)
            relative_inbound: dict[int, float] = defaultdict(float)
            for absolute_day in absolute_days:
                relative_day = absolute_day - review_day
                relative_inbound[relative_day] += max(
                    float(store.fixed_inbound_by_day.get(absolute_day, 0.0)),
                    0.0,
                )
                relative_inbound[relative_day] += max(
                    float(scheduled[store.location_id].get(absolute_day, 0.0)),
                    0.0,
                )
            target = pmf_quantile(convolve_pmfs(pmfs), store.service_level)
            trigger, exact_need, _baseline_service = timed_top_up_need(
                pmfs,
                service_level=store.service_level,
                initial_on_hand_units=max(store_inventory[store.location_id], 0.0),
                inbound_by_day=relative_inbound,
                top_up_arrival_day=transfer_shelf_ready_days,
                maximum_top_up_units=target,
            )
            rows.append(
                {
                    "location_id": store.location_id,
                    "strict_service_shortfall_trigger": trigger,
                    "exact_top_up_need_units": exact_need,
                    "allocated_top_up_units": 0,
                    "shelf_ready_day": transfer_shelf_ready_days,
                    "store_on_hand_units": max(
                        store_inventory[store.location_id], 0.0
                    ),
                    "_daily_pmfs": pmfs,
                    "_inbound_by_day": dict(relative_inbound),
                }
            )
        before = int(math.floor(max(warehouse, 0.0)))
        remaining = allocate_scarce_warehouse(rows, before)
        warehouse -= before - remaining
        for row in rows:
            units = int(row["allocated_top_up_units"])
            if review_day >= supplier_receipt_day:
                unfilled = max(int(row["exact_top_up_need_units"]) - units, 0)
                unfilled_post_receipt += unfilled
                if unfilled:
                    # The gate sums every review; the reported shortfall is the
                    # peak a store asked for on any one review, so a one-unit
                    # gap that persists ten days reads as one unit, not ten.
                    location = int(row["location_id"])
                    unfilled_by_store[location] = max(
                        unfilled_by_store[location], unfilled
                    )
            if units:
                scheduled[int(row["location_id"])][arrival_day] += units

    review(0)
    for day in range(1, horizon_days + 1):
        warehouse += max(
            float(warehouse_fixed_inbound_by_day.get(day, 0.0)),
            0.0,
        )
        if day == supplier_receipt_day:
            warehouse += supplier_units
        for store in stores:
            location = store.location_id
            store_inventory[location] += max(
                float(store.fixed_inbound_by_day.get(day, 0.0)), 0.0
            )
            store_inventory[location] += max(
                float(scheduled[location].get(day, 0.0)), 0.0
            )
            expected_demand = sum(
                units * probability
                for units, probability in enumerate(store.daily_pmfs[day - 1])
            )
            store_inventory[location] = max(
                store_inventory[location] - expected_demand,
                0.0,
            )
        if day < horizon_days:
            review(day)
    # SPA-398: expected lost units under this supplier quantity, from the
    # timed service simulation over each store's demand distribution given
    # the Warehouse top-ups the expected path scheduled. This is the
    # quantity the case cost tests price; it never changes the schedule.
    expected_lost_units = 0.0
    for store in stores:
        inbound: dict[int, float] = defaultdict(float)
        for day, units in store.fixed_inbound_by_day.items():
            if 1 <= int(day) <= horizon_days:
                inbound[int(day)] += max(float(units), 0.0)
        for day, units in scheduled[store.location_id].items():
            if 1 <= int(day) <= horizon_days:
                inbound[int(day)] += max(float(units), 0.0)
        lost, _service = simulate_timed_service(
            store.daily_pmfs[:horizon_days],
            initial_on_hand_units=max(float(store.on_hand_units), 0.0),
            inbound_by_day=dict(inbound),
        )
        expected_lost_units += lost
    return {
        "post_receipt_unfilled_floor_units": unfilled_post_receipt,
        "unfilled_floor_units_by_store": dict(unfilled_by_store),
        "expected_lost_units": expected_lost_units,
        "scheduled": {
            location: dict(days) for location, days in scheduled.items()
        },
    }


@lru_cache(maxsize=1)
def _chain_pmf(store_pmfs: tuple[tuple[tuple[float, ...], ...], ...]) -> tuple[float, ...]:
    """The adjacent actual/gross Warehouse decisions share these exact inputs.

    Keep store/day order and the existing convolution arithmetic. All service,
    stock, inbound, cost and timing calculations still read their current inputs.
    One immutable result is retained; no retailer/product/run ID is a cache key.
    """
    return convolve_pmfs(convolve_pmfs(pmfs) for pmfs in store_pmfs)


def size_supplier_quantity(
    *,
    stores: Sequence[StoreSupplyState],
    horizon_days: int,
    transfer_shelf_ready_days: int,
    warehouse_opening_units: int,
    supplier_receipt_day: int,
    order_quantity_type: str | None,
    order_step_units: float | None,
    warehouse_fixed_inbound_by_day: Mapping[int, float] | None = None,
    cost_inputs: CaseCostInputs | None = None,
) -> SupplierQuantityDecision:
    """Return the least supplier quantity satisfying chain and local service.

    Inventory above protected reachable store floors contributes to the pooled
    chain target. Only Warehouse inventory is available for a future store
    top-up. The exact quantity is calculated at unit grain and the rounded
    quantity is the smallest legal item denomination that passes both tests.
    """

    warehouse_fixed_inbound_by_day = dict(warehouse_fixed_inbound_by_day or {})
    target_stores = [
        store
        for store in stores
        if store.service_level > 0
    ]
    if not target_stores:
        return SupplierQuantityDecision(
            state="complete",
            exact_units=0,
            rounded_units=0,
            chain_service_target=0.0,
            chain_target_units=0,
            base_supply_units=float(warehouse_opening_units) + sum(
                max(float(units), 0.0)
                for day, units in warehouse_fixed_inbound_by_day.items()
                if int(day) <= horizon_days
            ),
            post_receipt_unfilled_floor_units=0,
        )
    chain_pmf = _chain_pmf(tuple(tuple(tuple(pmf) for pmf in store.daily_pmfs[:horizon_days])
                                 for store in target_stores))
    chain_service = max(store.service_level for store in target_stores)
    chain_target = pmf_quantile(chain_pmf, chain_service)
    base_supply = (
        float(warehouse_opening_units)
        + sum(
            max(float(units), 0.0)
            for day, units in warehouse_fixed_inbound_by_day.items()
            if int(day) <= horizon_days
        )
        + sum(
            store.on_hand_units
            + sum(
                max(float(units), 0.0)
                for day, units in store.fixed_inbound_by_day.items()
                if int(day) <= horizon_days
            )
            for store in target_stores
        )
    )
    schedule_cache: dict[int, dict[str, Any]] = {}

    def schedule(units: int) -> dict[str, Any]:
        if units not in schedule_cache:
            schedule_cache[units] = _expected_path_floor_schedule(
                stores=stores,
                horizon_days=horizon_days,
                transfer_shelf_ready_days=transfer_shelf_ready_days,
                warehouse_opening_units=warehouse_opening_units,
                warehouse_fixed_inbound_by_day=warehouse_fixed_inbound_by_day,
                supplier_receipt_day=supplier_receipt_day,
                supplier_units=units,
            )
        return schedule_cache[units]

    def passes(units: int) -> bool:
        return (
            _cdf_at(chain_pmf, base_supply + units) + 1e-12 >= chain_service
            and int(schedule(units)["post_receipt_unfilled_floor_units"]) == 0
        )

    step = float(order_step_units or 0.0)
    legal_step = (
        order_quantity_type in {"cases", "units"}
        and step > 0
        and math.isfinite(step)
        and step.is_integer()
    )
    if not legal_step:
        if passes(0):
            return SupplierQuantityDecision(
                state="complete",
                exact_units=0,
                rounded_units=0,
                chain_service_target=chain_service,
                chain_target_units=chain_target,
                base_supply_units=base_supply,
                post_receipt_unfilled_floor_units=0,
            )
        failing_units = 0
        upper_units = 1
        while not passes(upper_units):
            failing_units = upper_units
            upper_units *= 2
            if upper_units > 20_000:
                raise RuntimeError(
                    "hybrid exact supplier quantity search exceeded 20,000 units"
                )
        low_units = failing_units + 1
        high_units = upper_units
        while low_units < high_units:
            middle = (low_units + high_units) // 2
            if passes(middle):
                high_units = middle
            else:
                low_units = middle + 1
        return SupplierQuantityDecision(
            state="missing_order_step",
            exact_units=low_units,
            rounded_units=None,
            chain_service_target=chain_service,
            chain_target_units=chain_target,
            base_supply_units=base_supply,
            post_receipt_unfilled_floor_units=int(
                schedule(low_units)["post_receipt_unfilled_floor_units"]
            ),
        )

    step_units = int(step)
    chain_gap = max(float(chain_target) - base_supply, 0.0)
    lower_pack = max(int(math.ceil(chain_gap / step_units - 1e-12)), 0)
    if passes(lower_pack * step_units):
        upper_pack = lower_pack
        failing_pack = -1
    else:
        failing_pack = lower_pack
        upper_pack = max(lower_pack + 1, 1)
        while not passes(upper_pack * step_units):
            failing_pack = upper_pack
            upper_pack *= 2
            if upper_pack * step_units > 20_000:
                raise RuntimeError("hybrid supplier quantity search exceeded 20,000 units")
    low = failing_pack + 1
    high = upper_pack
    while low < high:
        middle = (low + high) // 2
        if passes(middle * step_units):
            high = middle
        else:
            low = middle + 1
    rounded = low * step_units
    exact_low = 0
    exact_high = rounded
    while exact_low < exact_high:
        middle = (exact_low + exact_high) // 2
        if passes(middle):
            exact_high = middle
        else:
            exact_low = middle + 1
    cost_test = None
    # SPA-398 prices cases. A unit-denominated step has no case to defer or
    # to weigh as a marginal case; the tests do not run on it.
    if cost_inputs is not None and rounded > 0 and order_quantity_type == "cases":
        cost_test = _case_cost_test(
            cost_inputs,
            chain_pmf=chain_pmf,
            base_supply=base_supply,
            horizon_days=horizon_days,
            chain_passes_at_zero=(
                _cdf_at(chain_pmf, base_supply) + 1e-12 >= chain_service
            ),
            step_units=step_units,
            rounded=rounded,
            exact_units=exact_low,
            schedule=schedule,
        )
        if cost_test.state == "case_deferred":
            return SupplierQuantityDecision(
                state="complete",
                exact_units=0,
                rounded_units=0,
                chain_service_target=chain_service,
                chain_target_units=chain_target,
                base_supply_units=base_supply,
                post_receipt_unfilled_floor_units=int(
                    schedule(0)["post_receipt_unfilled_floor_units"]
                ),
                cost_test=cost_test,
            )
        rounded = cost_test.final_rounded_units
    final_schedule = schedule(rounded)
    return SupplierQuantityDecision(
        state="complete",
        exact_units=exact_low,
        rounded_units=rounded,
        chain_service_target=chain_service,
        chain_target_units=chain_target,
        base_supply_units=base_supply,
        post_receipt_unfilled_floor_units=int(
            final_schedule["post_receipt_unfilled_floor_units"]
        ),
        cost_test=cost_test,
    )


def _case_cost_test(
    inputs: CaseCostInputs,
    *,
    chain_pmf: Sequence[float],
    base_supply: float,
    horizon_days: int,
    chain_passes_at_zero: bool,
    step_units: int,
    rounded: int,
    exact_units: int,
    schedule: Any,
) -> CaseCostTest:
    """SPA-389 decisions 1 and 2: price the case before rounding commits it.

    Deferral (decision 1) applies only when the chain service test already
    passes with an order of 0, so fast movers are untouched: defer when the
    expected lost margin from waiting is below the cost of carrying the
    surplus until it sells at the chain rate plus dead-stock exposure.
    Marginal case (decision 2): from the same chain distribution, keep the
    N-th case only when the lost margin it avoids exceeds the cost of
    carrying that case until it sells plus dead-stock exposure. No
    fraction-of-case or lower-arm threshold enters either test.

    Lost units for the deferral come from the timed floor simulation (the
    store either receives the case through Warehouse top-ups or nothing);
    lost units for the marginal case come from the pooled chain demand
    distribution against chain supply, the same distribution the service
    search used to pick N.
    """

    chain_mean = sum(units * probability for units, probability in enumerate(chain_pmf))
    weekly_rate = chain_mean / max(horizon_days, 1) * 7.0
    margin = max(float(inputs.gross_margin_cents), 0.0)
    cost = max(float(inputs.unit_cost_cents), 0.0)
    rate = max(float(inputs.carrying_rate_annual), 0.0)
    decline = min(max(float(inputs.decline_signal), 0.0), 1.0)
    zero_schedule = schedule(0)
    floor_by_store = {
        int(location): int(units)
        for location, units in zero_schedule["unfilled_floor_units_by_store"].items()
    }
    # The reported shortfall is the sum of each store's peak single-review
    # gap, not the gate's every-review sum.
    floor_units = int(sum(floor_by_store.values()))

    def weeks_to_sell(units: float) -> float:
        if units <= 0:
            return 0.0
        if weekly_rate <= 1e-9:
            return float(inputs.max_weeks_to_sell)
        return min(units / weekly_rate, float(inputs.max_weeks_to_sell))

    def lost(units: int) -> float:
        return float(schedule(units)["expected_lost_units"])

    def lost_chain(units: int) -> float:
        supply = float(base_supply) + float(units)
        return sum(
            max(float(demand) - supply, 0.0) * float(probability)
            for demand, probability in enumerate(chain_pmf)
        )

    if chain_passes_at_zero:
        lost_units = max(lost(0) - lost(rounded), 0.0)
        lost_margin = lost_units * margin
        surplus = max(rounded - exact_units, 0)
        weeks = weeks_to_sell(surplus)
        carrying = surplus * cost * rate * weeks / 52.0
        dead_stock = surplus * cost * decline
        deferred = lost_margin < carrying + dead_stock
        return CaseCostTest(
            state="case_deferred" if deferred else "case_kept",
            chain_passes_at_zero=True,
            selected_rounded_units=rounded,
            final_rounded_units=0 if deferred else rounded,
            deferred_units=rounded if deferred else 0,
            below_selected_arm=deferred,
            chain_weekly_rate_units=weekly_rate,
            floor_shortfall_units=floor_units,
            floor_shortfall_by_store=floor_by_store,
            expected_lost_units_if_deferred=lost_units,
            expected_lost_margin_cents=lost_margin,
            surplus_units=surplus,
            weeks_to_sell_surplus=weeks,
            surplus_carrying_cost_cents=carrying,
            dead_stock_exposure_cents=dead_stock,
            decline_reason=inputs.decline_reason,
        )

    cases = rounded // step_units
    lost_avoided = None
    gain = None
    case_weeks = None
    case_carrying = None
    case_dead = None
    final = rounded
    if cases >= 2:
        # Decision 2 compares exactly N-1 cases with N cases: the marginal
        # case the service search added must earn its own carrying cost. The
        # comparison is made once; it never walks the order down further.
        lower = (cases - 1) * step_units
        lost_avoided = max(lost_chain(lower) - lost_chain(rounded), 0.0)
        gain = lost_avoided * margin
        case_weeks = weeks_to_sell(step_units)
        case_carrying = step_units * cost * rate * case_weeks / 52.0
        case_dead = step_units * cost * decline
        if gain <= case_carrying + case_dead:
            final = lower
    return CaseCostTest(
        state="marginal_case_dropped" if final < rounded else "case_kept",
        chain_passes_at_zero=False,
        selected_rounded_units=rounded,
        final_rounded_units=final,
        deferred_units=rounded - final,
        below_selected_arm=final < rounded,
        chain_weekly_rate_units=weekly_rate,
        floor_shortfall_units=floor_units,
        floor_shortfall_by_store=floor_by_store,
        expected_lost_units_if_deferred=lost_avoided,
        expected_lost_margin_cents=gain,
        surplus_units=step_units if cases >= 2 else None,
        weeks_to_sell_surplus=case_weeks,
        surplus_carrying_cost_cents=case_carrying,
        dead_stock_exposure_cents=case_dead,
        decline_reason=inputs.decline_reason,
    )
