# How the quantities are computed

square-reorder answers one question per item: how much should I buy now so I
don't run out before the next order arrives, without tying up cash in stock
that sits? The math was copied from the original planner, the hosted buying
planner described in the [README](../README.md#where-the-math-comes-from).
Three modules are kept byte for byte identical to it (`demand_forecast.py`,
`supplier_order_policy.py`, `warehouse_supply.py`).

## Forecast

For each item at each store the forecast learns from the last 168 days, with
recent days weighted more (a 42-day half-life). It models each day as two
questions: does the item sell at all, and if so how many. Items with little
history borrow strength from the store overall, the item's category and
subcategory, the same item at your other stores, and the day of the week. The
result is a full probability distribution of demand, not just an average, so
it can say how much stock covers 95% of likely outcomes.

## Which days count

A day only says something about demand if the item was on the shelf. With
`stock_history.csv`, a day counts for an item at a store when:

- it ended the day before with at least one in stock,
- it ended that day with at least one in stock, and
- the opening stock alone covered the day's sales with one to spare.

Its demand is that day's net units sold. In-stock days with no sale count as
zero. Days it ran out, or was out, are left out, because a sold-out shelf hides
how many people wanted it.

A day with no stock reading on it or the day before, or with a negative
reading (Square's books go below zero when sales outrun recorded receipts),
falls back to the open-day rule: it counts if the store sold anything that day,
on or after the item's first sale.

**Why stock history matters.** Without it, every open day counts, so a day an
item was out of stock reads as a day nobody wanted it. Items that often run out
are then under-forecast and under-ordered, which keeps them running out.

## Horizon

Each order covers demand from tomorrow until the day before the following
order reaches the shelf. The order is assumed to go out tomorrow, so it reaches
the shelf after 1 day + the vendor's lead time + receiving days (+ transfer
days in warehouse mode). The horizon adds the vendor's ordering interval. For a
7-day lead time, ordered weekly, through a warehouse:
1 + 7 + 1 + 3 + 7 = 19 days. Horizons are capped at 60 days.

## Service level

Each store is covered on 90% of likely outcomes for horizons of 14 days or
less, and 95% beyond. A store where the item sells so rarely that even the
80th-percentile demand over the horizon is zero is not kept in stock for that
item.

## Per store or through a warehouse

- **Per store** (the default): each store gets its own order from each vendor,
  sized for that store alone, as if the vendor delivers there.
- **Warehouse mode**: mark one location `warehouse` in `locations.csv` (or
  pass `--warehouse LOCATION_ID`). Each item gets one order, delivered to the
  warehouse and sized for all stores together. It covers the chain's total
  demand and also makes sure every store can be kept stocked day by day,
  knowing that only warehouse stock can be sent to a store. So 40 spare units
  sitting at one store do not cancel an order another store needs.

## Sizing

The sizing finds the smallest order, in whole cases, that passes both tests:
the chain's pooled demand at the service level, and every protected store
covered day by day through the warehouse. Per store, it is the same test for
one store and its own delivery.

## Cost test

For items ordered in cases with a known unit cost and catalog price, each case
is priced before it is committed:

- The last case is dropped when the margin on the sales it saves is less than
  the cost of holding it until it sells: `--carrying-rate` (default 20% of its
  cost per year), plus the whole case's cost if sales dropped sharply in the
  last 28 days.
- An order needed only because stock sits at the wrong store is held back when
  waiting is cheaper. Held-back orders are counted in the summary, not listed.

## Minimums

A vendor minimum never raises a quantity. A cart below its minimum is your
call: wait, add items, or place it anyway.

## Items without a vendor

Every item that sells is forecast, but only items with a vendor in `items.csv`
are ordered. An item with no vendor gets the default terms (7-day lead time,
ordered weekly) for its forecast, appears in `forecast.csv`, and is listed in
`needs_vendor.csv` instead of `suggested_orders.csv`.

## How closely it matches the original planner

On one four-store specialty food retailer with a central warehouse, given the
same sales, stock, terms and planning windows, square-reorder suggested $54,300 of
orders against the original planner's $53,739. 732 of the original planner's
752 order lines appeared in both, and 86% of those had the same quantity. The
original planner also uses inputs this tool does not have (stock already on
order, per-vendor order cutoffs, a guard against phantom stock). That is where
the two can differ.

## Known limits

- **Stock already on order is unknown** and treated as zero, so an order placed
  but not yet received will be suggested again until it arrives.
- **No vendor delivery calendar.** Every order is assumed to go out tomorrow.
- **Square physical counts on their own cut off older stock history.** A count
  says what the stock became, not what it was, so `stock_history.csv` starts at
  the latest such count for that item and store and earlier days fall back to
  open days. A count that comes with a linked difference adjustment (how Thrive
  and some other inventory systems write corrections into Square) does not cut
  anything off. `pull` prints how many item-store pairs were cut off.
- **Weighed items** forecast in their sold unit (pounds, say) while case packs
  are whole units; check those lines by hand.
- **Square only, for `pull`.** Other systems work through your own CSVs
  ([data files](data-files.md#using-your-own-csvs-instead-of-square)).
