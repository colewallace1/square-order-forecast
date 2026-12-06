"""A fake Square API on a local http.server, so tests never touch the network."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

TOKEN = "sq-test-SECRET-token-7731"

CATEGORIES = [
    {"type": "CATEGORY", "id": "C_ROOT", "category_data": {"name": "Coffee"}},
    {"type": "CATEGORY", "id": "C_SUB",
     "category_data": {"name": "Whole Bean", "parent_category": {"id": "C_ROOT"}}},
]
ITEM_1 = {"type": "ITEM", "id": "I1", "item_data": {
    "name": "House Beans", "reporting_category": {"id": "C_SUB"},
    "variations": [{"type": "ITEM_VARIATION", "id": "V1", "item_variation_data": {
        "name": "1 lb", "sku": "COF-1", "upc": "012345678905", "price_money": {"amount": 1600, "currency": "USD"},
        "vendor_information": [{"vendor_id": "VEN1", "unit_cost_money": {"amount": 825, "currency": "USD"}}],
    }}]}}
ITEM_2 = {"type": "ITEM", "id": "I2", "item_data": {
    "name": "Oat Milk", "categories": [{"id": "C_ROOT"}],
    "variations": [{"type": "ITEM_VARIATION", "id": "V2", "item_variation_data": {
        "name": "Regular", "sku": "OAT-1", "price_money": {"amount": 550, "currency": "USD"}}}]}}


def default_orders():
    return [
        # 06:30 UTC on Nov 10 is 22:30 on Nov 9 in Los Angeles.
        {"id": "o1", "location_id": "L1", "state": "COMPLETED", "closed_at": "2026-11-10T06:30:00Z",
         "line_items": [
             {"catalog_object_id": "V1", "quantity": "2", "item_type": "ITEM"},
             {"name": "Custom", "quantity": "1", "item_type": "CUSTOM_AMOUNT"},
         ]},
        # 09:00 UTC on Nov 10 is 01:00 on Nov 10 in Los Angeles.
        {"id": "o2", "location_id": "L1", "state": "COMPLETED", "closed_at": "2026-11-10T09:00:00Z",
         "line_items": [{"catalog_object_id": "V1", "quantity": "1"}]},
        # An exchange at the New York store: one V1 back, one V2 out.
        # 03:00 UTC on Nov 10 is 22:00 on Nov 9 in New York.
        {"id": "o3", "location_id": "L2", "state": "COMPLETED", "closed_at": "2026-11-10T03:00:00Z",
         "line_items": [{"catalog_object_id": "V2", "quantity": "1"}],
         "returns": [{"source_order_id": "o0", "return_line_items": [
             {"catalog_object_id": "V1", "quantity": "1"}]}]},
        # Today (local) is partial and is left out.
        {"id": "o4", "location_id": "L1", "state": "COMPLETED", "closed_at": "2026-11-12T11:00:00Z",
         "line_items": [{"catalog_object_id": "V1", "quantity": "5"}]},
    ]


def default_changes():
    return [
        # Sale at Mission: 06:30 UTC on Nov 10 is 22:30 on Nov 9 in Los Angeles.
        {"type": "ADJUSTMENT", "adjustment": {
            "id": "a1", "catalog_object_id": "V1", "location_id": "L1", "from_state": "IN_STOCK",
            "to_state": "SOLD", "quantity": "2", "occurred_at": "2026-11-10T06:30:00Z"}},
        # Receipt at Mission on Nov 8.
        {"type": "ADJUSTMENT", "adjustment": {
            "id": "a2", "catalog_object_id": "V1", "location_id": "L1", "from_state": "NONE",
            "to_state": "IN_STOCK", "quantity": "6", "occurred_at": "2026-11-08T18:00:00Z"}},
        # Waste that never touched IN_STOCK changes nothing.
        {"type": "ADJUSTMENT", "adjustment": {
            "id": "a3", "catalog_object_id": "V2", "location_id": "L2", "from_state": "NONE",
            "to_state": "WASTE", "quantity": "4", "occurred_at": "2026-11-09T18:00:00Z"}},
    ], [
        # Mission sends three to Soho on Nov 11.
        {"type": "TRANSFER", "transfer": {
            "id": "t1", "catalog_object_id": "V1", "state": "IN_STOCK", "from_location_id": "L1",
            "to_location_id": "L2", "quantity": "3", "occurred_at": "2026-11-11T17:00:00Z"}},
        # Soho counted V1 on Nov 5 (10:00 New York): nothing before it is known.
        {"type": "PHYSICAL_COUNT", "physical_count": {
            "id": "p1", "catalog_object_id": "V1", "location_id": "L2", "state": "IN_STOCK",
            "quantity": "1", "occurred_at": "2026-11-05T15:00:00Z"}},
    ]


PAGE_SIZE = 2  # small, so a few changes or orders already take more than one page


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FakeSquare:
    """Serves the Square reads `pull` makes.

    Stock changes are filtered by `updated_after`/`updated_before` (on the
    change's `updated_at`, else `created_at`, else `occurred_at`) and orders by
    the `closed_at` `start_at`/`end_at` window and `location_ids`; the matches
    are then served PAGE_SIZE at a time with cursors (`chg-2`, `ord-2`, ...).

    Square does not document whether those time bounds are inclusive, so
    `bounds` sets it: (start is inclusive, end is inclusive). The default,
    both exclusive, is the case where a gap between slices would lose
    something; tests on slice boundaries try every combination.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()  # the HTTP server answers several requests at once
        self.bounds = (False, False)
        self.requests: list[dict] = []
        self.fail_orders_with_429 = 0
        self.vendor_status = 200
        self.refuse: dict[str, int] = {}  # path -> HTTP status, as if the token may not read it
        self.orders = default_orders()
        self.changes = default_changes()  # pages, as served before any filtering

    def _within(self, stamp: str, start: str | None, end: str | None) -> bool:
        moment = _time(stamp)
        start_inclusive, end_inclusive = self.bounds
        if start is not None and not (moment >= _time(start) if start_inclusive else moment > _time(start)):
            return False
        if end is not None and not (moment <= _time(end) if end_inclusive else moment < _time(end)):
            return False
        return True

    @staticmethod
    def _page(found: list, cursor: str | None, key: str, prefix: str) -> dict:
        page = int(cursor.rsplit("-", 1)[1]) if cursor else 1
        reply = {key: found[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]}
        if len(found) > page * PAGE_SIZE:
            reply["cursor"] = f"{prefix}-{page + 1}"
        return reply

    def handle(self, method: str, path: str, headers: dict, body: dict | None):
        self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
        cursor = (body or {}).get("cursor")
        if path in self.refuse:
            code = "INSUFFICIENT_SCOPES" if self.refuse[path] == 403 else "UNAUTHORIZED"
            return self.refuse[path], {"errors": [{"code": code, "detail": "refused"}]}
        if path == "/v2/locations":
            return 200, {"locations": [
                {"id": "L1", "name": "Mission", "timezone": "America/Los_Angeles", "status": "ACTIVE"},
                {"id": "L2", "name": "Soho", "timezone": "America/New_York", "status": "ACTIVE"},
            ]}
        if path == "/v2/catalog/search":
            if cursor is None:
                return 200, {"objects": CATEGORIES + [ITEM_1], "cursor": "cat-2"}
            return 200, {"objects": [ITEM_2]}
        if path == "/v2/vendors/bulk-retrieve":
            if self.vendor_status != 200:
                return self.vendor_status, {"errors": [{"code": "INSUFFICIENT_SCOPES", "detail": "no"}]}
            return 200, {"responses": {"VEN1": {"vendor": {"id": "VEN1", "name": "Ridgeline Roasters"}}}}
        if path == "/v2/inventory/counts/batch-retrieve":
            if cursor is None:
                return 200, {"counts": [
                    {"catalog_object_id": "V1", "location_id": "L1", "state": "IN_STOCK",
                     "quantity": "5", "calculated_at": "2026-11-01T00:00:00Z"}], "cursor": "inv-2"}
            return 200, {"counts": [
                {"catalog_object_id": "V1", "location_id": "L1", "state": "IN_STOCK",
                 "quantity": "7", "calculated_at": "2026-11-11T00:00:00Z"},
                {"catalog_object_id": "V2", "location_id": "L2", "state": "IN_STOCK",
                 "quantity": "-1", "calculated_at": "2026-11-11T00:00:00Z"},
                {"catalog_object_id": "V1", "location_id": "L2", "state": "IN_STOCK",
                 "quantity": "4", "calculated_at": "2026-11-11T18:00:00Z"},
                {"catalog_object_id": "V2", "location_id": "L1", "state": "WASTE", "quantity": "3"}]}
        if path == "/v2/inventory/changes/batch-retrieve":
            def stamp(change):
                inner = next(v for k, v in change.items() if k != "type")
                return inner.get("updated_at") or inner.get("created_at") or inner["occurred_at"]
            found = [change for page in self.changes for change in page
                     if self._within(stamp(change), body.get("updated_after"), body.get("updated_before"))]
            return 200, self._page(found, cursor, "changes", "chg")
        if path == "/v2/orders/search":
            with self.lock:
                refuse = self.fail_orders_with_429 > 0
                self.fail_orders_with_429 -= refuse
            if refuse:
                return 429, {"errors": [{"code": "RATE_LIMITED", "detail": "slow down"}]}
            window = body["query"]["filter"]["date_time_filter"]["closed_at"]
            found = [order for order in self.orders if order["location_id"] in body["location_ids"]
                     and self._within(order["closed_at"], window.get("start_at"), window.get("end_at"))]
            return 200, self._page(found, cursor, "orders", "ord")
        return 404, {"errors": [{"code": "NOT_FOUND", "detail": path}]}


@pytest.fixture
def fake_square(monkeypatch):
    fake = FakeSquare()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            status, payload = fake.handle(self.command, self.path, dict(self.headers), body)
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if status == 429:
                self.send_header("Retry-After", "0")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _serve

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        # pull reads several slices at once; the default backlog of 5 makes
        # macOS reset connections, which the client would retry (and sleep for).
        request_queue_size = 64
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    from square_order_forecast import square
    monkeypatch.setattr(square, "SQUARE_HOSTS", (*square.SQUARE_HOSTS, fake.base_url))
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
