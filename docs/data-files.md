# Data files

Every input and output is a plain CSV file (UTF-8, comma-separated, one header
row). You can open them in any spreadsheet app; save back as CSV.

## Files `pull` writes

`square-order-forecast pull --out data/` writes these into `data/`:

| File | Columns | Notes |
| --- | --- | --- |
| `locations.csv` | location_id, name, timezone, role | `role` is `store`, `warehouse` (the one location that receives vendor orders and supplies the stores) or `ignore` (left out of planning entirely: a gift-basket counter, an event pop-up, a closed store). New locations get `store`; `pull` keeps roles you set. |
| `catalog.csv` | variation_id, sku, item_name, variation_name, category, subcategory, price, square_vendor_name, square_unit_cost, gtin | One row per Square item variation. `gtin` is the barcode from Square's UPC field. |
| `sales.csv` | date, location_id, variation_id, units | Net units sold (returns subtracted) per item, store and local day, for the last 168 full days. Today is left out. |
| `stock.csv` | location_id, variation_id, on_hand | Current in-stock count. |
| `stock_history.csv` | date, location_id, variation_id, on_hand | Each store's stock at the end of each day, rebuilt from Square's inventory changes. See [how it works](how-it-works.md#which-days-count). |
| `items.csv` | see below | Starter list, written only if the file does not exist. |
| `vendors.csv` | see below | Starter list, written only if the file does not exist. |

`pull` never overwrites `items.csv` or `vendors.csv`, so you can run it again
any time to refresh sales and stock without losing your edits. Run it while the
stores are closed: the plan starts from yesterday's sales, and sales rung up
during the pull can leave stock history slightly off.

### pull_cache: what the next pull builds on

`pull` also writes a `pull_cache` folder next to the CSVs, so the next pull
into the same folder can read only what is new:

| File | What it holds |
| --- | --- |
| `pull_cache/stock_changes.jsonl` | Every Square stock change the last pull used (sales, deliveries, counts), cut down to item, location, quantity and times. One per line. |
| `pull_cache/state.json` | When the last pull ran, its `--days`, the location ids and time zones, and how far back the saved changes reach. |

A repeat pull also reuses `sales.csv`: it keeps the days before the orders it
re-reads and replaces the rest. It re-reads the 3 days of stock changes and
the 7 days of orders before the last pull; anything Square records later than
that for older days is picked up by the next `pull --full`.

`pull_cache` is your store's data, like the CSVs: it stays on your computer,
and `.gitignore` keeps it out of git along with the rest of `data/`. It never
holds your Square token. Deleting it is safe: the next pull reads everything
from Square again and writes it afresh. Don't edit it; if you edit or delete
`sales.csv`, run `pull --full` (a missing `sales.csv` makes the next pull a full
one on its own).

## Files you fill in

### items.csv: what you carry and who you buy it from

| Column | Meaning |
| --- | --- |
| variation_id | Square's id for the item. Leave as written, or blank it and give a SKU or barcode instead. |
| sku | Your SKU. A row with no variation_id is matched to every catalog item with this SKU (any case, spaces trimmed). |
| gtin | Optional: the barcode (UPC or EAN), used when the SKU is blank or matches nothing. Only digits count and leading zeros are ignored, so a 12-digit UPC matches its 13-digit EAN. |
| name | How the item appears on the order. |
| vendor | Who you buy it from. Must match a name in vendors.csv exactly. |
| unit_cost | What you pay per unit, in dollars, e.g. `4.40`. Blank is allowed; the line then has no cost. |
| case_pack | Units per case, e.g. `12`. Orders round up to whole cases. Blank or `1` means single units. |

**items.csv is your list of what you carry.** Every item in it that has a
vendor is planned at every store, even if it has not sold lately: an item that
sat out of stock for months has no sales, so its forecast comes from its
category and your other stores, and it gets reordered. To stop ordering an item,
delete its row or blank its vendor. The starter file lists every item in your
Square catalog, archived ones included, so trim it to what you actually stock.

Only items with a vendor are ordered. An item that sells but has no vendor
(no row in items.csv, or a row with a blank vendor) is still forecast, and is
listed in `needs_vendor.csv` when you plan, so nothing that sells is silently
ignored. Give it a vendor to start ordering it.

**Matching.** You can paste a vendor price list keyed by SKU or barcode. A row
whose variation_id is in the catalog wins over SKU and barcode rows for the
same item. A variation_id the catalog does not have (an item deleted in Square,
or a typo) is matched by that row's SKU or barcode instead. Rows that match
nothing are written to `unmatched_items.csv` when you plan, and not planned.

### vendors.csv: each vendor's terms

| Column | Meaning |
| --- | --- |
| vendor | The name used in items.csv. One cart per vendor. If a marketplace (Faire, for example) has a separate minimum per brand, make one vendor per brand, e.g. `Acme Salt (via Faire)`. |
| minimum | The order minimum as a number, e.g. `150` or `4`. |
| minimum_unit | `dollars`, `cases`, `units`, or `none` (no minimum). Blank means you don't know yet. |
| lead_time_days | Days from placing an order to it arriving. Blank means 7. |
| order_every_days | How often you order from this vendor, in days. Blank means 7. |

## Files `plan` writes

`square-order-forecast plan --data data/` prints a summary and writes, next to `--out`
(default `suggested_orders.csv`):

### suggested_orders.csv

One row per item to order, grouped into carts: one per vendor per store, or one
per vendor at the warehouse. Only items with a vendor appear here.

| Column | Meaning |
| --- | --- |
| vendor, location | The cart. |
| cart_status | `ready` (meets the minimum, or the vendor has none), `below_minimum` (`cart_gap` says how far short), `no_minimum_on_file`, `cost_missing` (dollar minimum but a line has no unit cost), or `case_pack_missing` (case minimum but a line has no case pack). |
| cart_total, cart_minimum, cart_gap | Dollars for lines with a known cost; the minimum; the shortfall. |
| variation_id, sku, name | The item. |
| on_hand | Stock at the store; in warehouse mode, the warehouse and stores together. Blank when a required count is unknown. |
| expected_units | Average demand over the item's horizon (all stores in warehouse mode). |
| target_units | The demand the horizon must cover at the service level. |
| service_level, horizon_days | See [how it works](how-it-works.md). |
| exact_units | Units needed before rounding to the case. |
| order_units, case_pack, order_cases | What to order. |
| unit_cost, line_cost | Dollars. |
| cost_test | `case_kept`, `marginal_case_dropped` (the last case did not pay for itself), or blank for single-unit items. |
| flags | See below. |

Flags: `negative_on_hand` (Square shows less than zero; treated as zero),
`no_stock_count` (no stock row; treated as zero), `unit_cost_missing`,
`case_pack_missing`, `default_terms` (vendor's lead time or order frequency
blank, 7 days used), `horizon_capped` (horizon over 60 days, cut to 60),
`cost_test_skipped` (ordered in cases but unit cost or catalog price missing),
`no_reorder_p80_zero` (warehouse mode: at least one store sells this too
rarely to be kept in stock).

A vendor minimum never raises a quantity. A cart below its minimum is your
call: wait, add items, or place it anyway.

### forecast.csv

Every forecast item at every store, with or without a vendor: variation_id, location,
expected_units_per_week, on_hand, weeks_of_cover, days_of_history (in-stock
days the forecast learned from), service_level (0 means the store is not kept
in stock for this item).

### needs_vendor.csv

Lists items that sell but have no vendor. A subsequent successful plan clears resolved rows. One row per item, best
sellers first. These items are forecast but not ordered.

| Column | Meaning |
| --- | --- |
| variation_id, sku, gtin, name | The item, from items.csv or the catalog. Copy these into items.csv. |
| reason | `not_in_items_csv` (no row matched the item) or `vendor_blank` (the row has no vendor). |
| units_sold | Net units sold at the stores in the last 168 days. |
| expected_units_per_week | Forecast demand, all stores together. |

### unmatched_items.csv

Lists items.csv rows that matched no catalog item. A subsequent successful plan clears resolved rows.

## Using your own CSVs instead of Square

Skip `pull`, put these files in a folder, and run `square-order-forecast plan --data that-folder/`:

- `sales.csv` (required). One row per item per store per day it sold; days
  with no sales need no row. Any ids work as long as they match across files.
- `items.csv` (required) and `vendors.csv` (recommended).
- `stock.csv` (recommended). Without it every item is treated as out of stock.
- `stock_history.csv` (recommended). Without it the plan prints a warning and
  out-of-stock days count as zero demand.
- `catalog.csv` (optional). `category` and `subcategory` let similar items
  inform each other's forecasts; `price` enables the cost test; names and SKUs
  fill in where items.csv has none. With no catalog, items.csv ids are taken as
  written.
- `locations.csv` (optional). Store names, and `role` for the warehouse or
  locations to ignore.

So any point-of-sale system works if you can export daily sales and stock.
