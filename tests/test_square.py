from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

import pytest

from square_order_forecast import square
from conftest import TOKEN

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)


def read(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def pull(fake, tmp_path, **kwargs):
    sleeps = []
    client = square.SquareClient(TOKEN, base_url=fake.base_url, sleep=sleeps.append)
    summary = square.pull(client, tmp_path, now=NOW, **kwargs)
    return summary, sleeps


def test_pull_writes_net_daily_units_by_local_date(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    assert read(tmp_path / "sales.csv") == [
        # o1 closed 06:30 UTC Nov 10 -> Nov 9 in Los Angeles; custom amount skipped.
        {"date": "2026-11-09", "location_id": "L1", "variation_id": "V1", "units": "2"},
        # o3 exchange in New York: the returned V1 reduces units, V2 is a sale.
        {"date": "2026-11-09", "location_id": "L2", "variation_id": "V1", "units": "-1"},
        {"date": "2026-11-09", "location_id": "L2", "variation_id": "V2", "units": "1"},
        # o2 closed 09:00 UTC Nov 10 -> Nov 10 in Los Angeles. o4 (today) is left out.
        {"date": "2026-11-10", "location_id": "L1", "variation_id": "V1", "units": "1"},
    ]


def test_pull_follows_every_cursor_and_resolves_categories(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    catalog = {row["variation_id"]: row for row in read(tmp_path / "catalog.csv")}
    assert catalog["V1"] == {
        "variation_id": "V1", "sku": "COF-1", "item_name": "House Beans", "variation_name": "1 lb",
        "category": "Coffee", "subcategory": "Whole Bean", "price": "16.00",
        "square_vendor_name": "Ridgeline Roasters", "square_unit_cost": "8.25",
        "gtin": "012345678905",
    }
    assert catalog["V2"]["gtin"] == ""
    assert (catalog["V2"]["category"], catalog["V2"]["subcategory"]) == ("Coffee", "")
    # Latest count wins across pages; non IN_STOCK states are ignored.
    assert read(tmp_path / "stock.csv") == [
        {"location_id": "L1", "variation_id": "V1", "on_hand": "7"},
        {"location_id": "L2", "variation_id": "V1", "on_hand": "4"},
        {"location_id": "L2", "variation_id": "V2", "on_hand": "-1"},
    ]
    cursors = [(r["path"], (r["body"] or {}).get("cursor")) for r in fake_square.requests]
    assert ("/v2/catalog/search", "cat-2") in cursors
    assert ("/v2/inventory/counts/batch-retrieve", "inv-2") in cursors
    assert ("/v2/orders/search", "ord-2") in cursors
    assert ("/v2/inventory/changes/batch-retrieve", "chg-2") in cursors
    assert read(tmp_path / "locations.csv")[1] == {
        "location_id": "L2", "name": "Soho", "timezone": "America/New_York", "role": "store"}


def test_requests_are_read_only_and_carry_version_and_token(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    for request in fake_square.requests:
        assert request["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert request["headers"]["Square-Version"] == square.SQUARE_VERSION
        assert request["path"] in {"/v2/locations", "/v2/catalog/search", "/v2/vendors/bulk-retrieve",
                                   "/v2/inventory/counts/batch-retrieve", "/v2/orders/search",
                                   "/v2/inventory/changes/batch-retrieve"}
    # Changes are read in weekly slices, several at once, so look at all of them.
    slices = [r["body"] for r in fake_square.requests
              if r["path"] == "/v2/inventory/changes/batch-retrieve" and "cursor" not in r["body"]]
    for changes in slices:
        assert changes["types"] == ["PHYSICAL_COUNT", "ADJUSTMENT"]
        assert changes["location_ids"] == ["L1", "L2"]
    assert min(changes["updated_after"] for changes in slices) == "2026-05-25T12:00:00Z"
    # The latest slice is open-ended, like a single read, so changes made during the pull are read.
    open_ended = [changes for changes in slices if "updated_before" not in changes]
    weekly = [changes for changes in slices if "updated_before" in changes]
    assert len(open_ended) == 2
    assert open_ended[0]["updated_after"] > max(changes["updated_after"] for changes in weekly)
    # Then one catch-up read from the pull's own start, the last thing before the counts.
    assert open_ended[1]["updated_after"] == "2026-11-12T11:59:59Z" and slices[-1] is open_ended[1]
    # Changes are read before counts, so every change walked back is inside the count:
    # every slice of changes, every page, finishes before the counts are read.
    paths = [r["path"] for r in fake_square.requests]
    last_change = max(i for i, path in enumerate(paths) if path == "/v2/inventory/changes/batch-retrieve")
    assert last_change < paths.index("/v2/inventory/counts/batch-retrieve")
    search = next(r["body"] for r in fake_square.requests if r["path"] == "/v2/orders/search")
    assert search["query"]["filter"]["state_filter"] == {"states": ["COMPLETED"]}
    assert set(search["query"]["filter"]["date_time_filter"]) == {"closed_at"}
    assert search["location_ids"] == ["L1", "L2"]


def test_a_change_made_while_pulling_is_caught_up_before_the_counts(fake_square, tmp_path):
    # A sale lands five minutes into the pull. The counts, read last, already
    # reflect it, so the changes must too or every earlier day is one short.
    late = {"type": "ADJUSTMENT", "adjustment": {
        "id": "late", "catalog_object_id": "V1", "location_id": "L1", "from_state": "IN_STOCK",
        "to_state": "SOLD", "quantity": "1", "occurred_at": "2026-11-12T12:05:00Z"}}
    pull(fake_square, tmp_path / "without")
    fake_square.changes = fake_square.changes + ([late],)
    pull(fake_square, tmp_path / "seen_by_a_week")
    # Now Square serves it only to a read that starts at the pull's start: the catch-up.
    serve = fake_square.handle

    def only_the_catch_up(method, path, headers, body):
        status, reply = serve(method, path, headers, body)
        if path == "/v2/inventory/changes/batch-retrieve" and body["updated_after"] != "2026-11-12T11:59:59Z":
            reply = {**reply, "changes": [c for c in reply["changes"] if c is not late]}
        return status, reply

    fake_square.handle = only_the_catch_up
    pull(fake_square, tmp_path / "caught_up")
    caught_up = (tmp_path / "caught_up" / "stock_history.csv").read_bytes()
    assert caught_up == (tmp_path / "seen_by_a_week" / "stock_history.csv").read_bytes()
    assert caught_up != (tmp_path / "without" / "stock_history.csv").read_bytes()


def test_429_is_retried(fake_square, tmp_path):
    pull(fake_square, tmp_path / "clean")
    clean = sum(r["path"] == "/v2/orders/search" for r in fake_square.requests)
    fake_square.requests.clear()
    fake_square.fail_orders_with_429 = 2
    summary, sleeps = pull(fake_square, tmp_path)
    assert summary["sales_rows"] == 4
    assert len(sleeps) == 2
    # Orders are read in weekly slices: exactly two more requests than a clean pull.
    assert sum(r["path"] == "/v2/orders/search" for r in fake_square.requests) == clean + 2


def test_error_after_retries_does_not_leak_the_token(fake_square, tmp_path):
    fake_square.fail_orders_with_429 = 99
    with pytest.raises(square.SquareError) as caught:
        pull(fake_square, tmp_path)
    assert "429" in str(caught.value) and TOKEN not in str(caught.value)
    assert TOKEN not in repr(square.SquareClient(TOKEN))


def test_token_never_written_to_disk(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert {f.relative_to(tmp_path).as_posix() for f in files} == {
        "locations.csv", "catalog.csv", "sales.csv", "stock.csv", "stock_history.csv", "items.csv",
        "vendors.csv", "pull_cache/stock_changes.jsonl", "pull_cache/state.json"}
    assert {path.name for path in tmp_path.iterdir() if path.is_dir()} == {"pull_cache"}
    for path in files:
        assert TOKEN not in path.read_text()


def test_starter_templates_prefill_from_square(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    assert read(tmp_path / "items.csv") == [
        {"variation_id": "V1", "sku": "COF-1", "name": "House Beans - 1 lb",
         "vendor": "Ridgeline Roasters", "unit_cost": "8.25", "case_pack": ""},
        {"variation_id": "V2", "sku": "OAT-1", "name": "Oat Milk", "vendor": "", "unit_cost": "", "case_pack": ""},
    ]
    assert read(tmp_path / "vendors.csv") == [
        {"vendor": "Ridgeline Roasters", "minimum": "", "minimum_unit": "",
         "lead_time_days": "", "order_every_days": ""}]


def test_missing_vendor_scope_leaves_names_blank(fake_square, tmp_path):
    fake_square.vendor_status = 403
    summary, _ = pull(fake_square, tmp_path)
    assert any("VENDOR_READ" in note for note in summary["notes"])
    assert {row["square_vendor_name"] for row in read(tmp_path / "catalog.csv")} == {""}
    assert read(tmp_path / "vendors.csv") == []


@pytest.mark.parametrize("path, permission", [
    ("/v2/locations", "MERCHANT_PROFILE_READ"),
    ("/v2/catalog/search", "ITEMS_READ"),
    ("/v2/inventory/counts/batch-retrieve", "INVENTORY_READ"),
    ("/v2/inventory/changes/batch-retrieve", "INVENTORY_READ"),
    ("/v2/orders/search", "ORDERS_READ"),
])
def test_a_refused_read_names_the_missing_permission(fake_square, tmp_path, path, permission):
    fake_square.refuse[path] = 403
    with pytest.raises(square.SquareError) as caught:
        pull(fake_square, tmp_path)
    assert permission in str(caught.value) and TOKEN not in str(caught.value)
    assert not list(tmp_path.rglob("*.csv"))


def test_a_rejected_token_says_so(fake_square, tmp_path):
    fake_square.refuse["/v2/locations"] = 401
    with pytest.raises(square.SquareError) as caught:
        pull(fake_square, tmp_path)
    assert "did not accept the token" in str(caught.value) and TOKEN not in str(caught.value)


def test_every_square_call_has_a_documented_permission(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    called = {r["path"] for r in fake_square.requests}
    assert called == set(square.PERMISSIONS)
    doc = (Path(__file__).parents[1] / "docs" / "square-setup.md").read_text(encoding="utf-8")
    for permission in set(square.PERMISSIONS.values()):
        assert permission in doc


def test_category_levels_walks_to_the_root():
    categories = {
        "a": {"category_data": {"name": "Food"}},
        "b": {"category_data": {"name": "Cheese", "parent_category": {"id": "a"}}},
        "c": {"category_data": {"name": "Soft", "parent_category": {"id": "b"}}},
    }
    assert square.category_levels(categories, "c") == ("Food", "Cheese")
    assert square.category_levels(categories, "a") == ("Food", "")
    assert square.category_levels(categories, "missing") == ("", "")


def history_of(path, variation, location):
    return {r["date"]: r["on_hand"] for r in read(path / "stock_history.csv")
            if r["variation_id"] == variation and r["location_id"] == location}


def test_stock_history_replays_changes_back_from_the_current_count(fake_square, tmp_path):
    summary, _ = pull(fake_square, tmp_path)
    mission = history_of(tmp_path, "V1", "L1")
    # Window: 169 local days ending yesterday (Nov 11), one before the sales window.
    assert len(mission) == 169 and min(mission) == "2026-05-27" and max(mission) == "2026-11-11"
    assert {day: mission[day] for day in sorted(mission)[-6:]} == {
        "2026-11-06": "6",
        "2026-11-07": "6",
        "2026-11-08": "12",  # the receipt of 6 landed on Nov 8
        "2026-11-09": "10",  # sold 2 at 22:30 Nov 9 local (Nov 10 in UTC)
        "2026-11-10": "10",  # no change: carried
        "2026-11-11": "7",   # 3 transferred to Soho
    }
    assert mission["2026-05-27"] == "6"


def test_stock_history_transfer_lands_and_physical_count_cuts_off(fake_square, tmp_path):
    summary, _ = pull(fake_square, tmp_path)
    soho = history_of(tmp_path, "V1", "L2")
    # The count at 10:00 Nov 5 in New York: Nov 5's close is known, Nov 4's is not.
    assert soho == {"2026-11-05": "1", "2026-11-06": "1", "2026-11-07": "1", "2026-11-08": "1",
                    "2026-11-09": "1", "2026-11-10": "1", "2026-11-11": "4"}
    assert any("physical count" in note for note in summary["notes"])
    # A count with no changes is carried for the whole window; waste outside IN_STOCK is ignored.
    assert set(history_of(tmp_path, "V2", "L2").values()) == {"-1"}
    assert history_of(tmp_path, "V2", "L1") == {}  # only a WASTE count: not tracked in stock


def test_stock_history_skips_the_warehouse_and_pull_keeps_roles(fake_square, tmp_path):
    (tmp_path / "locations.csv").write_text("location_id,name,timezone,role\nL2,Soho,,warehouse\n")
    pull(fake_square, tmp_path)
    assert {r["location_id"] for r in read(tmp_path / "stock_history.csv")} == {"L1"}
    roles = {r["location_id"]: r["role"] for r in read(tmp_path / "locations.csv")}
    assert roles == {"L1": "store", "L2": "warehouse"}
    # The transfer out of Mission still walks back at Mission.
    assert history_of(tmp_path, "V1", "L1")["2026-11-10"] == "10"


def test_count_linked_to_a_difference_adjustment_is_walked_through():
    # Thrive writes a correction into Square as an adjustment carrying the
    # difference plus a physical count restating the total, linked by
    # physical_count_id. The adjustment says what changed, so history continues.
    from datetime import date
    from decimal import Decimal
    from zoneinfo import ZoneInfo
    from square_order_forecast.square import stock_history
    changes = [
        {"type": "ADJUSTMENT", "adjustment": {
            "id": "a9", "catalog_object_id": "V1", "location_id": "L1", "from_state": "IN_STOCK",
            "to_state": "WASTE", "quantity": "2", "physical_count_id": "p9",
            "occurred_at": "2026-11-05T20:00:00Z"}},
        {"type": "PHYSICAL_COUNT", "physical_count": {
            "id": "p9", "catalog_object_id": "V1", "location_id": "L1", "state": "IN_STOCK",
            "quantity": "5", "occurred_at": "2026-11-05T20:00:00Z"}},
        {"type": "PHYSICAL_COUNT", "physical_count": {   # a count on its own still cuts off
            "id": "p8", "catalog_object_id": "V2", "location_id": "L1", "state": "IN_STOCK",
            "quantity": "3", "occurred_at": "2026-11-05T20:00:00Z"}},
    ]
    counts = {("V1", "L1"): Decimal(5), ("V2", "L1"): Decimal(3)}
    rows, cut_off = stock_history(changes, counts, {"L1": ZoneInfo("America/Los_Angeles")},
                                  {"L1": date(2026, 11, 3)}, {"L1": date(2026, 11, 6)})
    v1 = {r["date"]: r["on_hand"] for r in rows if r["variation_id"] == "V1"}
    assert v1 == {"2026-11-03": "7", "2026-11-04": "7", "2026-11-05": "5", "2026-11-06": "5"}
    assert cut_off == {("V2", "L1")}
    assert {r["date"] for r in rows if r["variation_id"] == "V2"} == {"2026-11-05", "2026-11-06"}


def test_a_change_served_twice_is_walked_back_once(fake_square, tmp_path):
    fake_square.changes = [page + page[:1] for page in fake_square.changes]  # repeat one per page
    pull(fake_square, tmp_path)
    assert history_of(tmp_path, "V1", "L1")["2026-11-07"] == "6"


def test_a_move_between_locations_is_read_at_each_end():
    # Square-Version 2026-07-15 retired TRANSFER: a move is an adjustment whose
    # from_location_id and to_location_id differ.
    from datetime import date
    from decimal import Decimal
    from zoneinfo import ZoneInfo
    from square_order_forecast.square import stock_history
    zone = ZoneInfo("America/Los_Angeles")
    changes = [{"type": "ADJUSTMENT", "adjustment": {
        "id": "m1", "catalog_object_id": "V1", "location_id": "WH", "from_location_id": "WH",
        "to_location_id": "L1", "from_state": "IN_STOCK", "to_state": "IN_STOCK",
        "quantity": "4", "occurred_at": "2026-11-05T20:00:00Z"}}]
    counts = {("V1", "WH"): Decimal(6), ("V1", "L1"): Decimal(5)}
    rows, _ = stock_history(changes, counts, {"WH": zone, "L1": zone},
                            {"WH": date(2026, 11, 4), "L1": date(2026, 11, 4)},
                            {"WH": date(2026, 11, 5), "L1": date(2026, 11, 5)})
    got = {(r["location_id"], r["date"]): r["on_hand"] for r in rows}
    assert got == {("WH", "2026-11-04"): "10", ("WH", "2026-11-05"): "6",
                   ("L1", "2026-11-04"): "1", ("L1", "2026-11-05"): "5"}


# ------------------------------------------------- slices, workers, progress


def _stamp(moment):
    return moment.isoformat().replace("+00:00", "Z")


def _busy_shop(fake):
    """Changes and orders spread over the whole window, a few on slice edges."""
    from datetime import timedelta
    changes, orders = [], []
    for n in range(0, 172, 2):
        when = NOW - timedelta(days=n, hours=n % 5)
        changes.append({"type": "ADJUSTMENT", "adjustment": {
            "id": f"s{n}", "catalog_object_id": "V1", "location_id": "L1", "from_state": "IN_STOCK",
            "to_state": "SOLD", "quantity": "1", "occurred_at": _stamp(when)}})
        changes.append({"type": "ADJUSTMENT", "adjustment": {
            "id": f"r{n}", "catalog_object_id": "V2", "location_id": "L2", "from_state": "NONE",
            "to_state": "IN_STOCK", "quantity": str(n % 3 + 1), "occurred_at": _stamp(when - timedelta(hours=1))}})
        orders.append({"id": f"b{n}", "location_id": "L1" if n % 4 else "L2", "state": "COMPLETED",
                       "closed_at": _stamp(when), "line_items": [
                           {"catalog_object_id": "V1", "quantity": "1"},
                           {"catalog_object_id": "V2", "quantity": str(n % 4 + 1)}]})
    for week in range(1, 25):  # exactly on each slice edge, and a second before it
        changes_edge = NOW - timedelta(days=171) + timedelta(days=7 * week)
        orders_edge = NOW - timedelta(days=170) + timedelta(days=7 * week)
        for tag, shift in (("e", 0), ("f", 1)):
            changes.append({"type": "ADJUSTMENT", "adjustment": {
                "id": f"{tag}{week}", "catalog_object_id": "V1", "location_id": "L1", "from_state": "NONE",
                "to_state": "IN_STOCK", "quantity": "2",
                "occurred_at": _stamp(changes_edge - timedelta(seconds=shift))}})
            orders.append({"id": f"{tag}{week}", "location_id": "L1", "state": "COMPLETED",
                           "closed_at": _stamp(orders_edge - timedelta(seconds=shift)),
                           "line_items": [{"catalog_object_id": "V1", "quantity": "1"}]})
    fake.changes = [changes[::2], changes[1::2]]
    fake.orders = orders


@pytest.mark.parametrize("bounds", [(False, False), (True, True), (True, False), (False, True)])
def test_csvs_are_the_same_for_any_number_of_workers(fake_square, tmp_path, bounds):
    from datetime import timedelta
    _busy_shop(fake_square)
    fake_square.bounds = bounds
    one, _ = pull(fake_square, tmp_path / "one", workers=1)
    six, _ = pull(fake_square, tmp_path / "six", workers=6)
    assert one == six
    names = sorted(path.relative_to(tmp_path / "one").as_posix()
                   for path in (tmp_path / "one").rglob("*") if path.is_file())
    assert names == sorted(path.relative_to(tmp_path / "six").as_posix()
                           for path in (tmp_path / "six").rglob("*") if path.is_file())
    assert "pull_cache/stock_changes.jsonl" in names  # the cache too, so a later pull matches
    for name in names:
        assert (tmp_path / "one" / name).read_bytes() == (tmp_path / "six" / name).read_bytes(), name
    # The data really spans many slices, and every order was counted once.
    assert len({row["date"] for row in read(tmp_path / "one" / "sales.csv")}) > 50
    # Orders exactly on the window's outer ends depend on Square's bounds, as before slicing.
    start, inside = _stamp(NOW - timedelta(days=170)), _stamp(NOW)
    strictly_inside = sum(start < order["closed_at"] < inside for order in fake_square.orders)
    assert strictly_inside <= one["orders"] <= strictly_inside + 2
    slices = {r["body"]["updated_after"] for r in fake_square.requests
              if r["path"] == "/v2/inventory/changes/batch-retrieve"}
    assert len(slices) == 25 + 1  # 25 weeks, then the catch-up from the pull's start


@pytest.mark.parametrize("bounds", [(False, False), (True, True), (True, False), (False, True)])
def test_a_change_and_an_order_on_a_slice_edge_count_once(fake_square, tmp_path, bounds):
    # Square does not say whether its time bounds are inclusive; whichever they
    # are, something exactly on a slice edge (or a second before it, where the
    # slices overlap) must be read and counted exactly once.
    fake_square.bounds = bounds
    first, second = fake_square.changes
    # Changes start 2026-05-25T12:00Z; the 25th weekly slice starts on 2026-11-09T12:00Z.
    first.append({"type": "ADJUSTMENT", "adjustment": {
        "id": "edge", "catalog_object_id": "V1", "location_id": "L1", "from_state": "NONE",
        "to_state": "IN_STOCK", "quantity": "10", "occurred_at": "2026-11-09T12:00:00Z"}})
    second.append({"type": "ADJUSTMENT", "adjustment": {
        "id": "edge-1s", "catalog_object_id": "V1", "location_id": "L1", "from_state": "NONE",
        "to_state": "IN_STOCK", "quantity": "1", "occurred_at": "2026-11-09T11:59:59Z"}})
    # Orders start 2026-05-26T12:00Z; the 25th weekly slice starts on 2026-11-10T12:00Z.
    fake_square.orders += [
        {"id": "edge", "location_id": "L1", "state": "COMPLETED", "closed_at": "2026-11-10T12:00:00Z",
         "line_items": [{"catalog_object_id": "V2", "quantity": "3"}]},
        {"id": "edge-1s", "location_id": "L1", "state": "COMPLETED", "closed_at": "2026-11-10T11:59:59Z",
         "line_items": [{"catalog_object_id": "V2", "quantity": "4"}]},
    ]
    summary, _ = pull(fake_square, tmp_path)
    mission = history_of(tmp_path, "V1", "L1")
    # Both receipts landed on Nov 9 (local): without them Nov 8 would close at 12, as it does today.
    assert (mission["2026-11-08"], mission["2026-11-09"]) == ("1", "10")
    sales = {(r["date"], r["location_id"], r["variation_id"]): r["units"] for r in read(tmp_path / "sales.csv")}
    assert sales[("2026-11-10", "L1", "V2")] == "7"
    assert summary["orders"] == 6


def test_progress_reports_every_phase_without_the_token(fake_square, tmp_path, monkeypatch):
    monkeypatch.setattr(square, "PROGRESS_SECONDS", 0.0)
    messages = []
    pull(fake_square, tmp_path, workers=1, progress=messages.append)
    text = "\n".join(messages)
    for phase in ("locations and the item catalog", "stock changes for the last 171 days (25 weeks",
                  "current stock counts", "completed orders for the last 170 days (25 weeks",
                  "Writing files"):
        assert phase in text, phase
    assert any(m.startswith("  stock changes: ") and "of 25 weeks done" in m for m in messages)
    assert any(m.startswith("  orders: ") and "of 25 weeks done" in m for m in messages)
    assert "  stock changes: 5 read, all 25 weeks done" in messages
    assert TOKEN not in text and "Bearer" not in text and "Authorization" not in text


def test_pull_refuses_a_worker_count_out_of_range(fake_square, tmp_path):
    for workers in (0, 17):
        with pytest.raises(ValueError):
            pull(fake_square, tmp_path, workers=workers)
    assert fake_square.requests == []


def test_a_failed_slice_stops_the_pull(fake_square, tmp_path):
    fake_square.refuse["/v2/orders/search"] = 403
    with pytest.raises(square.SquareError):
        pull(fake_square, tmp_path, workers=2)
    # The first refusal ends it: the remaining weeks are not read.
    assert sum(r["path"] == "/v2/orders/search" for r in fake_square.requests) < 25


def _client_with(replies):
    """A client whose transport plays back (status, headers) replies, then succeeds."""
    calls, sleeps = [], []

    def transport(method, url, headers, body, timeout):
        calls.append(url)
        if len(calls) <= len(replies):
            status, reply_headers = replies[len(calls) - 1]
            return status, reply_headers, b'{"errors": [{"code": "X", "detail": "no"}]}'
        return 200, {}, b'{"locations": []}'

    client = square.SquareClient(TOKEN, transport=transport, sleep=sleeps.append)
    return client, calls, sleeps


def test_a_429_is_retried_up_to_eight_tries_with_backoff_capped_at_30_seconds():
    client, calls, sleeps = _client_with([(429, {})] * 7)
    assert client.request("GET", "/v2/locations") == {"locations": []}
    assert len(calls) == 8 and sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]

    client, calls, sleeps = _client_with([(429, {})] * 8)
    with pytest.raises(square.SquareError) as caught:
        client.request("GET", "/v2/locations")
    assert "429" in str(caught.value) and TOKEN not in str(caught.value)
    assert len(calls) == 8 and len(sleeps) == 7


def test_retry_after_is_honoured_and_other_4xx_fail_at_once():
    client, calls, sleeps = _client_with([(429, {"Retry-After": "45"}), (503, {})])
    client.request("GET", "/v2/locations")
    assert sleeps == [45.0, 2.0]
    client, calls, sleeps = _client_with([(400, {})])
    with pytest.raises(square.SquareError):
        client.request("GET", "/v2/locations")
    assert len(calls) == 1 and sleeps == []


def test_client_accepts_only_square_hosts():
    for url in square.SQUARE_HOSTS:
        assert square.SquareClient(TOKEN, base_url=url).base_url == url
    with pytest.raises(square.SquareError, match="production or sandbox"):
        square.SquareClient(TOKEN, base_url="https://example.org")


@pytest.mark.parametrize("raw", [b"", b"invalid response", b"[]"])
def test_unreadable_response_cannot_be_used_as_zero_data(raw):
    client = square.SquareClient(TOKEN, transport=lambda *args: (200, {}, raw))
    with pytest.raises(square.SquareError, match="unreadable"):
        client.locations()


def test_different_shop_cannot_overwrite_existing_pull(fake_square, tmp_path):
    locations = tmp_path / "locations.csv"
    locations.write_text("location_id,role\nOLD,store\n")
    before = locations.read_bytes()
    with pytest.raises(square.SquareError, match="empty --out"):
        pull(fake_square, tmp_path, full=True)
    assert locations.read_bytes() == before and list(tmp_path.iterdir()) == [locations]


def test_repeat_pull_ignores_a_newly_closed_store(fake_square, tmp_path):
    pull(fake_square, tmp_path)
    original = fake_square.handle

    def handle(method, path, headers, body):
        status, payload = original(method, path, headers, body)
        if path == "/v2/locations":
            payload["locations"][1]["status"] = "INACTIVE"
        return status, payload

    fake_square.handle = handle
    pull(fake_square, tmp_path)
    roles = {row["location_id"]: row["role"] for row in read(tmp_path / "locations.csv")}
    assert roles == {"L1": "store", "L2": "ignore"}
