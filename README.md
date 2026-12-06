# square-reorder

**Suggested purchase orders for independent retailers that sell on Square.**

square-reorder reads your daily sales and stock from Square, adds the vendor terms
you know (who you buy from, cost, case size, order minimum, lead time), and
writes a spreadsheet of what to order from each vendor this week: rounded to
whole cases, checked against each vendor's minimum, and sized so you don't run
out before the next delivery without tying up cash in stock that sits.

- **Read-only.** It never places an order or changes anything in Square.
- **Runs on your computer.** Your sales data and Square token never leave it;
  the only network calls go to Square.
- **No dependencies.** Python 3.11+ and nothing else (on Windows, pip also
  adds Python's time zone data).
- **The same math as a production planner.** The forecast and order sizing
  were copied byte for byte from an existing hosted buying planner
  ([where the math comes from](#where-the-math-comes-from)). On one retailer,
  given the same inputs, the two suggested orders about 1% apart in dollars
  ([details](docs/how-it-works.md#how-closely-it-matches-the-original-planner)).

It suits shops with one to a few dozen locations, with or without a central
warehouse. Other point-of-sale systems work too, through your own CSV exports.

> **Using a coding agent?** Point Claude Code, Codex, Cursor or similar at this
> repo and ask it to "set up square-reorder for my store". [AGENTS.md](AGENTS.md)
> walks it through every step, including the ones only you should do.

## Try it in one minute (no Square account needed)

```sh
git clone https://github.com/colewallace1/square-reorder.git && cd square-reorder
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e .
square-reorder plan --data examples/
```

That plans a small made-up coffee shop with two stores and a warehouse, and
writes `suggested_orders.csv` and `forecast.csv`:

```
Suggested orders as of 2026-11-08 (one order per vendor to the warehouse, Warehouse)

  Ridgeline Roasters       Warehouse            3 items  $    113.40  cost_missing
  Valley Dairy             Warehouse            2 items  $     76.80  below_minimum (short 1 cases of 4 cases)
  ...
```

## Use it with your Square account

1. **Get a token** from the Square Developer Console and put it in your
   terminal's environment: `export SQUARE_ACCESS_TOKEN='...'`. It needs to
   read five things: locations, items, inventory, orders and vendors.
   [Step by step, and the exact permissions](docs/square-setup.md).
2. **Pull** your data: `square-reorder pull --out data/`. Run it while the stores
   are closed.
3. **Set location roles** in `data/locations.csv`: `store`, `warehouse` (the one
   location vendors deliver to, if you have one), or `ignore`.
4. **Fill in your vendor terms** in `data/items.csv` (one row per item you
   carry: vendor, unit cost, case pack; you can match by SKU or barcode and
   paste from a vendor price list) and `data/vendors.csv` (minimum, lead time,
   how often you order). [Column reference](docs/data-files.md#files-you-fill-in).
5. **Plan**: `square-reorder plan --data data/`, then open
   `data/suggested_orders.csv`.

Each week after that, it's just steps 2 and 5. `pull` never overwrites your
`items.csv` or `vendors.csv`.

## Reading the output

`suggested_orders.csv` has one row per item to order, grouped into one cart per
vendor (per store, or at the warehouse). Each cart says whether it meets the
vendor's minimum; a minimum never raises a quantity, so a cart below it is your
call. Each line has the units and cases to order, the cost, the expected demand
it covers, and flags for anything missing (no unit cost, no case size, negative
stock in Square). Only items with a vendor in `items.csv` are ordered; items
that sell without one are listed in `needs_vendor.csv`, so you can add them.
`forecast.csv` shows every item's expected sales per week and weeks of cover at
each store. [All columns](docs/data-files.md#files-plan-writes).

## How it decides

```mermaid
flowchart TB
    square[("Square")] -- "pull (read-only)" --> data["Sales, stock,<br/>stock history, catalog"]
    terms["Your vendor terms<br/>items.csv, vendors.csv"] --> plan
    data --> plan
    subgraph plan ["square-reorder plan"]
        direction LR
        forecast["Forecast demand<br/>per item and store"] --> size["Size to<br/>whole cases"] --> cost["Price the<br/>last case"] --> minimum["Check vendor<br/>minimums"]
    end
    plan --> orders["suggested_orders.csv<br/>one cart per vendor"]
```

The question for every item is the same: **how much do I buy now so I don't
run out before the next delivery, without tying up cash in stock that sits?**
It answers in four steps.

### 1. Learn only from days the item was on the shelf

A sold-out shelf hides how many people wanted the item, so those days are left
out instead of being read as "nobody wanted it". With the stock history that
`pull` rebuilds from Square, a day counts when the item started and ended it in
stock:

| Day | Started with | Sold | Ended with | Counts? |
| --- | ---: | ---: | ---: | --- |
| Mon | 6 | 2 | 4 | Yes, demand was 2 |
| Tue | 4 | 0 | 4 | Yes, demand was 0 |
| Wed | 4 | 4 | 0 | No: it sold out, so real demand could have been higher |
| Thu | 0 | 0 | 0 | No: there was nothing to sell |

Skipping those days matters most for the items that run out often. Counted as
zero-sale days, they would make the item look slower than it is, so it would be
under-ordered and keep running out.

### 2. Forecast a range, not an average

Each day is two questions: does the item sell at all, and if it does, how many?
Adding those days up to the next delivery gives the full spread of what could
sell, and the order covers 90% of it (95% when the next delivery is more than
two weeks out). Stocking to the average (8 units in this example) would run
out more than a third of the time.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/demand-dark.svg">
  <img alt="Left: on one day the item sells nothing 60% of the time and one or more units otherwise. Right: added up over 12 days, sales average 7.7 units but range from 0 to over 20; stocking 12 units covers 90% of outcomes." src="docs/images/demand-light.svg" width="760">
</picture>

Recent weeks count more than older ones (each day counts half as much as one 6
weeks newer), and busy and quiet days of the week are adjusted for.

### 3. Borrow from similar items when history is thin

A new item, or one that's rarely in stock, doesn't have enough history of its
own. It starts from how similar items sell (its category and subcategory, and
the same item at your other stores) and leans on its own sales as they build
up.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/borrowing-dark.svg">
  <img alt="The share of the forecast that comes from the item's own sales rises from 0% with no history to 50% after 2 weeks in stock, 80% after 8 weeks and 90% after 18 weeks; the rest is borrowed from similar items." src="docs/images/borrowing-light.svg" width="760">
</picture>

An item so slow at a store that it most likely sells none before the next
delivery (4 times out of 5) isn't kept in stock there.

### 4. Turn the forecast into an order, and price the last case

Using the example above, with 4 on the shelf and a case of 6:

1. **Need:** stock to 12, minus 4 on hand, is 8 units.
2. **Round up to cases:** 8 units needs 2 cases, so 12 units.
3. **Price the last case:** the second case is kept only if the margin on the
   sales it protects beats the cost of holding it until it sells (20% of its
   cost per year by default, more if the item's sales just dropped sharply).
4. **Check the minimum:** the line joins one cart per vendor. A cart below the
   vendor's minimum is flagged and left for you to decide; a minimum never
   raises a quantity.

With a warehouse, each item gets one order to the warehouse, sized for all your
stores together, and checked day by day so every store can be kept supplied
from the warehouse (stock sitting at one store can't cover another).

[The full method](docs/how-it-works.md), with every rule and number.

**Limits to know:** stock already on order is not known (check open orders
before placing), every order is assumed to go out tomorrow, and `pull` reads
Square only. [More](docs/how-it-works.md#known-limits).

## Documentation

- [Connecting Square](docs/square-setup.md): token, permissions, troubleshooting
- [Data files](docs/data-files.md): every input and output column, and using your own CSVs
- [How it works](docs/how-it-works.md): forecast, sizing, cost test, limits
- [AGENTS.md](AGENTS.md): setup runbook for coding agents
- [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md)

## Where the math comes from

The forecast and order sizing were copied byte for byte from an existing
hosted buying planner. These docs call it "the original planner". Three files
are kept identical to it, and the tests check that they stay that way. The
original planner also knows things this tool does not, such as stock already
on order, so the two can differ.

## License

[MIT](LICENSE). Use it, change it, and build on it; the software comes
with no warranty, so check suggested orders before you place them.
