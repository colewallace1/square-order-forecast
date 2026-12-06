"""CSV files the tool reads and writes, and the plain records behind them.

Every file is UTF-8 CSV with a header row. Column order below is the order
the tool writes; when reading, extra columns are ignored and column order
does not matter.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Mapping, Sequence

LOCATIONS_FIELDS = ("location_id", "name", "timezone", "role")
LOCATION_ROLES = ("store", "warehouse", "ignore")
CATALOG_FIELDS = (
    "variation_id", "sku", "item_name", "variation_name", "category",
    "subcategory", "price", "square_vendor_name", "square_unit_cost", "gtin",
)
SALES_FIELDS = ("date", "location_id", "variation_id", "units")
STOCK_FIELDS = ("location_id", "variation_id", "on_hand")
STOCK_HISTORY_FIELDS = ("date", "location_id", "variation_id", "on_hand")
ITEMS_FIELDS = ("variation_id", "sku", "name", "vendor", "unit_cost", "case_pack")
UNMATCHED_FIELDS = ITEMS_FIELDS + ("gtin",)  # gtin is optional in items.csv
VENDORS_FIELDS = ("vendor", "minimum", "minimum_unit", "lead_time_days", "order_every_days")
MINIMUM_UNITS = ("dollars", "cases", "units", "none")


class DataError(ValueError):
    """A CSV is missing, malformed, or holds a value the tool cannot read."""


@dataclass(frozen=True)
class CatalogEntry:
    variation_id: str
    sku: str = ""
    item_name: str = ""
    variation_name: str = ""
    category: str = ""
    subcategory: str = ""
    price_cents: int | None = None
    gtin: str = ""


@dataclass(frozen=True)
class Sale:
    day: date
    location_id: str
    variation_id: str
    units: float


@dataclass(frozen=True)
class Item:
    variation_id: str
    sku: str = ""
    name: str = ""
    vendor: str = ""
    unit_cost_cents: int | None = None
    case_pack: int | None = None
    gtin: str = ""


@dataclass(frozen=True)
class Vendor:
    vendor: str
    minimum: Decimal | None = None
    minimum_unit: str = ""
    lead_time_days: int | None = None
    order_every_days: int | None = None


# ---------------------------------------------------------------- money

def to_cents(text: str) -> int | None:
    """Parse "12.5", "$1,234.56" into integer cents (half-up); blank is None."""
    cleaned = str(text or "").strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise DataError(f"not a money amount: {text!r}") from exc
    if not value.is_finite() or value < 0:
        raise DataError(f"expected a finite, nonnegative money amount: {text!r}")
    try:
        return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise DataError(f"money amount is too large: {text!r}") from exc


def dollars(cents: int | None) -> str:
    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    whole, part = divmod(abs(cents), 100)
    return f"{sign}{whole}.{part:02d}"


def decimal_text(value: Decimal | float | int) -> str:
    """Render a quantity without float noise or a trailing ".0"."""
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == number.to_integral_value():
        return str(number.quantize(Decimal(1)))
    return format(number.normalize(), "f")


# ---------------------------------------------------------------- csv io

def write_csv(path: Path, fields: Sequence[str], rows: Iterable[Mapping[str, object]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: ("" if row.get(key) is None else row.get(key)) for key in fields})
            count += 1
    return count


def read_csv(path: Path, required: Sequence[str]) -> list[dict[str, str]]:
    if not path.exists():
        raise DataError(f"missing file: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle, strict=True)
        try:
            header = [name.strip() for name in reader.fieldnames or []]
        except csv.Error as exc:
            raise DataError(f"{path.name}: invalid CSV header ({exc})") from exc
        missing = [name for name in required if name not in header]
        if missing:
            raise DataError(f"{path.name} is missing column(s): {', '.join(missing)}")
        if len(set(header)) != len(header):
            raise DataError(f"{path.name}: use each column name only once")
        required_ids = {"location_id", "variation_id"}.intersection(required)
        if tuple(required) == ITEMS_FIELDS:  # Vendor sheets can identify an item by SKU or barcode.
            required_ids.discard("variation_id")
        rows = []
        try:
            for raw in reader:
                if None in raw:
                    raise DataError(f"{path.name}, row {reader.line_num}: too many columns. "
                                    "Save the file as CSV with commas inside quoted fields.")
                row = {k.strip(): (v or "").strip() for k, v in raw.items() if k}
                for key in sorted(required_ids):
                    if not row.get(key):
                        raise DataError(f"{path.name}, row {reader.line_num}: enter a {key}")
                rows.append(row)
        except csv.Error as exc:
            raise DataError(f"{path.name}, row {reader.line_num}: invalid CSV ({exc})") from exc
        return rows


def _number(text: str, path: Path, column: str) -> float:
    try:
        value = float(Decimal(text))
        if not math.isfinite(value):
            raise ValueError
        return value
    except (InvalidOperation, ValueError) as exc:
        raise DataError(f"{path.name}: {column} is not a number: {text!r}") from exc


def _whole(text: str, path: Path, column: str, *, positive: bool = False) -> int | None:
    if not text:
        return None
    value = _number(text, path, column)
    if not value.is_integer() or value < 0 or (positive and value == 0):
        kind = "a positive whole number" if positive else "a whole number of days"
        raise DataError(f"{path.name}: {column} must be {kind}: {text!r}")
    return int(value)


def _day(text: str, path: Path) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise DataError(f"{path.name}: date must be YYYY-MM-DD: {text!r}") from exc


def read_sales(path: Path) -> list[Sale]:
    sales = []
    for row in read_csv(path, SALES_FIELDS):
        sales.append(Sale(_day(row["date"], path), row["location_id"], row["variation_id"],
                          _number(row["units"], path, "units")))
    return sales


def read_stock(path: Path) -> dict[tuple[str, str], float]:
    """(variation_id, location_id) -> on hand; repeated rows are summed."""
    stock: dict[tuple[str, str], float] = {}
    for row in read_csv(path, STOCK_FIELDS):
        key = (row["variation_id"], row["location_id"])
        stock[key] = stock.get(key, 0.0) + _number(row["on_hand"], path, "on_hand")
    return stock


def read_stock_history(path: Path) -> dict[tuple[str, str, date], float]:
    """(variation_id, location_id, date) -> end-of-day on hand; repeated rows are summed."""
    history: dict[tuple[str, str, date], float] = {}
    for row in read_csv(path, STOCK_HISTORY_FIELDS):
        key = (row["variation_id"], row["location_id"], _day(row["date"], path))
        history[key] = history.get(key, 0.0) + _number(row["on_hand"], path, "on_hand")
    return history


def read_locations(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Optional: location id -> display name, and location id -> role (store/warehouse/ignore)."""
    if not path.exists():
        return {}, {}
    names, roles = {}, {}
    for row in read_csv(path, ("location_id",)):
        location = row["location_id"]
        names[location] = row.get("name") or location
        role = (row.get("role") or "").lower()
        if role and role not in LOCATION_ROLES:
            raise DataError(f"{path.name}: role for {location!r} must be store, warehouse, ignore or blank, "
                            f"not {row.get('role')!r}")
        roles[location] = role or "store"
    return names, roles


def read_catalog(path: Path) -> dict[str, CatalogEntry]:
    """Optional: without catalog.csv every item forecasts with no category."""
    if not path.exists():
        return {}
    return {
        row["variation_id"]: CatalogEntry(
            row["variation_id"], row.get("sku", ""), row.get("item_name", ""),
            row.get("variation_name", ""), row.get("category", ""), row.get("subcategory", ""),
            to_cents(row.get("price", "")), row.get("gtin", ""),
        )
        for row in read_csv(path, ("variation_id",))
    }


def read_item_rows(path: Path) -> list[Item]:
    """items.csv rows as written; variation_id may be blank (match by sku or gtin)."""
    rows = []
    for row in read_csv(path, ITEMS_FIELDS):
        rows.append(Item(
            variation_id=row["variation_id"],
            sku=row["sku"],
            name=row["name"],
            vendor=row["vendor"],
            unit_cost_cents=to_cents(row["unit_cost"]),
            case_pack=_whole(row["case_pack"], path, "case_pack", positive=True),
            gtin=row.get("gtin", ""),
        ))
    return rows


def sku_key(text: str) -> str:
    return (text or "").strip().casefold()


def gtin_key(text: str) -> str:
    """Barcode digits with leading zeros dropped, so UPC-A 012345678905 = EAN 0012345678905."""
    return "".join(ch for ch in (text or "") if ch.isdigit()).lstrip("0")


def match_items(rows: Sequence[Item], catalog: Mapping[str, CatalogEntry]) -> tuple[dict[str, Item], list[Item]]:
    """Resolve items.csv rows to catalog variations.

    A row with a variation_id is used as is when the catalog has that id (or
    there is no catalog); an id the catalog lacks (an item deleted in Square,
    or a typo) is matched by its SKU or barcode instead, and listed as
    unmatched if those find nothing. A row without an id matches every
    catalog variation with the same SKU (trimmed, any case); if its SKU is
    blank or matches nothing, every variation with the same barcode. A
    variation named by id keeps that row's terms over any SKU or barcode
    match; between two matching rows the first wins. Rows that match nothing
    are returned so they can be listed.
    """
    def known(row: Item) -> bool:
        return bool(row.variation_id) and (not catalog or row.variation_id in catalog)

    items: dict[str, Item] = {}
    for row in rows:
        if known(row) and row.variation_id not in items:
            items[row.variation_id] = row
    by_sku: dict[str, list[str]] = {}
    by_gtin: dict[str, list[str]] = {}
    for variation, entry in sorted(catalog.items()):
        if sku_key(entry.sku):
            by_sku.setdefault(sku_key(entry.sku), []).append(variation)
        if gtin_key(entry.gtin):
            by_gtin.setdefault(gtin_key(entry.gtin), []).append(variation)
    unmatched = []
    for row in rows:
        if known(row):
            continue
        if not any((row.sku, row.gtin, row.name, row.vendor)):
            continue  # a blank line in the spreadsheet
        matches = by_sku.get(sku_key(row.sku)) or by_gtin.get(gtin_key(row.gtin)) or []
        if not matches:
            unmatched.append(row)
        for variation in matches:
            items.setdefault(variation, replace(row, variation_id=variation))
    return items, unmatched


def read_items(path: Path, catalog: Mapping[str, CatalogEntry] | None = None) -> dict[str, Item]:
    return match_items(read_item_rows(path), catalog or {})[0]


def read_vendors(path: Path) -> dict[str, Vendor]:
    vendors = {}
    for row in read_csv(path, VENDORS_FIELDS):
        unit = row["minimum_unit"].lower()
        if unit and unit not in MINIMUM_UNITS:
            raise DataError(
                f"{path.name}: minimum_unit for {row['vendor']!r} must be one of "
                f"{', '.join(MINIMUM_UNITS)} or blank, not {row['minimum_unit']!r}"
            )
        minimum_text = row["minimum"].replace("$", "").replace(",", "")
        try:
            minimum = Decimal(minimum_text) if minimum_text else None
        except InvalidOperation as exc:
            raise DataError(f"{path.name}: minimum is not a number: {row['minimum']!r}") from exc
        if minimum is not None and not minimum.is_finite():
            raise DataError(f"{path.name}: minimum must be a finite number")
        if minimum is not None and minimum < 0:
            raise DataError(f"{path.name}: minimum cannot be negative: {row['minimum']!r}")
        vendors[row["vendor"]] = Vendor(
            vendor=row["vendor"],
            minimum=minimum,
            minimum_unit=unit,
            lead_time_days=_whole(row["lead_time_days"], path, "lead_time_days"),
            order_every_days=_whole(row["order_every_days"], path, "order_every_days"),
        )
    return vendors
