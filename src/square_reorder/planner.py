"""Turn daily sales, stock, and vendor terms into suggested purchase orders.

Pure functions over the records in ``data.py``; no file or network access.
The forecast (``demand_forecast``) and the order sizing
(``supplier_order_policy`` with ``warehouse_supply``) are copied unchanged
from the original buying planner; this module only prepares their inputs and
reads their answers.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Mapping, Sequence

from . import demand_forecast as model
from .data import CatalogEntry, Item, Sale, Vendor, decimal_text, dollars, to_cents
from .supplier_order_policy import CaseCostInputs, StoreSupplyState, size_supplier_quantity

DEFAULT_LEAD_TIME_DAYS = 7
DEFAULT_ORDER_EVERY_DAYS = 7
DEFAULT_RECEIVING_DAYS = 1
DEFAULT_TRANSFER_DAYS = 3
DEFAULT_CARRYING_RATE = 0.20  # yearly cost of holding stock, as a share of its cost
MAX_HORIZON_DAYS = 60
# Thresholds for the cost test's decline signal.
DECLINE_ZERO_SALES_EXPOSED_DAYS = 28
DECLINE_RECENT_TO_PRIOR_RATIO = 0.5

StockHistory = Mapping[tuple[str, str, date], float]


@dataclass(frozen=True)
class OrderLine:
    vendor: str
    location: str
    variation_id: str
    sku: str
    name: str
    on_hand: float | None  # as reported; None when there is no stock row
    expected_units: float  # mean demand over the horizon
    target_units: int  # demand quantile at the service level
    service_level: float
    horizon_days: int
    order_units: int
    case_pack: int | None
    unit_cost_cents: int | None
    flags: tuple[str, ...] = ()
    exact_units: int | None = None  # the sizing's unit need before case rounding
    cost_test: str = ""  # case_kept | case_deferred | marginal_case_dropped, or blank

    @property
    def order_cases(self) -> int | None:
        return self.order_units // self.case_pack if self.case_pack else None

    @property
    def line_cost_cents(self) -> int | None:
        if self.unit_cost_cents is None:
            return None
        return self.unit_cost_cents * self.order_units


@dataclass(frozen=True)
class Cart:
    vendor: str
    location: str
    status: str  # ready | below_minimum | no_minimum_on_file | cost_missing | case_pack_missing
    total_cents: int  # lines with a known unit cost only
    minimum: str
    gap: str
    lines: tuple[OrderLine, ...]


@dataclass(frozen=True)
class ForecastRow:
    variation_id: str
    location_id: str
    expected_per_week: float | None
    on_hand: float | None
    weeks_of_cover: float | None
    history_days: int
    service_level: float | None = None


@dataclass(frozen=True)
class NeedsVendor:
    """An item that sold but has no vendor in items.csv, so it gets no order line."""
    variation_id: str
    sku: str
    gtin: str
    name: str
    reason: str  # not_in_items_csv | vendor_blank
    units_sold: float  # net units sold at the stores over the history window
    expected_per_week: float  # forecast demand, summed over the stores


@dataclass(frozen=True)
class Plan:
    as_of: date
    warehouse: str | None  # None: one order per store
    carts: tuple[Cart, ...]
    forecasts: tuple[ForecastRow, ...]
    no_history: tuple[str, ...] = field(default=())  # variation ids not forecast
    deferred: tuple[tuple[str, str], ...] = field(default=())  # (variation, location) the cost test held back
    not_sized: tuple[tuple[str, str, str], ...] = field(default=())  # (variation, location, reason)
    stock_history_used: bool = False
    needs_vendor: tuple[NeedsVendor, ...] = field(default=())  # sold, but no vendor: not ordered


@dataclass(frozen=True)
class Terms:
    vendor_name: str
    vendor: Vendor | None
    pre_receipt_days: int  # days after as-of until a new order is on the store shelf
    horizon_days: int
    supplier_receipt_day: int  # day the vendor's delivery lands (warehouse, or store back room)
    transfer_days: int  # days from that delivery to a store shelf, as the sizing simulates it
    flags: tuple[str, ...]


@dataclass(frozen=True)
class _PairForecast:
    variation_id: str
    location_id: str
    location_index: int
    terms: Terms
    service: float
    daily_pmfs: tuple[tuple[float, ...], ...]
    expected: float
    history_days: int


# ---------------------------------------------------------------- terms

def vendor_terms(item: Item | None, vendors: Mapping[str, Vendor], *, warehouse_mode: bool,
                 receiving_days: int = DEFAULT_RECEIVING_DAYS,
                 transfer_days: int = DEFAULT_TRANSFER_DAYS) -> Terms:
    """Timing for one item, assuming the order goes out the next day.

    The order goes out tomorrow (day 1), arrives ``lead`` days later, takes
    ``receiving_days`` to put away, and in warehouse mode ``transfer_days``
    more to reach a store shelf. It must cover demand from tomorrow until the
    day before the following order (``order_every_days`` later) reaches the
    shelf: ``horizon = pre_receipt_days + order_every_days``. An item with no
    vendor gets the default terms, so it is still forecast; it is not ordered.
    """
    name = item.vendor if item else ""
    vendor = vendors.get(name) if name else None
    flags = []
    lead = vendor.lead_time_days if vendor else None
    every = vendor.order_every_days if vendor else None
    if name and (vendor is None or lead is None or every is None):
        flags.append("default_terms")
    lead = DEFAULT_LEAD_TIME_DAYS if lead is None else lead
    every = DEFAULT_ORDER_EVERY_DAYS if every is None else every
    pre = 1 + lead + receiving_days + (transfer_days if warehouse_mode else 0)
    horizon = pre + every
    if horizon > MAX_HORIZON_DAYS:
        flags.append("horizon_capped")
        horizon = MAX_HORIZON_DAYS
    if warehouse_mode:
        receipt, transfer = max(pre - transfer_days, 1), transfer_days
    else:
        # The sizing moves stock from the delivery point to a shelf at
        # review time, so a zero-day move can never arrive. A one-day move
        # from a delivery landing the day before the shelf date is the same
        # shelf date.
        receipt, transfer = max(pre - 1, 1), 1
    return Terms(name, vendor, pre, horizon, receipt, transfer, tuple(flags))


# ---------------------------------------------------------------- history

def default_as_of(sales: Sequence[Sale]) -> date:
    if not sales:
        raise ValueError("sales.csv has no rows")
    return max(sale.day for sale in sales)


def history(sales: Iterable[Sale], stock: Mapping[tuple[str, str], float], as_of: date,
            warehouse: str | None = None, items: Mapping[str, Item] | None = None):
    """Daily net units, open days, first sale date, and the pairs to forecast.

    A store's open days are the window dates it sold anything. A pair is
    forecast when the item sold in the window and the store either sold it
    or reports stock for it. Every item in items.csv with a vendor is also
    forecast at every active store: an item that sat out of stock all window
    has no sales, and its forecast then comes from its category and the other
    stores. The warehouse is never forecast.
    """
    start = as_of - timedelta(days=model.HISTORY_DAYS - 1)
    daily: dict[tuple[str, str, date], float] = defaultdict(float)
    open_days: dict[str, set[date]] = defaultdict(set)
    for sale in sales:
        if start <= sale.day <= as_of and sale.location_id != warehouse:
            daily[(sale.variation_id, sale.location_id, sale.day)] += sale.units
            open_days[sale.location_id].add(sale.day)
    first_sale: dict[str, date] = {}
    sold_at: set[tuple[str, str]] = set()
    for (variation, location, day), units in daily.items():
        if units > 0:
            sold_at.add((variation, location))
            if variation not in first_sale or day < first_sale[variation]:
                first_sale[variation] = day
    stocked = {(v, loc) for (v, loc) in stock if v in first_sale and loc in open_days}
    listed = {(v, loc) for v, item in (items or {}).items() if item.vendor for loc in open_days}
    pairs = sorted(sold_at | stocked | listed)
    return daily, open_days, first_sale, pairs


def demand_observations(
    daily: Mapping[tuple[str, str, date], float],
    open_days: Mapping[str, set[date]],
    first_sale: Mapping[str, date],
    pairs: Sequence[tuple[str, str]],
    catalog: Mapping[str, CatalogEntry],
    item_ids: Mapping[str, int],
    location_ids: Mapping[str, int],
    as_of: date,
    stock_history: StockHistory | None = None,
) -> list[model.DemandObservation]:
    """One observation per day the item could have sold at the store.

    With stock history, a day counts when end-of-day stock was at least one
    the day before and that day, the day's sales left at least one on the
    shelf before anything arriving that day (so a sell-out day is not read as
    the day's whole demand). A day with no stock reading on it or the day
    before, or a negative reading, falls back to the open-day rule: the store
    sold something that day, on or after the item's first sale.
    """
    start = as_of - timedelta(days=model.HISTORY_DAYS - 1)
    window = [start + timedelta(days=offset) for offset in range(model.HISTORY_DAYS)]
    observations = []
    for variation, location in pairs:
        entry = catalog.get(variation)
        c2 = (entry.category if entry else "") or model.NO_C2
        c3 = (entry.subcategory if entry else "") or model.NO_C3
        opened = open_days.get(location, set())
        for day in window:
            sold = max(daily.get((variation, location, day), 0.0), 0.0)
            if stock_history is not None:
                before = stock_history.get((variation, location, day - timedelta(days=1)))
                after = stock_history.get((variation, location, day))
                # A negative book is a wrong book, not a stockout: that day falls
                # back to the open-day rule below rather than being dropped.
                if before is not None and after is not None and before >= 0 and after >= 0:
                    # Strict exposure: opening stock alone covered the
                    # day's sales with one to spare, whatever arrived later.
                    if before >= 1 and after >= 1 and before - sold >= 1:
                        observations.append(model.DemandObservation(
                            item_ids[variation], location_ids[location], day, sold, c2, c3))
                    continue
            first = first_sale.get(variation)
            if first is not None and day in opened and day >= first:
                observations.append(model.DemandObservation(
                    item_ids[variation], location_ids[location], day, sold, c2, c3))
    return observations


def decline_signals(observations: Sequence[model.DemandObservation], as_of: date) -> dict[int, tuple[float, str | None]]:
    """The chain-wide decline signal per item (the original planner's ``_case_cost_inputs``).

    A decline is no sale across at least 28 exposed store-days in the last
    28 days, or a last-28 rate per exposed day under half the prior-28 rate,
    both windows carrying at least 28 exposed store-days.
    """
    last_start = as_of - timedelta(days=27)
    prior_start = as_of - timedelta(days=55)
    totals: dict[int, list[float]] = defaultdict(lambda: [0, 0.0, 0, 0.0])
    for row in observations:
        record = totals[row.sellable_item_id]
        if row.inventory_date >= last_start:
            record[0] += 1
            record[1] += max(float(row.demand_units), 0.0)
        elif row.inventory_date >= prior_start:
            record[2] += 1
            record[3] += max(float(row.demand_units), 0.0)
    minimum, ratio = DECLINE_ZERO_SALES_EXPOSED_DAYS, DECLINE_RECENT_TO_PRIOR_RATIO
    signals = {}
    for item, (last_days, last_units, prior_days, prior_units) in totals.items():
        signal, reason = 0.0, None
        if last_days >= minimum and last_units <= 0:
            signal, reason = 1.0, f"no sale across {last_days} exposed store-days in the last 28"
        elif last_days >= minimum and prior_days >= minimum:
            last_rate, prior_rate = last_units / last_days, prior_units / prior_days
            if prior_rate > 0 and last_rate < ratio * prior_rate:
                signal = 1.0
                reason = (f"last-28 rate {last_rate:.2f} a day on {last_days} exposed store-days, "
                          f"under {ratio:.0%} of the prior-28 rate {prior_rate:.2f} on {prior_days}")
        signals[item] = (signal, reason)
    return signals


def forecast_pairs(
    sales: Sequence[Sale],
    stock: Mapping[tuple[str, str], float],
    catalog: Mapping[str, CatalogEntry],
    items: Mapping[str, Item],
    vendors: Mapping[str, Vendor],
    as_of: date,
    *,
    warehouse: str | None = None,
    stock_history: StockHistory | None = None,
    receiving_days: int = DEFAULT_RECEIVING_DAYS,
    transfer_days: int = DEFAULT_TRANSFER_DAYS,
) -> tuple[list[_PairForecast], set[str], dict[str, tuple[float, str | None]]]:
    daily, open_days, first_sale, pairs = history(sales, stock, as_of, warehouse, items)
    item_ids = {v: i for i, v in enumerate(sorted({v for v, _ in pairs}), start=1)}
    location_ids = {loc: i for i, loc in enumerate(sorted(open_days), start=1)}
    observations = demand_observations(daily, open_days, first_sale, pairs, catalog, item_ids,
                                       location_ids, as_of, stock_history)
    contexts = model.build_contexts(
        observations, target_location_ids=sorted(location_ids.values()), origin=as_of)
    history_days: dict[tuple[int, int], int] = defaultdict(int)
    for row in observations:
        history_days[(row.sellable_item_id, row.location_id)] += 1
    by_item_id = decline_signals(observations, as_of)
    declines = {v: by_item_id.get(i, (0.0, None)) for v, i in item_ids.items()}
    results = []
    for variation, location in pairs:
        terms = vendor_terms(items.get(variation), vendors, warehouse_mode=warehouse is not None,
                             receiving_days=receiving_days, transfer_days=transfer_days)
        horizon = terms.horizon_days
        entry = catalog.get(variation)
        forecast = contexts[location_ids[location]].forecast(
            item=item_ids[variation],
            c2=(entry.category if entry else "") or model.NO_C2,
            c3=(entry.subcategory if entry else "") or model.NO_C3,
            future_dates=model.future_dates(as_of, horizon),
            model_name="latest",
        )
        probabilities = forecast.occurrence_probabilities[:horizon]
        # A store whose horizon P80 is zero sells the item too rarely to
        # hold it continuously; it is not protected (service 0).
        pmf = model.compound_pmf(probabilities, forecast.geometric_q)
        service = 0.0 if model.pmf_quantile(pmf, 0.80) == 0 else model.service_percentile_for_horizon(horizon)
        results.append(_PairForecast(
            variation, location, location_ids[location], terms, service,
            tuple(model.compound_pmf((p,), forecast.geometric_q) for p in probabilities),
            sum(forecast.expected_units[:horizon]),
            history_days[(item_ids[variation], location_ids[location])],
        ))
    return results, {variation for variation, _ in pairs}, declines


# ---------------------------------------------------------------- carts

def classify_cart(vendor_name: str, vendor: Vendor | None, lines: Sequence[OrderLine]) -> tuple[str, str, str]:
    """Status, minimum text, gap text. A minimum never changes quantities.

    Same rules as the original planner's ``evaluate_cart_constraints``: dollars need every
    line's cost, cases need every line's case pack, units count units.
    "none" means the vendor has no minimum; blank means none on file.
    """
    unit = vendor.minimum_unit if vendor else ""
    if unit == "none":
        return "ready", "none", ""
    if vendor is None or not unit or vendor.minimum is None:
        return "no_minimum_on_file", "", ""
    if unit == "dollars":
        minimum_cents = to_cents(str(vendor.minimum)) or 0
        shown = f"${dollars(minimum_cents)}"
        if any(line.unit_cost_cents is None for line in lines):
            return "cost_missing", shown, ""
        gap = minimum_cents - sum(line.line_cost_cents or 0 for line in lines)
        return ("ready", shown, "") if gap <= 0 else ("below_minimum", shown, f"${dollars(gap)}")
    if unit == "cases":
        shown = f"{decimal_text(vendor.minimum)} cases"
        if any(line.case_pack is None for line in lines):
            return "case_pack_missing", shown, ""
        achieved = sum(line.order_cases or 0 for line in lines)
    else:  # units
        shown = f"{decimal_text(vendor.minimum)} units"
        achieved = sum(line.order_units for line in lines)
    gap = vendor.minimum - achieved
    return ("ready", shown, "") if gap <= 0 else ("below_minimum", shown, f"{decimal_text(gap)} {unit}")


def build_carts(lines: Sequence[OrderLine], vendors: Mapping[str, Vendor]) -> tuple[Cart, ...]:
    groups: dict[tuple[str, str], list[OrderLine]] = defaultdict(list)
    for line in lines:
        groups[(line.vendor, line.location)].append(line)
    carts = []
    for (vendor_name, location), members in groups.items():
        members.sort(key=lambda line: (line.name.casefold(), line.variation_id))
        status, minimum, gap = classify_cart(vendor_name, vendors.get(vendor_name), members)
        total = sum(line.line_cost_cents or 0 for line in members)
        carts.append(Cart(vendor_name, location, status, total, minimum, gap, tuple(members)))
    carts.sort(key=lambda cart: (cart.vendor.casefold(), cart.location))
    return tuple(carts)


# ---------------------------------------------------------------- sizing

def order_step(item: Item | None) -> tuple[str, int]:
    """The order step: a case pack above one is ordered in cases."""
    pack = item.case_pack if item else None
    return ("cases", pack) if pack and pack > 1 else ("units", 1)


def cost_inputs(item: Item | None, entry: CatalogEntry | None, carrying_rate: float,
                decline: tuple[float, str | None]) -> CaseCostInputs | None:
    cost = item.unit_cost_cents if item else None
    price = entry.price_cents if entry else None
    if cost is None or price is None:
        return None
    return CaseCostInputs(unit_cost_cents=cost, gross_margin_cents=max(price - cost, 0),
                          carrying_rate_annual=carrying_rate, decline_signal=decline[0],
                          decline_reason=decline[1])


def _store_state(pair: _PairForecast, stock: Mapping[tuple[str, str], float]) -> StoreSupplyState:
    on_hand = stock.get((pair.variation_id, pair.location_id))
    return StoreSupplyState(location_id=pair.location_index, service_level=pair.service,
                            on_hand_units=max(on_hand or 0.0, 0.0), fixed_inbound_by_day={},
                            daily_pmfs=pair.daily_pmfs)


def _name(variation: str, item: Item | None, catalog: Mapping[str, CatalogEntry]) -> tuple[str, str]:
    entry = catalog.get(variation)
    name = (item.name if item else "") or (
        " - ".join(part for part in (entry.item_name, entry.variation_name) if part) if entry else "")
    sku = (item.sku if item else "") or (entry.sku if entry else "")
    return sku, name


# ---------------------------------------------------------------- plan

def plan(
    sales: Sequence[Sale],
    stock: Mapping[tuple[str, str], float],
    catalog: Mapping[str, CatalogEntry],
    items: Mapping[str, Item],
    vendors: Mapping[str, Vendor],
    *,
    as_of: date | None = None,
    warehouse: str | None = None,
    stock_history: StockHistory | None = None,
    carrying_rate: float = DEFAULT_CARRYING_RATE,
    receiving_days: int = DEFAULT_RECEIVING_DAYS,
    transfer_days: int = DEFAULT_TRANSFER_DAYS,
) -> Plan:
    """Suggested orders: one per store, or one per item to ``warehouse``.

    Every quantity comes from ``size_supplier_quantity``: the least
    order that covers pooled demand at the service level and keeps every
    protected store covered given that only warehouse stock can move to a
    store, rounded to the order step, then priced case by case.
    """
    as_of = as_of or default_as_of(sales)
    pairs, forecast_items, declines = forecast_pairs(
        sales, stock, catalog, items, vendors, as_of, warehouse=warehouse,
        stock_history=stock_history, receiving_days=receiving_days, transfer_days=transfer_days)

    forecasts = []
    for pair in pairs:
        per_week = pair.expected / pair.terms.horizon_days * 7.0
        on_hand = stock.get((pair.variation_id, pair.location_id))
        cover = max(on_hand or 0.0, 0.0) / per_week if on_hand is not None and per_week > 0 else None
        forecasts.append(ForecastRow(pair.variation_id, pair.location_id, per_week, on_hand,
                                     cover, pair.history_days, pair.service))
    known = set(items) | set(catalog) | {v for v, _ in stock}
    no_history = sorted(known - forecast_items)
    for variation in no_history:
        locations = sorted(loc for v, loc in stock if v == variation and loc != warehouse) or [""]
        for location in locations:
            forecasts.append(ForecastRow(variation, location, None, stock.get((variation, location)), None, 0))

    # Only items with a vendor are ordered. The rest are still forecast above,
    # and listed so the owner can give them a vendor.
    unordered: dict[str, list[_PairForecast]] = defaultdict(list)
    groups: dict[tuple[str, str], list[_PairForecast]] = defaultdict(list)
    for pair in pairs:
        if not pair.terms.vendor_name:
            unordered[pair.variation_id].append(pair)
            continue
        groups[(pair.variation_id, warehouse if warehouse is not None else pair.location_id)].append(pair)

    lines, deferred, not_sized = [], [], []
    for (variation, location), members in sorted(groups.items()):
        item = items.get(variation)
        entry = catalog.get(variation)
        terms = members[0].terms
        quantity_type, step = order_step(item)
        inputs = cost_inputs(item, entry, carrying_rate, declines.get(variation, (0.0, None)))
        if warehouse is not None:
            warehouse_units = max(int(math.floor(stock.get((variation, warehouse), 0.0))), 0)
            locations = {warehouse, *(m.location_id for m in members)}
            counts = [stock[(variation, loc)] for loc in locations if (variation, loc) in stock]
            missing_count = len(counts) != len(locations)
            on_hand = None if missing_count else sum(counts)
            negative = any(units < 0 for units in counts)
        else:
            warehouse_units = 0
            on_hand = stock.get((variation, location))
            missing_count = on_hand is None
            negative = on_hand is not None and on_hand < 0
        try:
            decision = size_supplier_quantity(
                stores=[_store_state(member, stock) for member in members],
                horizon_days=terms.horizon_days,
                transfer_shelf_ready_days=terms.transfer_days,
                warehouse_opening_units=warehouse_units,
                supplier_receipt_day=terms.supplier_receipt_day,
                order_quantity_type=quantity_type,
                order_step_units=step,
                cost_inputs=inputs,
            )
        except (RuntimeError, ValueError) as exc:
            not_sized.append((variation, location, str(exc)))
            continue
        test = decision.cost_test.state if decision.cost_test else ""
        if not decision.rounded_units:
            if test == "case_deferred":
                deferred.append((variation, location))
            continue
        flags = list(terms.flags)
        if missing_count:
            flags.append("no_stock_count")
        if negative:
            flags.append("negative_on_hand")
        if item is None or item.case_pack is None:
            flags.append("case_pack_missing")
        if item is None or item.unit_cost_cents is None:
            flags.append("unit_cost_missing")
        if quantity_type == "cases" and inputs is None:
            flags.append("cost_test_skipped")
        if any(member.service == 0 for member in members):
            flags.append("no_reorder_p80_zero")
        sku, name = _name(variation, item, catalog)
        lines.append(OrderLine(
            vendor=terms.vendor_name, location=location, variation_id=variation, sku=sku, name=name,
            on_hand=on_hand, expected_units=sum(member.expected for member in members),
            target_units=decision.chain_target_units, service_level=decision.chain_service_target,
            horizon_days=terms.horizon_days, order_units=int(decision.rounded_units),
            case_pack=item.case_pack if item else None,
            unit_cost_cents=item.unit_cost_cents if item else None,
            flags=tuple(dict.fromkeys(flags)), exact_units=decision.exact_units, cost_test=test,
        ))
    return Plan(as_of, warehouse, build_carts(lines, vendors), tuple(forecasts), tuple(no_history),
                tuple(deferred), tuple(not_sized), stock_history is not None,
                needs_vendor_list(unordered, sales, catalog, items, as_of, warehouse))


def needs_vendor_list(unordered: Mapping[str, Sequence[_PairForecast]], sales: Sequence[Sale],
                      catalog: Mapping[str, CatalogEntry], items: Mapping[str, Item], as_of: date,
                      warehouse: str | None) -> tuple[NeedsVendor, ...]:
    """One row per item forecast without a vendor, best sellers first."""
    start = as_of - timedelta(days=model.HISTORY_DAYS - 1)
    sold: dict[str, float] = defaultdict(float)
    for sale in sales:
        if sale.variation_id in unordered and start <= sale.day <= as_of and sale.location_id != warehouse:
            sold[sale.variation_id] += sale.units
    rows = []
    for variation, members in unordered.items():
        item = items.get(variation)
        entry = catalog.get(variation)
        sku, name = _name(variation, item, catalog)
        rows.append(NeedsVendor(
            variation_id=variation, sku=sku,
            gtin=(item.gtin if item else "") or (entry.gtin if entry else ""), name=name, reason="vendor_blank" if item else "not_in_items_csv", units_sold=sold[variation],
            expected_per_week=sum(member.expected / member.terms.horizon_days * 7.0 for member in members),
        ))
    rows.sort(key=lambda row: (-row.units_sold, row.name.casefold(), row.variation_id))
    return tuple(rows)
