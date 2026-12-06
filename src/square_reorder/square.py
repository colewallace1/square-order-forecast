"""Read-only Square client: locations, catalog, stock, stock history, and daily net unit sales.

Only GET/search endpoints are called. The access token is held in memory,
sent in the Authorization header, and never logged or written.

Stock changes and orders are read in 7-day slices, several at once. Each page
is cut down to what the CSVs need as it arrives, so a busy shop's months of
raw Square objects are never all held in memory.

A repeat pull into the same folder reads only what is new. The stock changes
read last time are kept in ``pull_cache/`` and ``sales.csv`` holds last time's
daily sales; a repeat pull re-reads a few days before the last pull, merges,
and runs the same stock-history and sales code over the merged set, so it
writes the same CSVs a full read would.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, NamedTuple, Sequence, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import data

SQUARE_VERSION = "2026-08-19"  # pinned to match the original planner's Square connector
DEFAULT_BASE_URL = "https://connect.squareup.com"
SQUARE_HOSTS = (DEFAULT_BASE_URL, "https://connect.squareupsandbox.com")
SKIPPED_LINE_TYPES = {"CUSTOM_AMOUNT", "GIFT_CARD"}
# Square documents TRANSFER as not accepted in this filter; transfer bodies that
# come back anyway are still read.
CHANGE_TYPES = ("PHYSICAL_COUNT", "ADJUSTMENT")
# The Square permission each call needs (docs/square-setup.md lists them). A
# personal access token has all of them; an OAuth token has what was granted.
PERMISSIONS = {
    "/v2/locations": "MERCHANT_PROFILE_READ",
    "/v2/catalog/search": "ITEMS_READ",
    "/v2/inventory/counts/batch-retrieve": "INVENTORY_READ",
    "/v2/inventory/changes/batch-retrieve": "INVENTORY_READ",
    "/v2/orders/search": "ORDERS_READ",
    "/v2/vendors/bulk-retrieve": "VENDOR_READ",
}
# A long pull should ride out a rate limit or a brief outage: 8 tries, waiting
# 1, 2, 4, 8, 16, 30 and 30 seconds between them (longer if Square asks).
MAX_ATTEMPTS = 8
MAX_BACKOFF_SECONDS = 30.0
# Stock changes and orders are read in slices this long, several at once.
# Neighbouring slices overlap by a second, since Square does not say whether
# its time bounds are inclusive; a change or order read twice is kept once.
SLICE = timedelta(days=7)
SLICE_OVERLAP = timedelta(seconds=1)
DEFAULT_WORKERS = 6
MAX_WORKERS = 16
PROGRESS_SECONDS = 10.0  # at most one running progress line this often
# A repeat pull keeps last time's stock changes here, inside the output folder.
CACHE_DIR = "pull_cache"
CACHE_CHANGES = "stock_changes.jsonl"
CACHE_STATE = "state.json"
CACHE_VERSION = 1
# A repeat pull re-reads stock changes recorded this long before the last pull,
# and orders closed this long before it; anything Square records later than
# that for older days is picked up by the next full pull.
CHANGES_OVERLAP = timedelta(days=3)
ORDERS_OVERLAP = timedelta(days=7)
CACHE_MAX_AGE = timedelta(days=28)  # an older last pull means a full read

Progress = Callable[[str], None]
T = TypeVar("T")

# (method, url, headers, body, timeout) -> (status, headers, body)
Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, Mapping[str, str], bytes]]


class SquareError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # An authenticated API read must finish at its original address.


@lru_cache(maxsize=1)
def _square_opener():
    # Building an HTTPS handler loads the OS trust store. Reuse it across all
    # pages of a pull, as urllib's default opener does.
    return urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
                     timeout: float) -> tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with _square_opener().open(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


class SquareClient:
    def __init__(self, token: str, *, base_url: str | None = None, transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep, max_attempts: int = MAX_ATTEMPTS,
                 timeout: float = 60.0) -> None:
        if not token:
            raise SquareError("SQUARE_ACCESS_TOKEN is not set")
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        if self.base_url not in SQUARE_HOSTS:
            raise SquareError("SQUARE_BASE_URL must be the HTTPS Square production or sandbox address.")
        self._token = token
        self._transport = transport
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"SquareClient(base_url={self.base_url!r})"

    # Safe to call from several threads at once: a request keeps all its state
    # in local variables, and nothing on the client changes after __init__.
    def request(self, method: str, path: str, body: Mapping[str, object] | None = None) -> dict:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Square-Version": SQUARE_VERSION,
            "Accept": "application/json",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            try:
                status, response_headers, raw = self._transport(
                    method, self.base_url + path, headers, payload, self._timeout)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if last:
                    raise SquareError(f"could not reach Square for {method} {path}: "
                                      f"{exc.__class__.__name__}") from None
                self._sleep(_backoff(attempt))
                continue
            if (status == 429 or 500 <= status <= 599) and not last:
                retry_after = {k.lower(): v for k, v in response_headers.items()}.get("retry-after")
                try:
                    delay = float(retry_after) if retry_after else 0.0
                except ValueError:
                    delay = 0.0
                self._sleep(max(delay, _backoff(attempt)))
                continue
            try:
                parsed = json.loads(raw)
            except (UnicodeError, ValueError):
                parsed = None
            if not isinstance(parsed, dict):
                if 200 <= status < 300:
                    raise SquareError(f"Square returned unreadable data for {method} {path}. Retry the pull.")
                parsed = {}
            errors = parsed.get("errors") or []
            if not 200 <= status < 300 or errors:
                codes = ", ".join(
                    f"{e.get('code')}: {e.get('detail')}" for e in errors if isinstance(e, Mapping)
                ) or "no error detail"
                hint = ""
                if status == 403 and path in PERMISSIONS:
                    hint = (f". This token is not allowed to read this: it needs Square's "
                            f"{PERMISSIONS[path]} permission (see docs/square-setup.md)")
                elif status == 401:
                    hint = (". Square did not accept the token: it is wrong, expired or revoked, "
                            "or a sandbox token used against production (see docs/square-setup.md)")
                message = f"Square {method} {path} failed (HTTP {status}): {codes}{hint}"
                raise SquareError(message.replace(self._token, "[redacted]"), status)
            return parsed
        raise AssertionError("unreachable")

    def _pages(self, path: str, body: Mapping[str, object], key: str) -> Iterator[list[dict]]:
        """Each page's objects in turn, following the cursor."""
        body = dict(body)
        while True:
            response = self.request("POST", path, body)
            yield [obj for obj in response.get(key) or [] if isinstance(obj, Mapping)]
            cursor = str(response.get("cursor") or "").strip()
            if not cursor:
                return
            body["cursor"] = cursor

    def _paged(self, path: str, body: Mapping[str, object], key: str) -> list[dict]:
        return [obj for page in self._pages(path, body, key) for obj in page]

    def locations(self) -> list[dict]:
        return [loc for loc in self.request("GET", "/v2/locations").get("locations") or []
                if isinstance(loc, Mapping) and loc.get("id")]

    def catalog_objects(self) -> list[dict]:
        return self._paged("/v2/catalog/search", {
            "object_types": ["ITEM", "CATEGORY"],
            "include_deleted_objects": False,
            "include_related_objects": False,
            "limit": 1000,
        }, "objects")

    def vendor_names(self, vendor_ids: Sequence[str]) -> dict[str, str] | None:
        """Vendor id -> name. None when the token lacks VENDOR_READ (optional)."""
        names: dict[str, str] = {}
        for chunk in _chunks(list(vendor_ids), 100):
            try:
                response = self.request("POST", "/v2/vendors/bulk-retrieve", {"vendor_ids": list(chunk)})
            except SquareError as exc:
                if exc.status in (401, 403, 404):
                    return None
                raise
            for vendor_id, entry in (response.get("responses") or {}).items():
                vendor = entry.get("vendor") if isinstance(entry, Mapping) else None
                if isinstance(vendor, Mapping) and vendor.get("name"):
                    names[str(vendor_id)] = str(vendor["name"]).strip()
        return names

    def inventory_counts(self, variation_ids: Sequence[str], location_ids: Sequence[str]) -> dict[tuple[str, str], Decimal]:
        latest: dict[tuple[str, str], tuple[str, Decimal]] = {}
        for chunk in _chunks(list(variation_ids), 1000):
            counts = self._paged("/v2/inventory/counts/batch-retrieve", {
                "catalog_object_ids": list(chunk),
                "location_ids": list(location_ids),
                "states": ["IN_STOCK"],
                "limit": 1000,
            }, "counts")
            for count in counts:
                if count.get("state") != "IN_STOCK":
                    continue
                key = (str(count.get("catalog_object_id") or ""), str(count.get("location_id") or ""))
                stamp = str(count.get("calculated_at") or "")
                quantity = _decimal(count.get("quantity"))
                if quantity is not None and (key not in latest or stamp > latest[key][0]):
                    latest[key] = (stamp, quantity)
        return {key: value for key, (_, value) in latest.items()}

    def inventory_changes(self, location_ids: Sequence[str], updated_after: str,
                          updated_before: str | None = None,
                          on_page: Callable[[int], None] | None = None) -> list[Change]:
        """Physical counts and adjustments at these locations updated in a time
        range (open-ended when ``updated_before`` is None), each cut down to what
        ``stock_history`` needs as its page arrives, served-twice ones dropped."""
        body: dict[str, object] = {
            "location_ids": list(location_ids),
            "types": list(CHANGE_TYPES),
            "updated_after": updated_after,
            "limit": 1000,
        }
        if updated_before is not None:
            body["updated_before"] = updated_before
        changes: list[Change] = []
        seen: set[str] = set()
        for page in self._pages("/v2/inventory/changes/batch-retrieve", body, "changes"):
            for change in page:
                reduced = reduce_change(change)
                if reduced.key and reduced.key in seen:
                    continue  # a change served twice must be walked back only once
                seen.add(reduced.key)
                changes.append(reduced)
            if on_page is not None:
                on_page(len(page))
        return changes

    def order_sales(self, location_ids: Sequence[str], start_at: str, end_at: str,
                    zones: Mapping[str, ZoneInfo],
                    on_page: Callable[[int], None] | None = None) -> list[tuple[str, OrderSales | None]]:
        """(order id, its units by local day) for completed orders closed in a
        time range, each cut down as its page arrives. Orders with no id are
        dropped; an order with no close time keeps its id and no sales."""
        found: list[tuple[str, OrderSales | None]] = []
        for chunk in _chunks(list(location_ids), 10):
            for page in self._pages("/v2/orders/search", {
                "location_ids": list(chunk),
                "query": {
                    "filter": {
                        "date_time_filter": {"closed_at": {"start_at": start_at, "end_at": end_at}},
                        "state_filter": {"states": ["COMPLETED"]},
                    },
                    "sort": {"sort_field": "CLOSED_AT", "sort_order": "ASC"},
                },
                "limit": 1000,
                "return_entries": False,
            }, "orders"):
                found += [(str(order["id"]), reduce_order(order, zones)) for order in page if order.get("id")]
                if on_page is not None:
                    on_page(len(page))
        return found


# ---------------------------------------------------------------- transforms

def _backoff(attempt: int) -> float:
    return min(MAX_BACKOFF_SECONDS, 2.0 ** (attempt - 1))


def _chunks(values: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value).strip()) if value not in (None, "") else None
    except InvalidOperation:
        return None


def _amount(money: object) -> int | None:
    amount = money.get("amount") if isinstance(money, Mapping) else None
    return int(amount) if isinstance(amount, (int, float)) else None


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _parse_time(text: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _whole_second(moment: datetime) -> datetime:
    return moment.replace(microsecond=0)


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def category_levels(categories: Mapping[str, Mapping], category_id: str) -> tuple[str, str]:
    """(top-level name, next level name) for a category, walking parent_category.id."""
    path: list[str] = []
    seen: set[str] = set()
    current = category_id
    while current and current in categories and current not in seen:
        seen.add(current)
        info = categories[current].get("category_data") or {}
        path.append(str(info.get("name") or "").strip())
        parent = info.get("parent_category")
        current = str(parent.get("id") or "") if isinstance(parent, Mapping) else ""
    path.reverse()
    return (path[0] if path else "", path[1] if len(path) > 1 else "")


def catalog_rows(objects: Sequence[Mapping]) -> tuple[list[dict], dict[str, str]]:
    """Catalog CSV rows (vendor name blank) and variation id -> Square vendor id."""
    categories = {str(o["id"]): o for o in objects if o.get("type") == "CATEGORY" and o.get("id")}
    rows, vendor_ids = [], {}
    for obj in objects:
        item = obj.get("item_data") if obj.get("type") == "ITEM" else None
        if not isinstance(item, Mapping):
            continue
        ref = item.get("reporting_category") or {}
        first = (item.get("categories") or [{}])[0]
        category_id = str((ref.get("id") if isinstance(ref, Mapping) else "")
                          or (first.get("id") if isinstance(first, Mapping) else "")
                          or item.get("category_id") or "")
        top, sub = category_levels(categories, category_id)
        for variation in item.get("variations") or []:
            info = variation.get("item_variation_data") if isinstance(variation, Mapping) else None
            if not isinstance(info, Mapping) or not variation.get("id"):
                continue
            vendor_info = (info.get("vendor_information") or [{}])[0]
            vendor_info = vendor_info if isinstance(vendor_info, Mapping) else {}
            if vendor_info.get("vendor_id"):
                vendor_ids[str(variation["id"])] = str(vendor_info["vendor_id"])
            rows.append({
                "variation_id": str(variation["id"]),
                "sku": str(info.get("sku") or "").strip(),
                "item_name": str(item.get("name") or "").strip(),
                "variation_name": str(info.get("name") or "").strip(),
                "category": top,
                "subcategory": sub,
                "price": data.dollars(_amount(info.get("price_money"))),
                "square_vendor_name": str(vendor_info.get("vendor_name") or "").strip(),
                "square_unit_cost": data.dollars(_amount(vendor_info.get("unit_cost_money"))),
                "gtin": str(info.get("upc") or "").strip(),
            })
    rows.sort(key=lambda row: row["variation_id"])
    return rows, vendor_ids


def _counted_lines(lines: object) -> Iterable[tuple[str, Decimal]]:
    for line in lines or []:
        if not isinstance(line, Mapping) or not line.get("catalog_object_id"):
            continue  # custom amounts and unlinked lines carry no item
        if str(line.get("item_type") or "ITEM").upper() in SKIPPED_LINE_TYPES:
            continue
        quantity = _decimal(line.get("quantity"))
        if quantity is not None:
            yield str(line["catalog_object_id"]), quantity


class OrderSales(NamedTuple):
    """One order cut down to what sales.csv needs: where, which local day, and
    signed units per variation (sold lines plus, returned lines minus)."""
    location: str
    day: date
    lines: tuple[tuple[str, Decimal], ...]


def reduce_order(order: Mapping, zones: Mapping[str, ZoneInfo]) -> OrderSales | None:
    """None when the order has no close (or create) time."""
    location = sys.intern(str(order.get("location_id") or ""))
    closed = _parse_time(order.get("closed_at") or order.get("created_at"))
    if closed is None:
        return None
    day = closed.astimezone(zones.get(location, ZoneInfo("UTC"))).date()
    lines = [(sys.intern(variation), quantity) for variation, quantity in _counted_lines(order.get("line_items"))]
    for returned in order.get("returns") or []:
        if isinstance(returned, Mapping):
            lines += [(sys.intern(variation), -abs(quantity))
                      for variation, quantity in _counted_lines(returned.get("return_line_items"))]
    return OrderSales(location, day, tuple(lines))


def add_sales(totals: dict[tuple[date, str, str], Decimal], sale: OrderSales | None,
              keep: Callable[[str, date], bool]) -> None:
    if sale is None or not keep(sale.location, sale.day):
        return
    for variation, quantity in sale.lines:
        totals[(sale.day, sale.location, variation)] += quantity


def sales_rows(totals: Mapping[tuple[date, str, str], Decimal]) -> list[dict]:
    return [
        {"date": day.isoformat(), "location_id": location, "variation_id": variation,
         "units": data.decimal_text(units)}
        for (day, location, variation), units in sorted(totals.items()) if units != 0
    ]


def daily_sales(orders: Sequence[Mapping], zones: Mapping[str, ZoneInfo],
                keep: Callable[[str, date], bool]) -> list[dict]:
    """Net units per location-local day: sold line items minus returned ones."""
    totals: dict[tuple[date, str, str], Decimal] = defaultdict(Decimal)
    for order in orders:
        add_sales(totals, reduce_order(order, zones), keep)
    return sales_rows(totals)


def _change_events(change: Mapping) -> tuple[datetime | None, list[tuple[str, str, Decimal]], tuple[str, str] | None]:
    """When a change happened, its signed effects on IN_STOCK by (variation, location),
    and the (variation, location) it re-counts, if it is an IN_STOCK physical count."""
    kind = str(change.get("type") or "")
    body = change.get({"ADJUSTMENT": "adjustment", "TRANSFER": "transfer",
                       "PHYSICAL_COUNT": "physical_count"}.get(kind, ""))
    if not isinstance(body, Mapping):
        return None, [], None
    when = _parse_time(body.get("occurred_at") or body.get("created_at"))
    variation = str(body.get("catalog_object_id") or "")
    quantity = _decimal(body.get("quantity"))
    if when is None or not variation or quantity is None:
        return None, [], None
    if kind == "PHYSICAL_COUNT":
        recount = (variation, str(body.get("location_id") or ""))
        return when, [], (recount if body.get("state") == "IN_STOCK" else None)
    if kind == "TRANSFER":
        if body.get("state") != "IN_STOCK":
            return when, [], None
        return when, [(variation, str(body.get("from_location_id") or ""), -quantity),
                      (variation, str(body.get("to_location_id") or ""), quantity)], None
    # Since Square-Version 2026-07-15 a move between locations is an adjustment
    # whose from_location_id and to_location_id differ; each state is read at
    # its own location. A same-location IN_STOCK -> IN_STOCK move nets to zero.
    location = str(body.get("location_id") or "")
    source = str(body.get("from_location_id") or location)
    destination = str(body.get("to_location_id") or location)
    effects = []
    if body.get("from_state") == "IN_STOCK":
        effects.append((variation, source, -quantity))
    if body.get("to_state") == "IN_STOCK":
        effects.append((variation, destination, quantity))
    if len(effects) == 2 and source == destination:
        effects = []
    return when, effects, None


class Change(NamedTuple):
    """One Square inventory change cut down to what ``stock_history`` needs."""
    key: str              # the adjustment, count or transfer id ("" if none), to drop repeats
    kind: str             # ADJUSTMENT, PHYSICAL_COUNT or TRANSFER
    when: datetime | None
    effects: tuple[tuple[str, str, Decimal], ...]  # signed IN_STOCK effects by (variation, location)
    recount: tuple[str, str] | None                # the (variation, location) an IN_STOCK count sets
    count_id: str         # a physical count's own id
    links_count: str      # an adjustment's physical_count_id
    recorded: datetime | None = None  # when Square recorded it (created_at, else occurred_at)


_KINDS = {"ADJUSTMENT": "ADJUSTMENT", "PHYSICAL_COUNT": "PHYSICAL_COUNT", "TRANSFER": "TRANSFER"}


def _pair(variation: str, location: str) -> tuple[str, str]:
    return sys.intern(variation), sys.intern(location)


def reduce_change(change: Mapping) -> Change:
    kind = str(change.get("type") or "")
    body = next((change.get(k) for k in ("adjustment", "physical_count", "transfer")
                 if isinstance(change.get(k), Mapping)), {})
    when, effects, recount = _change_events(change)
    count = change.get("physical_count") if kind == "PHYSICAL_COUNT" else None
    adjustment = change.get("adjustment") if kind == "ADJUSTMENT" else None
    return Change(
        key=str(body.get("id") or ""),
        kind=_KINDS.get(kind, ""),
        when=when,
        effects=tuple((*_pair(variation, location), delta) for variation, location, delta in effects),
        recount=_pair(*recount) if recount else None,
        count_id=str(count.get("id") or "") if isinstance(count, Mapping) else "",
        links_count=(str(adjustment["physical_count_id"])
                     if isinstance(adjustment, Mapping) and adjustment.get("physical_count_id") else ""),
        recorded=_parse_time(body.get("created_at") or body.get("occurred_at")),
    )


# ---------------------------------------------------------------- the cache

def _stamp(moment: datetime | None) -> str | None:
    """RFC 3339 in UTC, keeping any fraction of a second (None stays None)."""
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _strict_time(text: object) -> datetime:
    moment = _parse_time(text) if isinstance(text, str) else None
    if moment is None:
        raise ValueError(f"not a time: {text!r}")
    return moment


def change_line(change: Change) -> str:
    """One cached change as a JSON line: quantities as text, times as RFC 3339."""
    return json.dumps({
        "key": change.key, "kind": change.kind, "when": _stamp(change.when),
        "effects": [[variation, location, str(delta)] for variation, location, delta in change.effects],
        "recount": list(change.recount) if change.recount else None,
        "count_id": change.count_id, "links_count": change.links_count,
        "recorded": _stamp(change.recorded),
    }, separators=(",", ":"))


def change_from_line(line: str) -> Change:
    raw = json.loads(line)
    recount = raw["recount"]
    return Change(
        key=str(raw["key"]),
        kind=str(raw["kind"]),
        when=None if raw["when"] is None else _strict_time(raw["when"]),
        effects=tuple((*_pair(str(variation), str(location)), Decimal(str(delta)))
                      for variation, location, delta in raw["effects"]),
        recount=_pair(str(recount[0]), str(recount[1])) if recount else None,
        count_id=str(raw["count_id"]),
        links_count=str(raw["links_count"]),
        recorded=None if raw["recorded"] is None else _strict_time(raw["recorded"]),
    )


class LastPull(NamedTuple):
    """What ``pull_cache/state.json`` says about the last pull into a folder."""
    pulled_at: datetime
    days: int
    location_ids: tuple[str, ...]
    time_zones: dict[str, str]
    changes_from: datetime   # the cached changes cover everything recorded from here on


NO_CACHE = "this folder has no earlier pull to build on"
CACHE_UNREADABLE = "the saved copy of the last pull in pull_cache could not be read"


def read_last_pull(out_dir: Path) -> tuple[LastPull | None, str]:
    """The last pull's state, or None and the reason in plain words."""
    path = out_dir / CACHE_DIR / CACHE_STATE
    if not path.exists():
        return None, NO_CACHE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["version"] != CACHE_VERSION:
            raise ValueError("another version")
        days, ids, zones = raw["days"], raw["location_ids"], raw["time_zones"]
        if (not isinstance(days, int) or isinstance(days, bool) or not isinstance(ids, list)
                or not all(isinstance(i, str) for i in ids) or not isinstance(zones, dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in zones.items())):
            raise ValueError("wrong types")
        return LastPull(_strict_time(raw["pulled_at"]), days, tuple(ids), dict(zones),
                        _strict_time(raw["changes_from"])), ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, CACHE_UNREADABLE


def read_cached_changes(out_dir: Path) -> list[Change]:
    with (out_dir / CACHE_DIR / CACHE_CHANGES).open(encoding="utf-8") as handle:
        return [change_from_line(line) for line in handle if line.strip()]


def _replace(path: Path, lines: Iterable[str]) -> None:
    """Write through a temporary file and rename it, so a failed write leaves
    the previous file whole."""
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            handle.write(line + "\n")
    os.replace(temporary, path)


def write_cache(out_dir: Path, changes: Iterable[Change], state: Mapping[str, object]) -> None:
    """The changes first, state.json last: until state.json is replaced, the
    next pull still reads the previous state (and the changes cached with it
    or after it, which cover at least as much)."""
    folder = out_dir / CACHE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    _replace(folder / CACHE_CHANGES, (change_line(change) for change in changes))
    _replace(folder / CACHE_STATE, [json.dumps(state, indent=2)])


def merge_cached_changes(cached: Iterable[Change], fresh: Sequence[Change],
                         recorded_from: datetime) -> list[Change]:
    """Last pull's changes plus this pull's re-read, as one read from
    ``recorded_from`` would return them: a re-read change replaces its cached
    copy (by id; changes with no id by their whole content), and changes
    recorded before ``recorded_from`` are dropped."""
    fresh_keys = {change.key for change in fresh if change.key}
    merged: list[Change] = []
    seen_plain: set[Change] = set()

    def add(change: Change, read_now: bool) -> None:
        if change.recorded is None:
            if not read_now:
                return  # no record time: kept only while Square still serves it
        elif change.recorded < recorded_from:
            return
        if not change.key:
            if change in seen_plain:
                return
            seen_plain.add(change)
        merged.append(change)

    for change in fresh:
        add(change, True)
    for change in cached:
        if not (change.key and change.key in fresh_keys):
            add(change, False)
    return merged


def stock_history(changes: Sequence[Mapping | Change], counts: Mapping[tuple[str, str], Decimal],
                  zones: Mapping[str, ZoneInfo], first_day: Mapping[str, date],
                  last_day: Mapping[str, date]) -> tuple[list[dict], set[tuple[str, str]]]:
    """End-of-day IN_STOCK on hand per (variation, location, local date).

    Square serves the current count and the changes that led to it, so each
    day's close is found by walking back from now: undo every change at or
    after the next local midnight. A physical count on its own sets the
    quantity without saying what it was before, so days before the latest such
    count get no row; a count linked to an adjustment is walked through. Only locations in ``first_day`` are written, for dates from
    ``first_day`` to ``last_day``; a pair is written when it has a current
    count or any change. Returns the rows and the pairs cut off by a count.
    """
    reduced = [change if isinstance(change, Change) else reduce_change(change) for change in changes]
    # Some inventory systems (Thrive, for one) write a stock correction into
    # Square as an adjustment carrying the difference plus a physical count
    # restating the total, linked by the adjustment's physical_count_id. The
    # adjustment already says what changed, so that count is no cut-off.
    linked_counts = {change.links_count for change in reduced if change.links_count}
    events: dict[tuple[str, str], list[tuple[datetime, int, Decimal]]] = defaultdict(list)
    for change in reduced:
        for variation, location, delta in change.effects:
            if location in first_day:
                events[(variation, location)].append((change.when, 0, delta))
        if change.count_id and change.count_id in linked_counts:
            continue
        if change.recount and change.recount[1] in first_day:
            events[change.recount].append((change.when, 1, Decimal(0)))
    pairs = {pair for pair in counts if pair[1] in first_day} | set(events)
    rows, cut_off = [], set()
    for variation, location in sorted(pairs, key=lambda pair: (pair[1], pair[0])):
        value = counts.get((variation, location), Decimal(0))
        pending = sorted(events.get((variation, location), []), key=lambda e: e[0], reverse=True)
        zone = zones.get(location, ZoneInfo("UTC"))
        index, day, pair_rows = 0, last_day[location], []
        while day >= first_day[location]:
            close = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone)
            while index < len(pending) and pending[index][0] >= close:
                _, recount, delta = pending[index]
                if recount:
                    break
                value -= delta
                index += 1
            if index < len(pending) and pending[index][0] >= close:
                cut_off.add((variation, location))
                break  # a physical count: earlier closes are unknown
            pair_rows.append({"date": day.isoformat(), "location_id": location,
                              "variation_id": variation, "on_hand": data.decimal_text(value)})
            day -= timedelta(days=1)
        rows += reversed(pair_rows)
    return rows, cut_off


def _display_name(row: Mapping[str, str]) -> str:
    variation = row["variation_name"]
    if not variation or variation.casefold() == "regular":
        return row["item_name"]
    return f"{row['item_name']} - {variation}"


class _Stopped(Exception):
    """Raised in a slice still reading after another slice has failed."""


def time_slices(start: datetime, end: datetime) -> list[tuple[datetime, datetime | None]]:
    """``SLICE``-long (after, before) ranges from ``start`` to ``end``. Each
    after the first starts ``SLICE_OVERLAP`` early, so a change or order exactly
    on a boundary is read whichever way Square treats its bounds; the last
    range has no end (None)."""
    slices: list[tuple[datetime, datetime | None]] = []
    edge = start
    while True:
        after = start if edge == start else edge - SLICE_OVERLAP
        if edge + SLICE >= end:
            slices.append((after, None))
            return slices
        slices.append((after, edge + SLICE))
        edge += SLICE


def _read_slices(label: str, slices: Sequence[tuple[str, str | None]],
                 fetch: Callable[[str, str | None, Callable[[int], None]], T],
                 merge: Callable[[T], None], workers: int, report: Progress) -> None:
    """Run ``fetch(after, before, on_page)`` for every slice on up to ``workers``
    threads. Results are merged here, in this thread and in slice order, so the
    outcome is the same for any number of workers. Workers share nothing but a
    locked page counter used for the progress line."""
    total = len(slices)
    lock = threading.Lock()
    stop = threading.Event()
    read = 0

    def on_page(count: int) -> None:
        nonlocal read
        if stop.is_set():
            raise _Stopped()
        with lock:
            read += count

    def run(after: str, before: str | None) -> T:
        if stop.is_set():
            raise _Stopped()
        return fetch(after, before, on_page)

    def status() -> str:
        with lock:
            return f"{read:,} read"

    results: dict[int, T] = {}
    merged = 0
    last_report = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="square-reorder-square")
    try:
        pending: dict[Future[T], int] = {
            pool.submit(run, after, before): index for index, (after, before) in enumerate(slices)}
        while pending:
            done, _ = wait(pending, timeout=max(PROGRESS_SECONDS, 0.05), return_when=FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future)] = future.result()  # a failed slice ends the pull here
            while merged in results:
                merge(results.pop(merged))
                merged += 1
            if pending and time.monotonic() - last_report >= PROGRESS_SECONDS:
                report(f"  {label}: {status()}, {total - len(pending)} of {total} weeks done")
                last_report = time.monotonic()
    except BaseException:
        stop.set()  # slices still reading stop at their next page
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    report(f"  {label}: {status()}, all {total} weeks done")


def _local_day(moment: datetime) -> str:
    """The date on this computer's clock, for progress lines and the summary."""
    return moment.astimezone().date().isoformat()


def _weeks(count: int) -> str:
    return f"{count} week" if count == 1 else f"{count} weeks"


def _why_full(last: LastPull, out_dir: Path, now: datetime, days: int, zones: Mapping[str, ZoneInfo],
              time_zones: Mapping[str, str], changes_from: datetime) -> str:
    """Why this pull must read everything again despite a readable last pull
    ("" if it need not)."""
    if not (out_dir / "sales.csv").exists():
        return "sales.csv is missing from the folder"
    if last.pulled_at > now:
        return "the last pull's time is later than now (is this computer's clock right?)"
    if now - last.pulled_at > CACHE_MAX_AGE:
        return f"the last pull was more than {CACHE_MAX_AGE.days} days ago"
    if last.location_ids != tuple(sorted(time_zones)) or last.time_zones != dict(time_zones):
        return "your Square locations or their time zones changed since the last pull"
    # The cached changes, and the days sales.csv holds, must reach back as far as this pull's window.
    if last.changes_from > changes_from or any(
            now.astimezone(zone).date() - timedelta(days=days)
            < last.pulled_at.astimezone(zone).date() - timedelta(days=last.days)
            for zone in zones.values()):
        return "this pull reaches further back than the last one did (was --days raised?)"
    return ""


def _stored_sales(path: Path, keep: Callable[[str, date], bool]) -> list[dict]:
    """The rows of last time's sales.csv that ``keep`` accepts, their text as written."""
    rows = []
    for row in data.read_csv(path, data.SALES_FIELDS):
        day = date.fromisoformat(row["date"])
        if keep(row["location_id"], day):
            rows.append({"date": day.isoformat(), "location_id": row["location_id"],
                         "variation_id": row["variation_id"], "units": row["units"]})
    return rows


def pull(client: SquareClient, out_dir: Path, *, days: int = 168, now: datetime | None = None,
         workers: int = DEFAULT_WORKERS, progress: Progress | None = None,
         full: bool = False) -> dict[str, object]:
    """Write locations, catalog, sales, stock CSVs (and starter templates) to out_dir.

    Sales cover the last ``days`` complete local days at each location,
    ending yesterday; today's partial sales are left out. Stock changes and
    orders are read in 7-day slices, ``workers`` at a time. ``progress``, if
    given, is called with a plain-words line as each phase starts and every
    ``PROGRESS_SECONDS`` or so during the long ones.

    When out_dir holds an earlier pull (``pull_cache/`` and ``sales.csv``),
    only stock changes recorded from ``CHANGES_OVERLAP`` before it and orders
    closed from ``ORDERS_OVERLAP`` before it are read, and merged with what
    was kept; ``full`` (or a reason found here) reads everything instead.
    """
    if days < 1:
        raise ValueError("--days must be at least 1")
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be from 1 to {MAX_WORKERS}")
    report: Progress = progress or (lambda message: None)
    now = now or datetime.now(timezone.utc)
    last, why_full = (None, "you asked for --full") if full else read_last_pull(out_dir)
    report("Reading locations and the item catalog from Square...")
    locations = client.locations()
    if not locations:
        raise SquareError("Square returned no locations. Check that the token belongs to your store.")
    currencies = {loc["currency"] for loc in locations if loc.get("currency")}
    if len(currencies) > 1 or currencies - {"USD", "CAD", "AUD"}:
        raise SquareError("The planner requires one dollar-and-cent currency (USD, CAD or AUD). "
                          "Check the currencies of your Square locations. No files were written.")
    zones = {str(loc["id"]): _zone(str(loc.get("timezone") or "")) for loc in locations}
    time_zones = {str(loc["id"]): str(loc.get("timezone") or "") for loc in locations}
    location_ids = sorted(zones)
    _, roles = data.read_locations(out_dir / "locations.csv")  # keep the roles you set
    if roles and set(roles).isdisjoint(location_ids):
        raise SquareError("The locations in this folder do not match this Square account. "
                          "Choose an empty --out folder for a different shop.")
    for loc in locations:
        if loc.get("status") == "INACTIVE":
            roles[str(loc["id"])] = "ignore"
    today = {location: now.astimezone(zone).date() for location, zone in zones.items()}

    def keep(location: str, day: date) -> bool:
        return today[location] - timedelta(days=days) <= day < today[location]

    catalog, vendor_ids = catalog_rows(client.catalog_objects())
    notes: list[str] = []
    if vendor_ids:
        names = client.vendor_names(sorted(set(vendor_ids.values())))
        if names is None:
            notes.append("vendor names not read (token lacks VENDOR_READ); add that permission and "
                         "pull again, or fill vendor in items.csv")
        else:
            for row in catalog:
                vendor_id = vendor_ids.get(row["variation_id"])
                if vendor_id and not row["square_vendor_name"]:
                    row["square_vendor_name"] = names.get(vendor_id, "")
    report(f"  {len(locations)} locations, {len(catalog):,} item variations")

    # Full or repeat pull. A repeat pull keeps last time's changes and the
    # sales.csv days before the orders it re-reads, and reads the rest.
    changes_from = _whole_second(now - timedelta(days=days + 3))
    if last is not None:
        why_full = _why_full(last, out_dir, now, days, zones, time_zones, changes_from)
        last = None if why_full else last
    cached: list[Change] = []
    stored_sales: list[dict] = []
    first_read_day: dict[str, date] = {}  # per location, the first local day the orders read cover whole
    if last is not None:
        order_start = _whole_second(last.pulled_at - ORDERS_OVERLAP)
        first_read_day = {loc: order_start.astimezone(zone).date() + timedelta(days=1)
                          for loc, zone in zones.items()}
        try:
            stored_sales = _stored_sales(out_dir / "sales.csv", lambda location, day: (
                location in first_read_day and keep(location, day) and day < first_read_day[location]))
        except (OSError, ValueError):
            last, why_full = None, "sales.csv could not be read"
    if last is not None and catalog:
        try:
            cached = read_cached_changes(out_dir)
        except (OSError, ValueError, KeyError, TypeError, IndexError, ArithmeticError):
            last, why_full = None, CACHE_UNREADABLE
    if last is None:
        stored_sales, first_read_day = [], {}
        order_start = _whole_second(now - timedelta(days=days + 2))
        report(f"Reading all of the history from Square: {why_full}.")
    else:
        report(f"Reading what changed since your last pull ({_local_day(last.pulled_at)}). "
               "Use --full to read everything again.")

    # Changes first, then counts, so every change walked back is in the count:
    # every slice of changes has finished before the counts are read, and the
    # last slice is open-ended so a change made during the pull is read too.
    changes: list[Change] = []
    if catalog:
        changes_start = changes_from if last is None else _whole_second(last.pulled_at - CHANGES_OVERLAP)
        change_slices = [(_rfc3339(after), _rfc3339(before) if before else None)
                         for after, before in time_slices(changes_start, now)]
        if last is None:
            report(f"Reading stock changes for the last {days + 3} days ({len(change_slices)} weeks, "
                   f"{min(workers, len(change_slices))} at a time). Square sends these 100 at a time, "
                   "so a busy shop's pull can take a long while...")
        else:
            report(f"Reading stock changes recorded since {_local_day(changes_start)} "
                   f"({_weeks(len(change_slices))}, {min(workers, len(change_slices))} at a time)...")
        seen_changes: set[str] = set()

        def merge_changes(found: list[Change]) -> None:
            for change in found:
                if change.key and change.key in seen_changes:
                    continue  # read in two neighbouring slices
                seen_changes.add(change.key)
                changes.append(change)

        _read_slices("stock changes", change_slices,
                     lambda after, before, on_page: client.inventory_changes(location_ids, after, before, on_page),
                     merge_changes, workers, report)
        # The weeks take minutes to read while the shop keeps selling. One more
        # short read from the pull's start, right before the counts, picks up
        # what changed meanwhile, so the counts and the changes agree.
        merge_changes(client.inventory_changes(location_ids, _rfc3339(_whole_second(now) - SLICE_OVERLAP)))
        if last is not None:
            # Now the same set a full read from changes_from would return.
            changes = merge_cached_changes(cached, changes, changes_from)
            cached = []
        report("Reading current stock counts...")
    counts = client.inventory_counts([row["variation_id"] for row in catalog], location_ids) if catalog else {}
    stores = [location for location in location_ids if roles.get(location) not in ("warehouse", "ignore")]
    # One extra day before the sales window: the first day's exposure needs the close before it.
    history, cut_off = stock_history(
        changes, counts, zones, {loc: today[loc] - timedelta(days=days + 1) for loc in stores},
        {loc: today[loc] - timedelta(days=1) for loc in stores})
    if cut_off:
        notes.append(f"{len(cut_off)} item-store pairs had a Square physical count in the window; "
                     "their stock history starts at the latest count")

    def keep_read(location: str, day: date) -> bool:
        # On a repeat pull, days before first_read_day come from the stored sales.csv.
        return keep(location, day) and (location not in first_read_day or day >= first_read_day[location])

    order_slices = [(_rfc3339(after), _rfc3339(before or now))
                    for after, before in time_slices(order_start, now)]
    if last is None:
        report(f"Reading completed orders for the last {days + 2} days ({len(order_slices)} weeks, "
               f"{min(workers, len(order_slices))} at a time)...")
    else:
        report(f"Reading completed orders closed since {_local_day(order_start)} "
               f"({_weeks(len(order_slices))}, {min(workers, len(order_slices))} at a time)...")
    totals: dict[tuple[date, str, str], Decimal] = defaultdict(Decimal)
    seen_orders: set[str] = set()

    def merge_orders(found: list[tuple[str, OrderSales | None]]) -> None:
        for order_id, sale in found:
            if order_id in seen_orders:
                continue  # read in two neighbouring slices, or for two location groups
            seen_orders.add(order_id)
            add_sales(totals, sale, keep_read)

    _read_slices("orders", order_slices,
                 lambda after, before, on_page: client.order_sales(location_ids, after, before, zones, on_page),
                 merge_orders, workers, report)
    sales = sales_rows(totals)
    if stored_sales:
        sales = sorted(sales + stored_sales, key=lambda row: (row["date"], row["location_id"], row["variation_id"]))

    report(f"Writing files to {out_dir}...")
    out_dir.mkdir(parents=True, exist_ok=True)
    data.write_csv(out_dir / "locations.csv", data.LOCATIONS_FIELDS, [
        {"location_id": loc["id"], "name": loc.get("name", ""), "timezone": loc.get("timezone", ""),
         "role": roles.get(str(loc["id"]), "store")}
        for loc in sorted(locations, key=lambda loc: str(loc["id"]))])
    data.write_csv(out_dir / "catalog.csv", data.CATALOG_FIELDS, catalog)
    data.write_csv(out_dir / "sales.csv", data.SALES_FIELDS, sales)
    data.write_csv(out_dir / "stock.csv", data.STOCK_FIELDS, [
        {"location_id": location, "variation_id": variation, "on_hand": data.decimal_text(quantity)}
        for (variation, location), quantity in sorted(counts.items(), key=lambda kv: (kv[0][1], kv[0][0]))])
    data.write_csv(out_dir / "stock_history.csv", data.STOCK_HISTORY_FIELDS, history)

    written = ["locations.csv", "catalog.csv", "sales.csv", "stock.csv", "stock_history.csv"]
    if not (out_dir / "items.csv").exists():
        data.write_csv(out_dir / "items.csv", data.ITEMS_FIELDS, [
            {"variation_id": row["variation_id"], "sku": row["sku"], "name": _display_name(row),
             "vendor": row["square_vendor_name"], "unit_cost": row["square_unit_cost"], "case_pack": ""}
            for row in catalog])
        written.append("items.csv")
    if not (out_dir / "vendors.csv").exists():
        vendors = sorted({row["square_vendor_name"] for row in catalog if row["square_vendor_name"]},
                         key=str.casefold)
        data.write_csv(out_dir / "vendors.csv", data.VENDORS_FIELDS, [{"vendor": name} for name in vendors])
        written.append("vendors.csv")
    # Last, once everything else is written: what the next pull builds on. With
    # no catalog no changes were read, so the previous cache (if any) stays.
    if catalog:
        write_cache(out_dir, changes, {
            "version": CACHE_VERSION, "pulled_at": _stamp(now), "days": days,
            "location_ids": location_ids, "time_zones": time_zones, "changes_from": _stamp(changes_from)})
    return {"written": written, "locations": len(locations), "variations": len(catalog),
            "orders": len(seen_orders), "sales_rows": len(sales), "stock_rows": len(counts),
            "stock_history_rows": len(history), "notes": notes,
            "full": last is None, "full_reason": why_full if last is None else "",
            "orders_since": None if last is None else _local_day(order_start)}
