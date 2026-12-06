from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from square_reorder import demand_forecast as model
from square_reorder import planner
from square_reorder.data import CatalogEntry, Item, Sale, Vendor

AS_OF = date(2026, 11, 8)


def daily(variation, location, units_by_age, as_of=AS_OF):
    return [Sale(as_of - timedelta(days=age), location, variation, units)
            for age, units in units_by_age.items()]


def one_a_day(variation="V1", location="L1", days=168):
    return daily(variation, location, {age: 1.0 for age in range(days)})


def hurdle_pmf(p, q, days, max_units=60):
    """Sum of `days` independent hurdle-geometric days, built by brute force."""
    one = [1.0 - p] + [p * q * (1.0 - q) ** (k - 1) for k in range(1, max_units)]
    total = [1.0]
    for _ in range(days):
        nxt = [0.0] * min(len(total) + len(one) - 1, max_units)
        for i, a in enumerate(total):
            for j, b in enumerate(one):
                if i + j < max_units:
                    nxt[i + j] += a * b
        total = nxt
    return total


def quantile(pmf, level):
    running = 0.0
    for units, mass in enumerate(pmf):
        running += mass
        if running + 1e-15 >= level:
            return units
    raise AssertionError


def lines_of(result):
    return [line for cart in result.carts for line in cart.lines]


# ---------------------------------------------------------------- horizon


def test_horizon_formula_assumes_the_order_goes_out_tomorrow():
    vendors = {"Acme": Vendor("Acme", lead_time_days=7, order_every_days=7)}
    item = Item("V1", vendor="Acme")
    # Warehouse: out tomorrow (1) + lead 7 + receiving 1 + transfer 3 = on the shelf day 12;
    # cover until the day before the next order's shelf day: 12 + 7 = 19 (the original
    # planner's _protection_days_after_shelf gives 19 for the same inputs).
    warehouse = planner.vendor_terms(item, vendors, warehouse_mode=True)
    assert (warehouse.pre_receipt_days, warehouse.horizon_days) == (12, 19)
    assert (warehouse.supplier_receipt_day, warehouse.transfer_days) == (9, 3)
    store = planner.vendor_terms(item, vendors, warehouse_mode=False)
    assert (store.pre_receipt_days, store.horizon_days) == (9, 16)
    assert (store.supplier_receipt_day, store.transfer_days) == (8, 1)
    custom = planner.vendor_terms(item, vendors, warehouse_mode=True, receiving_days=2, transfer_days=1)
    assert (custom.pre_receipt_days, custom.horizon_days, custom.supplier_receipt_day) == (11, 18, 10)
    slow = planner.vendor_terms(Item("V1", vendor="Slow"),
                                {"Slow": Vendor("Slow", lead_time_days=50, order_every_days=14)},
                                warehouse_mode=False)
    assert slow.horizon_days == 60 and "horizon_capped" in slow.flags


def test_horizon_and_service_follow_vendor_terms():
    items = {"V1": Item("V1", vendor="Quick"), "V2": Item("V2", vendor="Unknown")}
    vendors = {"Quick": Vendor("Quick", lead_time_days=3, order_every_days=7)}
    sales = one_a_day("V1") + one_a_day("V2")
    lines = {l.variation_id: l for l in lines_of(planner.plan(sales, {}, {}, items, vendors))}
    assert (lines["V1"].horizon_days, lines["V1"].service_level) == (12, 0.90)  # 1+3+1+7
    assert (lines["V2"].horizon_days, lines["V2"].service_level) == (16, 0.95)  # 1+7+1+7, P95 past 14
    assert "default_terms" in lines["V2"].flags and "default_terms" not in lines["V1"].flags
    assert "no_stock_count" in lines["V1"].flags


# ---------------------------------------------------------------- per-store sizing


def test_single_item_hand_computed():
    # One item, one store, exactly one unit every day for 168 days. Leave-one-out
    # store totals are empty, so every prior is the 0.5/0.5 root and only the
    # item's own decayed counts move it: p = q = (0.5*14 + W) / (14 + W).
    weight = sum(0.5 ** (age / model.HALF_LIFE_DAYS) for age in range(168))
    p = (0.5 * model.LOCAL_ITEM_PRIOR_DAYS + weight) / (model.LOCAL_ITEM_PRIOR_DAYS + weight)
    vendors = {"Acme": Vendor("Acme", lead_time_days=1, order_every_days=1)}
    horizon = 1 + 1 + 1 + 1  # tomorrow, lead, receiving, then one day to the next order
    expected_target = quantile(hurdle_pmf(p, p, horizon), 0.90)
    assert expected_target == 5

    units = planner.plan(one_a_day(), {("V1", "L1"): 1.0}, {},
                         {"V1": Item("V1", vendor="Acme", unit_cost_cents=250)}, vendors)
    (line,) = lines_of(units)
    assert line.horizon_days == horizon and line.service_level == 0.90
    assert abs(line.expected_units - horizon) < 1e-9  # p / q per day = 1 unit
    assert line.target_units == expected_target
    assert line.exact_units == line.order_units == 4  # 5 - 1 on hand, in single units
    assert line.cost_test == "" and "case_pack_missing" in line.flags

    cases = planner.plan(one_a_day(), {("V1", "L1"): 1.0}, {},
                         {"V1": Item("V1", vendor="Acme", unit_cost_cents=250, case_pack=6)}, vendors)
    (line,) = lines_of(cases)
    assert (line.exact_units, line.order_units, line.order_cases, line.line_cost_cents) == (4, 6, 1, 1500)
    assert "cost_test_skipped" in line.flags  # no catalog price, so no margin
    assert cases.carts[0].status == "no_minimum_on_file"


def test_case_pack_of_one_orders_single_units():
    vendors = {"Acme": Vendor("Acme", lead_time_days=1, order_every_days=1)}
    items = {"V1": Item("V1", vendor="Acme", case_pack=1)}
    (line,) = lines_of(planner.plan(one_a_day(), {("V1", "L1"): 1.0}, {}, items, vendors))
    assert line.order_units == 4 and "case_pack_missing" not in line.flags


def test_per_store_orders_each_store_separately():
    sales = one_a_day("V1", "L1") + one_a_day("V1", "L2")
    stock = {("V1", "L1"): 2.0, ("V1", "L2"): 1.0, ("V1", "WAREHOUSE"): 4.0}
    items = {"V1": Item("V1", vendor="Acme")}
    vendors = {"Acme": Vendor("Acme", lead_time_days=3, order_every_days=4)}
    result = planner.plan(sales, stock, {}, items, vendors)
    by_store = {line.location: line for line in lines_of(result)}
    assert sorted(by_store) == ["L1", "L2"]  # no forecast at a location that sells nothing
    for location, on_hand in (("L1", 2), ("L2", 1)):
        assert by_store[location].order_units == by_store[location].target_units - on_hand


# ---------------------------------------------------------------- warehouse mode


def test_warehouse_orders_when_chain_stock_sits_at_the_wrong_store():
    # Chain stock (100 units, all at L1) is far above the chain target, so a
    # pooled "target minus all stock" order is zero. But only warehouse stock
    # can reach L2, and the warehouse is empty: L2 still needs an order.
    sales = one_a_day("V1", "L1") + one_a_day("V1", "L2")
    vendors = {"Acme": Vendor("Acme", lead_time_days=7, order_every_days=7)}
    items = {"V1": Item("V1", vendor="Acme", unit_cost_cents=250, case_pack=24)}
    stuck = {("V1", "L1"): 100.0, ("V1", "L2"): 0.0, ("V1", "WH"): 0.0}
    (line,) = lines_of(planner.plan(sales, stuck, {}, items, vendors, warehouse="WH"))
    assert line.location == "WH" and line.horizon_days == 19
    assert line.target_units < 100 == line.on_hand  # the chain test alone passes at zero
    assert line.exact_units > 0 and line.order_units == 24

    # The same 100 units at the warehouse can reach either store: nothing to order.
    reachable = {("V1", "L1"): 0.0, ("V1", "L2"): 0.0, ("V1", "WH"): 100.0}
    assert lines_of(planner.plan(sales, reachable, {}, items, vendors, warehouse="WH")) == []
    # The warehouse is never forecast and never gets its own store order.
    result = planner.plan(sales, stuck, {}, items, vendors, warehouse="WH")
    assert {row.location_id for row in result.forecasts} == {"L1", "L2"}


def test_warehouse_stock_is_floored_and_negative_flagged():
    sales = one_a_day("V1", "L1")
    vendors = {"Acme": Vendor("Acme", lead_time_days=1, order_every_days=1)}
    items = {"V1": Item("V1", vendor="Acme")}
    base = lines_of(planner.plan(sales, {("V1", "L1"): 0.0, ("V1", "WH"): 2.0}, {}, items, vendors,
                                 warehouse="WH"))[0]
    fractional = lines_of(planner.plan(sales, {("V1", "L1"): 0.0, ("V1", "WH"): 2.9}, {}, items, vendors,
                                       warehouse="WH"))[0]
    negative = lines_of(planner.plan(sales, {("V1", "L1"): -3.0, ("V1", "WH"): 2.0}, {}, items, vendors,
                                     warehouse="WH"))[0]
    assert fractional.order_units == base.order_units == negative.order_units
    assert "negative_on_hand" in negative.flags


# ---------------------------------------------------------------- service level


def test_store_whose_horizon_p80_is_zero_is_not_protected():
    # The store sells forty other items about every tenth day each; this item
    # sold once, 150 days ago, and its horizon is three days. P80 of its
    # horizon demand is zero, so it gets service 0: no order.
    other = [sale for k in range(40)
             for sale in daily(f"X{k}", "L2", {age: 1.0 for age in range(k % 10, 168, 10)})]
    sales = other + daily("R", "L2", {150: 1.0})
    items = {"R": Item("R", vendor="Acme")}
    vendors = {"Acme": Vendor("Acme", lead_time_days=0, order_every_days=1)}
    result = planner.plan(sales, {("R", "L2"): 0.0}, {}, items, vendors)
    (row,) = [row for row in result.forecasts if row.variation_id == "R"]
    assert row.service_level == 0.0 and row.expected_per_week > 0
    assert "R" not in {line.variation_id for line in lines_of(result)}
    # A store that sells it daily is protected at the horizon's level.
    busy = planner.plan(sales + one_a_day("R", "L1"), {}, {}, items, vendors)
    assert {r.location_id: r.service_level for r in busy.forecasts if r.variation_id == "R"}["L1"] == 0.90


# ---------------------------------------------------------------- cost test


def test_cost_test_outcomes_are_reported_per_line():
    vendors = {"Acme": Vendor("Acme", lead_time_days=7, order_every_days=7)}
    items = {"V1": Item("V1", vendor="Acme", unit_cost_cents=250, case_pack=6)}

    def single(price):
        return lines_of(planner.plan(one_a_day(), {}, {"V1": CatalogEntry("V1", price_cents=price)},
                                     items, vendors))[0]

    kept, dropped = single(2500), single(250)
    assert kept.cost_test == "case_kept" and kept.order_units == 24 and kept.exact_units == 19
    # No margin: the fourth case avoids lost sales worth nothing, so it is dropped.
    assert dropped.cost_test == "marginal_case_dropped" and dropped.order_units == 18
    assert "cost_test_skipped" not in kept.flags

    # Deferral: stock sits at the wrong store, the chain test passes at zero,
    # and with no margin a case is not worth carrying to save L2's lost sales.
    sales = one_a_day("V1", "L1") + one_a_day("V1", "L2")
    stuck = {("V1", "L1"): 100.0, ("V1", "L2"): 0.0, ("V1", "WH"): 0.0}
    big = {"V1": Item("V1", vendor="Acme", unit_cost_cents=250, case_pack=24)}
    deferred = planner.plan(sales, stuck, {"V1": CatalogEntry("V1", price_cents=250)}, big, vendors,
                            warehouse="WH")
    assert lines_of(deferred) == [] and deferred.deferred == (("V1", "WH"),)
    kept = planner.plan(sales, stuck, {"V1": CatalogEntry("V1", price_cents=2500)}, big, vendors,
                        warehouse="WH")
    assert [line.cost_test for line in lines_of(kept)] == ["case_kept"]


def test_cost_test_carrying_rate_changes_the_outcome():
    vendors = {"Acme": Vendor("Acme", lead_time_days=7, order_every_days=7)}
    items = {"V1": Item("V1", vendor="Acme", unit_cost_cents=250, case_pack=6)}
    catalog = {"V1": CatalogEntry("V1", price_cents=300)}
    cheap = lines_of(planner.plan(one_a_day(), {}, catalog, items, vendors, carrying_rate=0.0))[0]
    assert cheap.cost_test == "case_kept"  # holding stock costs nothing: keep every case


def test_decline_signal_needs_a_silent_or_halved_last_28_days():
    def obs(age, units, location=1):
        return model.DemandObservation(1, location, AS_OF - timedelta(days=age), units, "c", "d")
    flat = [obs(age, 1.0) for age in range(56)]
    assert planner.decline_signals(flat, AS_OF)[1] == (0.0, None)
    silent = [obs(age, 0.0 if age < 28 else 1.0) for age in range(56)]
    assert planner.decline_signals(silent, AS_OF)[1][0] == 1.0
    slowing = [obs(age, 1.0 if age < 28 and age % 3 == 0 else (0.0 if age < 28 else 1.0)) for age in range(56)]
    signal, reason = planner.decline_signals(slowing, AS_OF)[1]
    assert signal == 1.0 and "prior-28" in reason
    # Store-days add up across stores; too few exposed days is no signal.
    thin = [obs(age, 0.0, location) for age in range(10) for location in (1, 2)]
    assert planner.decline_signals(thin, AS_OF)[1] == (0.0, None)


# ---------------------------------------------------------------- exposure


def exposure(stock_history, sales):
    daily_units, open_days, first_sale, pairs = planner.history(sales, {}, AS_OF)
    item_ids = {v: i for i, v in enumerate(sorted({v for v, _ in pairs}), start=1)}
    location_ids = {loc: i for i, loc in enumerate(sorted(open_days), start=1)}
    observations = planner.demand_observations(daily_units, open_days, first_sale, pairs, {},
                                               item_ids, location_ids, AS_OF, stock_history)
    return {(row.inventory_date, row.demand_units) for row in observations
            if row.sellable_item_id == item_ids["V1"]}


def test_exposure_counts_in_stock_days_only():
    def day(age):
        return AS_OF - timedelta(days=age)
    # The store is open only on even ages (another item sells then); V1 first sold at age 10.
    sales = daily("OTHER", "L1", {age: 1.0 for age in range(0, 168, 2)})
    sales += daily("V1", "L1", {10: 1.0, 6: 2.0, 4: 3.0, 2: 2.0})
    history = {("V1", "L1", day(age)): units for age, units in {
        13: 5, 12: 5,   # age 12: in stock, before the item's first sale: a zero-demand day
        11: 4,          # age 11: in stock, store sold nothing at all: a zero-demand day
        7: 4, 6: 2,     # age 6: sold 2 of 4, two left: counts as 2
        5: 3, 4: 0,     # age 4: sold the last 3: a stockout day, excluded
        3: 0,           # age 3: out of stock all day, excluded
        1: 5, 0: 5,     # age 2 has no reading: open-day fallback; age 0: in stock, zero
    }.items()}
    counted = exposure(history, sales)
    assert (day(11), 0.0) in counted   # in stock, store had no sale at all that day
    assert (day(12), 0.0) in counted   # in stock before the item's first sale
    assert (day(6), 2.0) in counted
    assert all(d != day(4) and d != day(3) for d, _ in counted)
    assert (day(2), 2.0) in counted    # unknown stock: open-day fallback
    assert all(d != day(1) for d, _ in counted)  # d-1 (age 2) unknown and age 1 not an open day
    assert (day(0), 0.0) in counted
    # Without stock history the old rule: open days on or after the first sale.
    assert exposure(None, sales) == {(day(age), {6: 2.0, 4: 3.0, 2: 2.0, 10: 1.0}.get(age, 0.0))
                                     for age in range(0, 11, 2)}


def test_stock_history_raises_the_forecast_of_an_item_that_runs_out():
    # Sells 2 a day when stocked, but is out of stock every other week.
    sales = one_a_day("OTHER")
    stocked_ages = [age for age in range(170) if (age // 7) % 2 == 0]
    sales += daily("V1", "L1", {age: 2.0 for age in stocked_ages if age < 168})
    history = {("V1", "L1", AS_OF - timedelta(days=age)): (10.0 if age in stocked_ages else 0.0)
               for age in range(170)}
    items = {"V1": Item("V1", vendor="Acme")}
    without = planner.plan(sales, {}, {}, items, {})
    with_history = planner.plan(sales, {}, {}, items, {}, stock_history=history)

    def weekly(result):
        return next(r.expected_per_week for r in result.forecasts if r.variation_id == "V1")
    assert weekly(with_history) > 1.5 * weekly(without)
    assert with_history.stock_history_used and not without.stock_history_used


def test_a_negative_stock_book_falls_back_to_open_days_instead_of_dropping_sales():
    # Square shows -20 all window while the item sells 3 a day: the book is
    # wrong, not empty. Those days must still count.
    sales = daily("V1", "L1", {age: 3.0 for age in range(168)})
    history = {("V1", "L1", AS_OF - timedelta(days=age)): -20.0 for age in range(170)}
    items = {"V1": Item("V1", vendor="Acme")}
    result = planner.plan(sales, {}, {}, items, {}, stock_history=history)
    row = next(r for r in result.forecasts if r.variation_id == "V1")
    assert row.history_days == 168 and row.expected_per_week > 15


# ---------------------------------------------------------------- unchanged behavior


def test_negative_on_hand_counts_as_zero_and_is_flagged():
    items = {"V1": Item("V1", vendor="Acme")}
    base = lines_of(planner.plan(one_a_day(), {("V1", "L1"): 0.0}, {}, items, {}))[0]
    negative = lines_of(planner.plan(one_a_day(), {("V1", "L1"): -3.0}, {}, items, {}))[0]
    assert negative.order_units == base.order_units == base.target_units
    assert "negative_on_hand" in negative.flags and negative.on_hand == -3.0


def test_listed_item_with_no_sales_is_still_planned_from_its_category():
    # Every listed item is planned at every store. An item out of stock all
    # window has no sales; it borrows its category's rate rather than being dropped.
    catalog = {v: CatalogEntry(v, category="Tins") for v in ("V1", "OUT")}
    items = {"V1": Item("V1", vendor="Acme"), "OUT": Item("OUT", vendor="Acme")}
    result = planner.plan(one_a_day(), {("OUT", "L1"): 0.0}, catalog, items, {})
    assert {l.variation_id for l in lines_of(result)} == {"V1", "OUT"}
    assert result.no_history == ()
    out = [row for row in result.forecasts if row.variation_id == "OUT"]
    assert [(r.location_id, r.history_days) for r in out] == [("L1", 0)]
    assert out[0].expected_per_week > 0


def test_unlisted_item_with_no_history_is_skipped_but_listed():
    items = {"V1": Item("V1", vendor="Acme")}
    old_sale = Sale(AS_OF - timedelta(days=200), "L1", "OLD", 4.0)
    result = planner.plan(one_a_day() + [old_sale], {("OLD", "L1"): 2.0}, {}, items, {})
    assert {l.variation_id for l in lines_of(result)} == {"V1"}
    assert result.no_history == ("OLD",)
    old = [row for row in result.forecasts if row.variation_id == "OLD"]
    assert [(r.location_id, r.history_days, r.expected_per_week) for r in old] == [("L1", 0, None)]


def test_history_starts_at_first_sale_and_uses_open_days_only():
    # L1 open every day; the new item first sold 10 days ago, so it gets 10 days
    # of observations (ages 0..9), zeros included.
    sales = one_a_day("V1") + daily("NEW", "L1", {9: 2.0, 3: 1.0})
    result = planner.plan(sales, {}, {}, {}, {})
    assert {r.variation_id: r.history_days for r in result.forecasts} == {"V1": 168, "NEW": 10}


def test_store_that_never_carried_the_item_gets_no_forecast():
    sales = one_a_day("V1", "L1") + one_a_day("V2", "L2")
    stock = {("V2", "L1"): 0.0}  # L1 stocks V2 but has not sold it yet
    result = planner.plan(sales, stock, {}, {}, {})
    pairs = {(row.variation_id, row.location_id) for row in result.forecasts}
    assert pairs == {("V1", "L1"), ("V2", "L2"), ("V2", "L1")}


def test_item_without_a_vendor_is_forecast_but_not_ordered():
    sales = one_a_day("V1") + one_a_day("V2") + daily("V3", "L1", {age: 2.0 for age in range(0, 168, 7)})
    catalog = {"V2": CatalogEntry("V2", sku="NEW-2", item_name="Fig Jam", gtin="0123")}
    blank = {"V1": Item("V1", sku="MUG-1", name="Mug", unit_cost_cents=100)}
    result = planner.plan(sales, {}, catalog, blank, {})
    assert result.carts == ()
    # The same item with a vendor (default terms) forecasts the same, and is ordered.
    named = {"V1": Item("V1", sku="MUG-1", name="Mug", vendor="Acme", unit_cost_cents=100),
             "V2": Item("V2", vendor="Acme"), "V3": Item("V3", vendor="Acme")}
    ordered = planner.plan(sales, {}, catalog, named, {})
    assert result.forecasts == ordered.forecasts
    assert {line.variation_id for line in lines_of(ordered)} == {"V1", "V2", "V3"}
    assert [(row.variation_id, row.sku, row.gtin, row.name, row.reason, row.units_sold)
            for row in result.needs_vendor] == [
        ("V2", "NEW-2", "0123", "Fig Jam", "not_in_items_csv", 168.0),  # best sellers first, then by name
        ("V1", "MUG-1", "", "Mug", "vendor_blank", 168.0),
        ("V3", "", "", "", "not_in_items_csv", 48.0),
    ]
    per_week = {row.variation_id: row.expected_per_week for row in result.forecasts}
    assert [row.expected_per_week for row in result.needs_vendor] == [per_week["V2"], per_week["V1"],
                                                                      per_week["V3"]]
    assert ordered.needs_vendor == ()


def test_needs_vendor_sums_the_stores_and_skips_the_warehouse():
    sales = one_a_day("V1", "L1") + one_a_day("V1", "L2") + one_a_day("V1", "WH")
    result = planner.plan(sales, {}, {}, {}, {}, warehouse="WH")
    assert result.carts == ()
    (row,) = result.needs_vendor
    assert row.units_sold == 336.0
    assert row.expected_per_week == sum(f.expected_per_week for f in result.forecasts)


def line(units, cost=100, case_pack=None):
    return planner.OrderLine("Acme", "L1", "V", "", "", 0.0, 1.0, units, 0.9, 14, units,
                             case_pack, cost)


def classify(lines, minimum=None, unit=""):
    vendor = Vendor("Acme", Decimal(minimum) if minimum is not None else None, unit)
    return planner.classify_cart("Acme", vendor, lines)


def test_cart_minimum_states():
    assert classify([line(10, 500)], "50", "dollars") == ("ready", "$50.00", "")
    assert classify([line(4, 500)], "50", "dollars") == ("below_minimum", "$50.00", "$30.00")
    assert classify([line(4, 500), line(1, None)], "50", "dollars")[0] == "cost_missing"
    assert classify([line(12, case_pack=6), line(6, case_pack=6)], "3", "cases") == ("ready", "3 cases", "")
    assert classify([line(6, case_pack=6)], "3", "cases") == ("below_minimum", "3 cases", "2 cases")
    assert classify([line(6, case_pack=6), line(2)], "3", "cases")[0] == "case_pack_missing"
    assert classify([line(5), line(4)], "12", "units") == ("below_minimum", "12 units", "3 units")
    assert classify([line(5)], "5", "units")[0] == "ready"
    assert classify([line(1, None)], None, "none") == ("ready", "none", "")
    assert classify([line(1)], None, "") == ("no_minimum_on_file", "", "")
    assert classify([line(1)], None, "dollars") == ("no_minimum_on_file", "", "")
    assert planner.classify_cart("Acme", None, [line(1)])[0] == "no_minimum_on_file"


def test_minimum_never_raises_quantities():
    items = {"V1": Item("V1", vendor="Big", unit_cost_cents=100)}
    vendors = {"Big": Vendor("Big", Decimal("10000"), "dollars", 1, 1)}
    with_min = planner.plan(one_a_day(), {}, {}, items, vendors).carts[0]
    without = planner.plan(one_a_day(), {}, {}, items, {"Big": Vendor("Big", None, "", 1, 1)}).carts[0]
    assert with_min.status == "below_minimum"
    assert with_min.lines[0].order_units == without.lines[0].order_units
    assert without.status == "no_minimum_on_file"
