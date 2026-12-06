# AGENTS.md: setting up square-reorder for a retailer

This file is for AI coding agents (Claude Code, Codex, Cursor, Copilot and
similar) helping a store owner get suggested purchase orders from their Square
data. Follow it in order. A person should be able to say "set up square-reorder
for my store" and finish in one session.

## Ground rules

These protect the owner's money and their Square account. Do not bend them,
even if the owner asks.

1. **Never handle the Square access token.** Do not ask the owner to paste it
   into the chat, do not read it back, do not write it to any file (including
   `.env`, shell profiles or notes), and do not pass it on a command line. The
   owner sets `SQUARE_ACCESS_TOKEN` in their own terminal. Square's personal
   token is full-access to their account (see `docs/square-setup.md`).
2. **Read-only, always.** This tool only reads from Square. Do not write code or
   run commands that call Square write endpoints, and never place, email or
   submit an order. The output is a suggestion the owner reviews and places.
3. **Store data stays local.** `data/`, `suggested_orders.csv`, `forecast.csv`,
   `needs_vendor.csv` and `unmatched_items.csv` are the owner's business data.
   Never commit them, upload them, paste them into an issue, or add them to
   `examples/`. `.gitignore` already excludes them; keep it that way.
4. **Don't edit the shared math.** `src/square_reorder/demand_forecast.py`,
   `supplier_order_policy.py` and `warehouse_supply.py` are copied byte for
   byte from the original planner (see the README) and are hash-checked by
   the tests. If a number looks wrong, fix the inputs (`items.csv`,
   `vendors.csv`, `locations.csv`) or report it; don't patch these files to
   get a different answer.
5. **Ask before guessing business facts.** Which location is the warehouse,
   which to ignore, lead times, minimums and case packs are the owner's
   knowledge. Ask; don't invent defaults beyond the documented ones.

## Step 1: check the machine

```sh
python3 --version          # needs 3.11 or newer
```

If Python is older or missing, tell the owner to install the current release
from python.org (or `brew install python` on a Mac with Homebrew) and stop
until they have.

## Step 2: install and self-test

From the repo root:

```sh
python3 -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[test]"
python -m pytest -q                    # all tests must pass
square-reorder plan --data examples/ --out data/example/suggested_orders.csv
```

The example run should print a short summary of carts for a made-up coffee
shop. If tests fail, stop and report the failure; don't continue to real data.

## Step 3: the Square token (the owner does this)

Send the owner to `docs/square-setup.md`, section "Get an access token". Tell
them, in plain words:

- Square's token can read and change their whole account; this tool only reads.
- They should run `export SQUARE_ACCESS_TOKEN='...'` themselves, in the same
  terminal you are using (or one you can run commands in), and tell you when
  it's done. They should not paste the token to you.

Check it's set without revealing it:

```sh
test -n "$SQUARE_ACCESS_TOKEN" && echo "token is set" || echo "token is NOT set"
```

If your shell and the owner's terminal are different processes, the variable
won't carry over. Ask the owner to run the `pull` command in step 4 themselves
in their terminal, then continue from step 5 once `data/` exists.

## Step 4: pull

Ideally while the stores are closed:

```sh
square-reorder pull --out data/
```

If it fails, use the troubleshooting table in `docs/square-setup.md`. A 401
means the token is wrong or from the sandbox; a 403 means an OAuth token lacks
a permission, and the message names which one (the full list is in
`docs/square-setup.md`, "What it needs access to"). Never print request headers while debugging.

## Step 5: locations

Show the owner `data/locations.csv` (names only) and ask:

- Is there one location vendors deliver to that then supplies the stores?
  Set its `role` to `warehouse`. If not, leave all as `store` (each store gets
  its own orders).
- Are any locations not real stores to plan (gift baskets, events, online-only
  holding, a closed store)? Set `role` to `ignore`.

## Step 6: vendor terms

`data/items.csv` lists every catalog item; `data/vendors.csv` lists vendors
Square knew about. Help the owner fill them in. Useful moves:

- **Trim items.csv to what they carry.** Every row with a vendor is planned at
  every store, even if it hasn't sold lately. Ask whether archived or seasonal
  items should be removed.
- **Import a vendor price list.** If the owner has a vendor's price sheet
  (CSV or spreadsheet) with SKU or UPC, cost and case pack, map it into
  items.csv rows with a blank `variation_id` and the `sku` or `gtin` filled in;
  matching does the rest. Run `plan` and check `unmatched_items.csv`.
- **Vendors.** For each vendor ask the order minimum and its unit (`dollars`,
  `cases`, `units`, `none`), the lead time in days, and how often they order.
  Blank lead time and frequency default to 7 days and are flagged
  `default_terms`.
- **Marketplaces** with a minimum per brand (Faire, for example): one vendor
  row per brand, e.g. `Acme Salt (via Faire)`.

Column meanings are in `docs/data-files.md`. Keep the files valid CSV with the
same headers.

## Step 7: plan and explain

```sh
square-reorder plan --data data/ --out data/suggested_orders.csv
```

Then explain the result to the owner in plain language:

- The total for carts that are `ready`, and for carts `below_minimum` (their
  choice: wait, add items, or place anyway).
- Lines flagged `unit_cost_missing`, `case_pack_missing`, `default_terms` or
  `negative_on_hand`: these are the inputs worth fixing first.
- `needs_vendor.csv`: items that sell but have no vendor in items.csv. They
  are not ordered. Best sellers come first; offer to add them to items.csv
  with the owner's vendor, cost and case pack.
- Remind them: **stock already on order isn't known**, so anything ordered but
  not yet received will be suggested again. They should check open orders
  before placing.

Offer to sort or filter `suggested_orders.csv` by vendor for them to place
orders, but do not place, email or submit any order yourself.

## Each week after setup

```sh
source .venv/bin/activate
square-reorder pull --out data/
square-reorder plan --data data/ --out data/suggested_orders.csv
```

`pull` keeps the owner's `items.csv`, `vendors.csv` and location roles.

## If the owner doesn't use Square

Any system that can export daily sales per item per store, and current stock,
works. Build the CSVs described in `docs/data-files.md#using-your-own-csvs-instead-of-square`
(at minimum `sales.csv` and `items.csv`; add `stock.csv` and, if the system can
export it, daily `stock_history.csv`) and run `plan`.

## Working on the code itself

See `CONTRIBUTING.md`. Run `python -m pytest -q` before and after any change.
