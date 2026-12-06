"""Command line: `square-order-forecast pull` (Square -> CSVs) and `square-order-forecast plan` (CSVs -> orders)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import warnings
from datetime import date, timedelta
from pathlib import Path
from typing import Sequence

from . import __version__, data, planner, square

ORDER_FIELDS = (
    "vendor", "location", "cart_status", "cart_total", "cart_minimum", "cart_gap",
    "variation_id", "sku", "name", "on_hand", "expected_units", "target_units",
    "service_level", "horizon_days", "exact_units", "order_units", "case_pack", "order_cases",
    "unit_cost", "line_cost", "cost_test", "flags",
)
FORECAST_FIELDS = ("variation_id", "location", "expected_units_per_week", "on_hand",
                   "weeks_of_cover", "days_of_history", "service_level")
NEEDS_VENDOR_FIELDS = ("variation_id", "sku", "gtin", "name", "reason", "units_sold",
                       "expected_units_per_week")
NO_STOCK_HISTORY_NOTE = ("No stock_history.csv: out-of-stock days count as zero demand, so items that "
                         "often run out will be under-ordered.")


def _days(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more days")
    return value


def _transfer_days(text: str) -> int:
    value = int(text)
    if value < 1:
        # A same-day move can never reach a shelf in the day-by-day sizing.
        raise argparse.ArgumentTypeError("must be at least 1 day")
    return value


def _workers(text: str) -> int:
    value = int(text)
    if not 1 <= value <= square.MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {square.MAX_WORKERS}")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="square-order-forecast", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    pull = commands.add_parser("pull", help="read sales, stock and catalog from Square into CSVs "
                                            "(token from the SQUARE_ACCESS_TOKEN environment variable)")
    pull.add_argument("--prompt-token", action="store_true",
                      help="enter the Square token privately for this pull in your own terminal")
    pull.add_argument("--out", type=Path, default=Path("data"), help="folder to write (default: data)")
    pull.add_argument("--days", type=int, default=168, help="days of sales history (default: 168)")
    pull.add_argument("--workers", type=_workers, default=square.DEFAULT_WORKERS,
                      help=f"weeks of stock changes and orders to read from Square at once, 1 to "
                           f"{square.MAX_WORKERS} (default: {square.DEFAULT_WORKERS}); lower it if "
                           "Square reports rate limiting")
    pull.add_argument("--full", action="store_true",
                      help="read all of the history from Square again, instead of only what changed "
                           "since the last pull into --out")
    plan = commands.add_parser("plan", help="size purchase orders from the CSVs in --data")
    plan.add_argument("--data", type=Path, default=Path("data"), help="folder with the CSVs (default: data)")
    plan.add_argument("--as-of", type=date.fromisoformat, default=None,
                      help="plan as of this date, YYYY-MM-DD (default: latest date in sales.csv)")
    plan.add_argument("--warehouse", default=None, metavar="LOCATION_ID",
                      help="order everything to this location and supply the stores from it "
                           "(overrides the role column in locations.csv)")
    plan.add_argument("--per-store", action="store_true",
                      help="one order per store even if locations.csv marks a warehouse")
    plan.add_argument("--receiving-days", type=_days, default=planner.DEFAULT_RECEIVING_DAYS,
                      help="days to put a delivery away (default: 1)")
    plan.add_argument("--transfer-days", type=_transfer_days, default=planner.DEFAULT_TRANSFER_DAYS,
                      help="days from the warehouse to a store shelf (default: 3)")
    plan.add_argument("--carrying-rate", type=float, default=planner.DEFAULT_CARRYING_RATE,
                      help="yearly cost of holding stock, as a share of its cost (default: 0.20)")
    plan.add_argument("--out", type=Path, default=Path("suggested_orders.csv"),
                      help="orders file to write (default: suggested_orders.csv); forecast.csv goes next to it")
    return parser


def _progress(message: str) -> None:
    # Progress goes to stderr; stdout keeps only the summary below.
    print(message, file=sys.stderr, flush=True)


def run_pull(args: argparse.Namespace) -> int:
    if args.prompt_token:
        if not sys.stdin.isatty():
            raise data.DataError("Open your own terminal to enter the Square token privately.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Square token (hidden; press Enter when done): ").strip()
        except (getpass.GetPassWarning, EOFError) as exc:
            raise data.DataError("Could not hide the token. Run pull in your own terminal.") from exc
    else:
        token = os.environ.get("SQUARE_ACCESS_TOKEN", "").strip()
    if not token:
        print("Run pull --prompt-token in your terminal, or set SQUARE_ACCESS_TOKEN.", file=sys.stderr)
        return 2
    client = square.SquareClient(token, base_url=os.environ.get("SQUARE_BASE_URL") or None)
    summary = square.pull(client, args.out, days=args.days, workers=args.workers, progress=_progress,
                          full=args.full)
    since = f" (closed since {summary['orders_since']})" if summary["orders_since"] else ""
    print(f"Wrote {', '.join(summary['written'])} to {args.out}")
    print(f"  {summary['locations']} locations, {summary['variations']} variations, "
          f"{summary['orders']} completed orders read{since}, {summary['sales_rows']} daily sales rows, "
          f"{summary['stock_rows']} stock counts, {summary['stock_history_rows']} daily stock readings")
    for note in summary["notes"]:
        print(f"  note: {note}")
    print(f"Review location roles in {args.out / 'locations.csv'}, the items you buy in "
          f"{args.out / 'items.csv'}, and delivery terms in {args.out / 'vendors.csv'}.")
    print(f'Next: square-order-forecast plan --data "{args.out}" --out "{args.out / "suggested_orders.csv"}"')
    return 0


def _number(value: float | None, places: int = 2) -> str:
    if value is None:
        return ""
    return data.decimal_text(round(value, places))


def order_rows(result: planner.Plan, names: dict[str, str]):
    for cart in result.carts:
        for line in cart.lines:
            yield {
                "vendor": cart.vendor,
                "location": names.get(cart.location, cart.location),
                "cart_status": cart.status,
                "cart_total": data.dollars(cart.total_cents),
                "cart_minimum": cart.minimum,
                "cart_gap": cart.gap,
                "variation_id": line.variation_id,
                "sku": line.sku,
                "name": line.name,
                "on_hand": _number(line.on_hand, 3),
                "expected_units": _number(line.expected_units),
                "target_units": line.target_units,
                "service_level": f"{line.service_level:.2f}",
                "horizon_days": line.horizon_days,
                "exact_units": "" if line.exact_units is None else line.exact_units,
                "order_units": line.order_units,
                "case_pack": line.case_pack or "",
                "order_cases": "" if line.order_cases is None else line.order_cases,
                "unit_cost": data.dollars(line.unit_cost_cents),
                "line_cost": data.dollars(line.line_cost_cents),
                "cost_test": line.cost_test,
                "flags": ";".join(line.flags),
            }


def forecast_rows(result: planner.Plan, names: dict[str, str]):
    for row in result.forecasts:
        yield {
            "variation_id": row.variation_id,
            "location": names.get(row.location_id, row.location_id),
            "expected_units_per_week": _number(row.expected_per_week),
            "on_hand": _number(row.on_hand, 3),
            "weeks_of_cover": _number(row.weeks_of_cover, 1),
            "days_of_history": row.history_days,
            "service_level": "" if row.service_level is None else f"{row.service_level:.2f}",
        }


def needs_vendor_rows(result: planner.Plan):
    for row in result.needs_vendor:
        yield {
            "variation_id": row.variation_id,
            "sku": row.sku,
            "gtin": row.gtin,
            "name": row.name,
            "reason": row.reason,
            "units_sold": _number(row.units_sold, 3),
            "expected_units_per_week": _number(row.expected_per_week),
        }


def summary_lines(result: planner.Plan, names: dict[str, str], unmatched: int = 0) -> list[str]:
    if result.warehouse is None:
        mode = "one order per vendor per store"
    else:
        mode = f"one order per vendor to the warehouse, {names.get(result.warehouse, result.warehouse)}"
    lines = [f"Suggested orders as of {result.as_of.isoformat()} ({mode})", ""]
    if not result.carts:
        lines.append("  No order lines were suggested for this run.")
    if result.needs_vendor:
        lines.append("  Add a supplier in items.csv for the products you want to reorder, then run plan again.")
    totals: dict[str, int] = {}
    for cart in result.carts:
        where = names.get(cart.location, cart.location)
        detail = f" (short {cart.gap} of {cart.minimum})" if cart.status == "below_minimum" else ""
        lines.append(f"  {cart.vendor:<24} {where:<18} {len(cart.lines):>3} items  "
                     f"${data.dollars(cart.total_cents):>10}  {cart.status}{detail}")
        totals[cart.status] = totals.get(cart.status, 0) + cart.total_cents
    all_lines = [line for cart in result.carts for line in cart.lines]
    lines += [
        "",
        f"  Meets vendor minimum: ${data.dollars(totals.get('ready', 0))}",
        f"  Below vendor minimum: ${data.dollars(totals.get('below_minimum', 0))}",
        f"  Items that sell but have no vendor (not ordered): {len(result.needs_vendor)}"
        + (" (listed in needs_vendor.csv)" if result.needs_vendor else ""),
        f"  Lines with no unit cost: {sum(1 for line in all_lines if line.unit_cost_cents is None)}"
        " (left out of dollar totals)",
        f"  Items not in items.csv and not sold in the last 168 days (not ordered): {len(result.no_history)}",
    ]
    if result.deferred:
        lines.append(f"  Cases held back by the cost test (cheaper to wait): {len(result.deferred)}")
    if result.not_sized:
        lines.append(f"  Items the sizing could not settle (not ordered): {len(result.not_sized)}")
        lines += [f"    {variation} at {names.get(location, location)}: {reason}"
                  for variation, location, reason in result.not_sized[:5]]
    for flag, action in (
        ("no_stock_count", "Check missing stock counts. The estimate uses zero for missing counts."),
        ("negative_on_hand", "Recount negative stock. The estimate uses zero for negative counts."),
        ("case_pack_missing", "Confirm how many units each vendor ships in a case."),
        ("default_terms", "Confirm delivery and order timing in vendors.csv. Blank terms use 7 days."),
    ):
        count = sum(flag in line.flags for line in all_lines)
        if count:
            lines.append(f"  {count} suggested line(s): {action}")
    if result.carts:
        lines.append("  Before placing an order, check units, costs and deliveries already on order.")
    if unmatched:
        lines.append(f"  {unmatched} items.csv rows matched no catalog SKU or barcode "
                     "(listed in unmatched_items.csv)")
    return lines


def run_plan(args: argparse.Namespace) -> int:
    folder: Path = args.data
    sales = data.read_sales(folder / "sales.csv")
    stock = data.read_stock(folder / "stock.csv") if (folder / "stock.csv").exists() else {}
    catalog = data.read_catalog(folder / "catalog.csv")
    items, unmatched = data.match_items(data.read_item_rows(folder / "items.csv"), catalog)
    vendors = data.read_vendors(folder / "vendors.csv") if (folder / "vendors.csv").exists() else {}
    names, roles = data.read_locations(folder / "locations.csv")
    ignored = {location for location, role in roles.items() if role == "ignore"}
    if ignored:
        # Locations marked "ignore" (a gift-basket counter, an event pop-up) play
        # no part: their sales, stock and stock history are dropped here.
        sales = [sale for sale in sales if sale.location_id not in ignored]
        stock = {key: units for key, units in stock.items() if key[1] not in ignored}
    if args.per_store and args.warehouse:
        raise data.DataError("--per-store and --warehouse cannot be used together")
    warehouse = args.warehouse
    if warehouse is None and not args.per_store:
        marked = sorted(location for location, role in roles.items() if role == "warehouse")
        if len(marked) > 1:
            raise data.DataError(f"locations.csv marks more than one warehouse: {', '.join(marked)}; "
                                 "keep one, or pick one with --warehouse")
        warehouse = marked[0] if marked else None
    known_locations = set(names) | {s.location_id for s in sales} | {loc for _, loc in stock}
    if warehouse and (warehouse in ignored or warehouse not in known_locations):
        raise data.DataError("Choose a known warehouse location ID that is not marked ignore.")
    if not any(s.location_id != warehouse for s in sales):
        raise data.DataError("No completed sales for a selling location. Check sales.csv and the "
                             "store, warehouse and ignore roles in locations.csv.")
    history_path = folder / "stock_history.csv"
    stock_history = data.read_stock_history(history_path) if history_path.exists() else None
    if stock_history is not None and ignored:
        stock_history = {key: units for key, units in stock_history.items() if key[1] not in ignored}
    if stock_history is None:
        print(NO_STOCK_HISTORY_NOTE)
    result = planner.plan(sales, stock, catalog, items, vendors, as_of=args.as_of, warehouse=warehouse,
                          stock_history=stock_history, carrying_rate=args.carrying_rate,
                          receiving_days=args.receiving_days, transfer_days=args.transfer_days)
    input_names = ("sales.csv", "items.csv", "stock.csv", "stock_history.csv", "catalog.csv",
                   "vendors.csv", "locations.csv")
    inputs = {(folder / name).resolve() for name in input_names}
    sidecars = [args.out.with_name(name) for name in ("forecast.csv", "needs_vendor.csv", "unmatched_items.csv")]
    destinations = [path.resolve() for path in [args.out, *sidecars]]
    if len(set(destinations)) != len(destinations) or inputs.intersection(destinations):
        raise data.DataError("Choose a separate orders filename, such as suggested_orders.csv. "
                             "The requested output overlaps an input or another report.")
    data.write_csv(args.out, ORDER_FIELDS, order_rows(result, names))
    forecast_path = args.out.with_name("forecast.csv")
    data.write_csv(forecast_path, FORECAST_FIELDS, forecast_rows(result, names))
    written = [str(args.out), str(forecast_path)]
    unmatched_path = args.out.with_name("unmatched_items.csv")
    if unmatched or unmatched_path.exists():
        data.write_csv(unmatched_path, data.UNMATCHED_FIELDS, (
            {"variation_id": row.variation_id, "sku": row.sku, "name": row.name, "vendor": row.vendor,
             "unit_cost": data.dollars(row.unit_cost_cents), "case_pack": row.case_pack, "gtin": row.gtin}
            for row in unmatched))
        written.append(str(unmatched_path))
    needs_vendor_path = args.out.with_name("needs_vendor.csv")
    if result.needs_vendor or needs_vendor_path.exists():
        data.write_csv(needs_vendor_path, NEEDS_VENDOR_FIELDS, needs_vendor_rows(result))
        written.append(str(needs_vendor_path))
    latest_sale = max(s.day for s in sales if s.location_id != warehouse)
    if latest_sale < date.today() - timedelta(days=1):
        print(f"Latest store sale in these files: {latest_sale}. For a current order, confirm "
              "your sales export and stock counts are up to date.")
    for line in summary_lines(result, names, len(unmatched)):
        print(line)
    print(f"\nWrote {', '.join(written)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return run_pull(args) if args.command == "pull" else run_plan(args)
    except PermissionError as exc:
        print(f"square-order-forecast: cannot access {exc.filename!r}. Close any open spreadsheet and "
              "check that you can write to the folder, then try again.", file=sys.stderr)
        return 1
    except (square.SquareError, ValueError, OSError) as exc:
        print(f"square-order-forecast: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
