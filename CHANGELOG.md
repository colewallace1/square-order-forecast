# Changelog

## 0.1.0 (unreleased)

First public version.

- Renamed from fina-orders: the command is now `square-reorder` and the
  Python package `square_reorder`.
- `square-reorder pull`: reads locations, catalog, current stock, inventory
  changes and completed orders from Square (read-only) and writes CSVs,
  including a rebuilt end-of-day stock history per store.
- `square-reorder plan`: forecasts demand per item and store from in-stock days,
  sizes orders per store or through a warehouse, rounds to cases, prices the
  last case, and checks vendor minimums. Writes `suggested_orders.csv` and
  `forecast.csv`.
- Vendor terms by Square id, SKU or barcode; unmatched rows listed.
- Only items with a vendor are ordered. Items that sell without one are still
  forecast (`forecast.csv` is unchanged) but no longer get order lines in a
  "(no vendor)" cart; `plan` lists them in `needs_vendor.csv` (item, reason,
  units sold, expected units per week) and the summary counts them.
- When Square refuses a read, `pull` names the missing permission
  (`MERCHANT_PROFILE_READ`, `ITEMS_READ`, `INVENTORY_READ`, `ORDERS_READ`);
  the setup guide lists what each one is for, and recommends `VENDOR_READ`
  so vendor names are filled in.
- `pull` prints progress to stderr as it goes (each phase, then a running
  count during the long ones), reads stock changes and orders a week at a
  time, several weeks at once (`--workers`, default 6, 1 to 16), keeps only
  what the CSVs need from each page instead of every raw Square object, and
  retries a rate limit or brief outage up to 8 times (waits capped at 30
  seconds). Square serves stock changes 100 at a time, so a busy shop's pull
  was slow and silent. A last short read just before the counts picks up stock
  changes made while the pull ran.
- Repeat pulls read only what is new. `pull` keeps what it read in
  `pull_cache/` inside the output folder; the next pull re-reads stock changes
  recorded since 3 days before the last pull and orders closed since 7 days
  before it, merges them with what it kept and `sales.csv`, and writes the
  same CSVs a full read would. It says at the start which kind of pull it is
  doing, and reads everything again (saying why) when there is no usable
  cache, `sales.csv` is missing, the locations or their time zones changed,
  the window reaches further back than last time, or the last pull was more
  than 28 days ago. `pull --full` reads everything on request. The summary
  now says how many orders were read, and on a repeat pull since when.
- Location roles: `store`, `warehouse`, `ignore`.
- Forecast and sizing math copied byte for byte from the original planner,
  an existing hosted buying planner (its commit 2112205a).
