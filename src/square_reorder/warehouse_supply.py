# Copied byte for byte from the original buying planner (src/fina_coach/warehouse_supply.py, commit 2112205a).
# Kept identical so results match the original's; read CONTRIBUTING.md before editing.
# SPA-nnn and research paths in comments refer to the original planner's tracker and notes.
"""Warehouse-to-shelf simulation used only to size supplier purchases.

The helpers model where existing Warehouse stock can cover store demand. They
do not create transfer recommendations, actions, or editable allocations.
"""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import math
from typing import Any, Mapping, Sequence


def simulate_timed_service(
    daily_pmfs: Sequence[Sequence[float]], *, initial_on_hand_units: float,
    inbound_by_day: Mapping[int, float], top_up_units: int = 0,
    top_up_arrival_day: int | None = None, service_start_day: int = 1,
) -> tuple[float, float]:
    """Reuse identical pure simulations; retain the original arithmetic."""
    if initial_on_hand_units < 0 or not math.isfinite(initial_on_hand_units):
        raise ValueError("initial on-hand must be finite and nonnegative")
    return _cached_timed_service(
        tuple(tuple(pmf) for pmf in daily_pmfs), initial_on_hand_units,
        tuple(inbound_by_day.get(day, 0.0) for day in range(1,len(daily_pmfs)+1)),
        top_up_units, top_up_arrival_day, service_start_day)


@lru_cache(maxsize=4096)
def _cached_timed_service(pmfs, initial, inbound, top_up, arrival, start):
    return _simulate_timed_service_uncached(
        pmfs, initial_on_hand_units=initial,
        inbound_by_day=dict(enumerate(inbound, start=1)), top_up_units=top_up,
        top_up_arrival_day=arrival, service_start_day=start)


def _simulate_timed_service_uncached(
    daily_pmfs: Sequence[Sequence[float]],
    *,
    initial_on_hand_units: float,
    inbound_by_day: Mapping[int, float],
    top_up_units: int = 0,
    top_up_arrival_day: int | None = None,
    service_start_day: int = 1,
) -> tuple[float, float]:
    """Return expected lost units and no-lost-sale probability by event day."""

    if initial_on_hand_units < 0 or not math.isfinite(initial_on_hand_units):
        raise ValueError("initial on-hand must be finite and nonnegative")
    inventory_mass: dict[float, float] = {float(initial_on_hand_units): 1.0}
    no_loss_mass: dict[float, float] = {float(initial_on_hand_units): 1.0}
    expected_lost = 0.0
    for day, demand_pmf in enumerate(daily_pmfs, start=1):
        if day == service_start_day:
            no_loss_mass = dict(inventory_mass)
        supply = max(float(inbound_by_day.get(day, 0.0)), 0.0)
        if top_up_arrival_day == day:
            supply += max(int(top_up_units), 0)
        next_inventory: dict[float, float] = defaultdict(float)
        for opening_inventory, state_mass in inventory_mass.items():
            available = opening_inventory + supply
            for demand_units, demand_mass in enumerate(demand_pmf):
                path_mass = state_mass * float(demand_mass)
                if path_mass <= 0:
                    continue
                lost = max(float(demand_units) - available, 0.0)
                closing = max(available - float(demand_units), 0.0)
                next_inventory[closing] += path_mass
                expected_lost += path_mass * lost
        next_no_loss: dict[float, float] = defaultdict(float)
        for opening_inventory, state_mass in no_loss_mass.items():
            available = opening_inventory + supply
            for demand_units, demand_mass in enumerate(demand_pmf):
                if float(demand_units) > available + 1e-12:
                    continue
                path_mass = state_mass * float(demand_mass)
                if path_mass <= 0:
                    continue
                closing = max(available - float(demand_units), 0.0)
                next_no_loss[closing] += path_mass
        inventory_mass = dict(next_inventory)
        no_loss_mass = dict(next_no_loss)
    return expected_lost, sum(no_loss_mass.values())


def timed_top_up_need(
    daily_pmfs: Sequence[Sequence[float]],
    *,
    service_level: float,
    initial_on_hand_units: float,
    inbound_by_day: Mapping[int, float],
    top_up_arrival_day: int,
    maximum_top_up_units: int,
) -> tuple[int, int, float]:
    """Find the smallest Warehouse top-up that reaches the attainable floor."""

    _lost, baseline_service = simulate_timed_service(
        daily_pmfs,
        initial_on_hand_units=initial_on_hand_units,
        inbound_by_day=inbound_by_day,
    )
    if service_level <= 0 or baseline_service + 1e-12 >= service_level:
        return 0, 0, baseline_service
    pre_arrival_pmfs = daily_pmfs[: max(top_up_arrival_day - 1, 0)]
    pre_arrival_inbound = {
        day: units for day, units in inbound_by_day.items() if day < top_up_arrival_day
    }
    _lost, pre_arrival_service = simulate_timed_service(
        pre_arrival_pmfs,
        initial_on_hand_units=initial_on_hand_units,
        inbound_by_day=pre_arrival_inbound,
    )
    service_start_day = 1 if pre_arrival_service + 1e-12 >= service_level else top_up_arrival_day
    if service_start_day == 1:
        # These are exactly the baseline simulation's inputs above.
        decision_window_service = baseline_service
    else:
        _lost, decision_window_service = simulate_timed_service(
            daily_pmfs,
            initial_on_hand_units=initial_on_hand_units,
            inbound_by_day=inbound_by_day,
            service_start_day=service_start_day,
        )
    if decision_window_service + 1e-12 >= service_level:
        return 1, 0, baseline_service

    def service_with_top_up(units: int) -> float:
        _lost, service = simulate_timed_service(
            daily_pmfs,
            initial_on_hand_units=initial_on_hand_units,
            inbound_by_day=inbound_by_day,
            top_up_units=units,
            top_up_arrival_day=top_up_arrival_day,
            service_start_day=service_start_day,
        )
        return service

    maximum_support = sum(len(pmf) - 1 for pmf in daily_pmfs)
    upper = max(int(maximum_top_up_units), 1)
    service_at_upper = service_with_top_up(upper)
    while service_at_upper + 1e-12 < service_level and upper < maximum_support:
        upper = min(upper * 2, maximum_support)
        service_at_upper = service_with_top_up(upper)
    if service_at_upper + 1e-12 < service_level:
        raise RuntimeError("timed Warehouse top-up target is unreachable within PMF support")
    lower = 1
    while lower < upper:
        middle = (lower + upper) // 2
        if service_with_top_up(middle) + 1e-12 >= service_level:
            upper = middle
        else:
            lower = middle + 1
    return 1, lower, baseline_service


def _timed_result(row: Mapping[str, Any], top_up_units: int) -> tuple[float, float]:
    return simulate_timed_service(
        row["_daily_pmfs"],
        initial_on_hand_units=float(row["store_on_hand_units"]),
        inbound_by_day=row["_inbound_by_day"],
        top_up_units=top_up_units,
        top_up_arrival_day=int(row["shelf_ready_day"]),
    )


def allocate_scarce_warehouse(rows: Sequence[dict[str, Any]], warehouse_units: int) -> int:
    """Allocate indivisible Warehouse units to the largest loss reduction."""

    remaining = max(int(warehouse_units), 0)
    # During this call only allocated_top_up_units changes. Each row's PMFs,
    # opening stock, inbound and arrival remain fixed; the supplied unit count
    # completes the input to _timed_result. Discard the memo after this call.
    losses: dict[tuple[int, int], float] = {}
    def loss(row: dict[str, Any], units: int) -> float:
        key = (id(row), units)
        if key not in losses:
            losses[key] = _timed_result(row, units)[0]
        return losses[key]
    while remaining:
        candidates = [
            row
            for row in rows
            if int(row["allocated_top_up_units"]) < int(row["exact_top_up_need_units"])
        ]
        if not candidates:
            break
        selected = min(
            candidates,
            key=lambda row: (
                -(
                    loss(row, int(row["allocated_top_up_units"]))
                    - loss(row, int(row["allocated_top_up_units"]) + 1)
                ),
                int(row["location_id"]),
            ),
        )
        selected["allocated_top_up_units"] = int(selected["allocated_top_up_units"]) + 1
        remaining -= 1
    return remaining
