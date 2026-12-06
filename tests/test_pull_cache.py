"""A repeat pull reads only what is new, and writes what a full pull would."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest

from square_order_forecast import cli, square
from conftest import TOKEN
from test_square import NOW, _busy_shop, _stamp, history_of, read

T1 = NOW                       # the first pull
T2 = NOW + timedelta(days=7)   # a week later
BOUNDS = [(False, False), (True, True), (True, False), (False, True)]
PULL_FILES = ("locations.csv", "catalog.csv", "sales.csv", "stock.csv", "stock_history.csv",
              "items.csv", "vendors.csv")


def run(fake, folder, now, messages=None, **kwargs):
    client = square.SquareClient(TOKEN, base_url=fake.base_url, sleep=lambda seconds: None)
    return square.pull(client, folder, now=now,
                       progress=messages.append if messages is not None else None, **kwargs)


def _adjustment(key, variation, location, from_state, to_state, quantity, occurred, created=None):
    body = {"id": key, "catalog_object_id": variation, "location_id": location, "from_state": from_state,
            "to_state": to_state, "quantity": quantity, "occurred_at": _stamp(occurred)}
    if created is not None:
        body["created_at"] = _stamp(created)
    return {"type": "ADJUSTMENT", "adjustment": body}


def _order(key, location, closed, lines):
    return {"id": key, "location_id": location, "state": "COMPLETED", "closed_at": _stamp(closed),
            "line_items": [{"catalog_object_id": v, "quantity": q} for v, q in lines]}


def _a_week_passes(fake):
    """What Square holds a week after T1 that it did not serve to the pull at T1."""
    changes, orders = [], []
    for n in range(7):  # (a) ordinary sales, receipts and orders
        when = T1 + timedelta(days=n, hours=3)
        changes.append(_adjustment(f"w-sale{n}", "V1", "L1", "IN_STOCK", "SOLD", "1", when))
        changes.append(_adjustment(f"w-recv{n}", "V2", "L2", "NONE", "IN_STOCK", "4", when + timedelta(hours=2)))
        orders.append(_order(f"w{n}", "L1" if n % 2 else "L2", when, [("V1", "1"), ("V2", str(n + 1))]))
    # (b) happened two days before T1, recorded in Square only after it
    changes.append(_adjustment("late", "V1", "L1", "IN_STOCK", "SOLD", "2",
                               T1 - timedelta(days=2), created=T1 + timedelta(days=1)))
    # (c) an offline sale closed two days before T1 that reached Square after it
    orders.append(_order("offline", "L2", T1 - timedelta(days=2), [("V2", "5")]))
    # ...and one on Nov 6 in Los Angeles, the first day the repeat pull's orders read covers whole
    orders.append(_order("offline-6", "L1", T1 - timedelta(hours=136), [("V2", "3")]))
    # (d) a physical count on its own, after T1
    changes.append({"type": "PHYSICAL_COUNT", "physical_count": {
        "id": "count-d", "catalog_object_id": "V2", "location_id": "L1", "state": "IN_STOCK",
        "quantity": "6", "occurred_at": _stamp(T1 + timedelta(days=3)),
        "created_at": _stamp(T1 + timedelta(days=3))}})
    # (e) recorded while the first pull ran, so only reads after T1 see it
    changes.append(_adjustment("during", "V1", "L1", "IN_STOCK", "SOLD", "1",
                               T1 - timedelta(hours=1), created=T1 + timedelta(minutes=2)))
    first, second = fake.changes
    fake.changes = [first + changes[::2], second + changes[1::2]]
    fake.orders = fake.orders + orders


def _roles(folder, l2_role):
    folder.mkdir(parents=True, exist_ok=True)
    text = f"location_id,name,timezone,role\nL1,Mission,,store\nL2,Soho,,{l2_role}\n"
    (folder / "locations.csv").write_text(text)


def _requests(fake, path):
    return [r["body"] for r in fake.requests if r["path"] == path and "cursor" not in (r["body"] or {})]


def _same_files(left, right):
    assert sorted(p.name for p in left.glob("*.csv")) == sorted(PULL_FILES)
    assert sorted(p.name for p in right.glob("*.csv")) == sorted(PULL_FILES)
    for name in PULL_FILES:
        assert (left / name).read_bytes() == (right / name).read_bytes(), name


@pytest.mark.parametrize("bounds", BOUNDS)
def test_a_repeat_pull_writes_what_a_full_pull_writes(fake_square, tmp_path, bounds):
    fake_square.bounds = bounds
    _busy_shop(fake_square)
    # Read at T1 but recorded before a full read at T2 starts: the repeat pull must drop it.
    fake_square.changes[0].append(_adjustment("expires", "V9", "L1", "NONE", "IN_STOCK", "2",
                                              T1 - timedelta(days=168)))
    # Sold early on Nov 5 (local), the day the repeat pull's orders read starts partway
    # through (at 12:00 UTC): that day must come whole from the stored sales.csv.
    fake_square.orders += [_order("early-5", "L1", T1 - timedelta(days=7, hours=2), [("V2", "2")]),
                           _order("early-5b", "L2", T1 - timedelta(days=7, hours=1), [("V1", "2")])]
    repeat, fresh = tmp_path / "repeat", tmp_path / "fresh"
    _roles(repeat, "warehouse")            # (f) Soho is a warehouse at the first pull...
    first = run(fake_square, repeat, T1)
    assert first["full"] and first["orders_since"] is None
    t1_sales = (repeat / "sales.csv").read_bytes()
    (tmp_path / "t1.csv").write_bytes(t1_sales)
    assert "V1" not in {r["variation_id"] for r in read(repeat / "stock_history.csv") if r["location_id"] == "L2"}
    assert history_of(repeat, "V9", "L1")

    _a_week_passes(fake_square)
    _roles(repeat, "store")                # ...and a store by the second
    _roles(fresh, "store")
    fake_square.requests.clear()
    messages = []
    incremental = run(fake_square, repeat, T2, messages)
    incremental_changes = _requests(fake_square, "/v2/inventory/changes/batch-retrieve")
    incremental_orders = _requests(fake_square, "/v2/orders/search")
    fake_square.requests.clear()
    full = run(fake_square, fresh, T2)

    assert not incremental["full"] and full["full"]
    assert any(m.startswith("Reading what changed since your last pull") for m in messages)
    _same_files(repeat, fresh)
    assert incremental["sales_rows"] == full["sales_rows"]
    assert incremental["stock_history_rows"] == full["stock_history_rows"]
    # Only the overlap before T1 and the week since were asked for.
    assert min(body["updated_after"] for body in incremental_changes) == _stamp(T1 - timedelta(days=3))
    assert min(body["query"]["filter"]["date_time_filter"]["closed_at"]["start_at"]
               for body in incremental_orders) == _stamp(T1 - timedelta(days=7))
    assert incremental["orders"] < full["orders"]

    # The week's events really reached the files.
    assert (repeat / "sales.csv").read_bytes() != t1_sales
    sales = {(r["date"], r["location_id"], r["variation_id"]): r["units"] for r in read(repeat / "sales.csv")}
    assert sales[("2026-11-10", "L2", "V2")] == "5"                # (c) the offline sale
    at_t1 = {(r["date"], r["location_id"], r["variation_id"]): r["units"] for r in read(fresh / ".." / "t1.csv")}
    assert int(sales[("2026-11-06", "L1", "V2")]) == int(at_t1.get(("2026-11-06", "L1", "V2"), 0)) + 3
    assert at_t1[("2026-11-05", "L1", "V2")] == sales[("2026-11-05", "L1", "V2")]
    assert at_t1[("2026-11-05", "L2", "V1")] == sales[("2026-11-05", "L2", "V1")]
    assert min(history_of(repeat, "V2", "L1")) == "2026-11-15"     # (d) history starts at the count
    assert "V1" in {r["variation_id"] for r in read(repeat / "stock_history.csv") if r["location_id"] == "L2"}
    cached = (repeat / "pull_cache" / "stock_changes.jsonl").read_text()
    assert '"key":"late"' in cached and '"key":"during"' in cached  # (b) and (e)
    assert '"key":"expires"' not in cached and not history_of(repeat, "V9", "L1")
    for path in repeat.rglob("*"):
        assert path.is_dir() or TOKEN not in path.read_text()


def test_a_repeat_pull_asks_square_for_far_fewer_weeks(fake_square, tmp_path):
    _busy_shop(fake_square)
    run(fake_square, tmp_path / "a", T1)
    _a_week_passes(fake_square)
    fake_square.requests.clear()
    run(fake_square, tmp_path / "a", T2)
    changes = _requests(fake_square, "/v2/inventory/changes/batch-retrieve")
    orders = _requests(fake_square, "/v2/orders/search")
    earliest_change = _stamp(T1 - timedelta(days=3, seconds=1))
    earliest_order = _stamp(T1 - timedelta(days=7, seconds=1))
    assert all(body["updated_after"] >= earliest_change for body in changes)
    assert all(body["query"]["filter"]["date_time_filter"]["closed_at"]["start_at"] >= earliest_order
               for body in orders)
    # Ten days of changes is two weeks plus the catch-up; fourteen days of orders is two weeks.
    assert len({body["updated_after"] for body in changes}) == 3
    assert len({body["query"]["filter"]["date_time_filter"]["closed_at"]["start_at"] for body in orders}) == 2
    fake_square.requests.clear()
    run(fake_square, tmp_path / "b", T2)
    assert len({body["updated_after"]
                for body in _requests(fake_square, "/v2/inventory/changes/batch-retrieve")}) == 25 + 1


def _edit_state(folder, **changes):
    path = folder / "pull_cache" / "state.json"
    state = json.loads(path.read_text())
    state.update(changes)
    path.write_text(json.dumps(state))


TRIGGERS = {
    "--full": (lambda folder: None, {"full": True}, "you asked for --full"),
    "no state": (lambda folder: (folder / "pull_cache" / "state.json").unlink(), {}, square.NO_CACHE),
    "state not json": (lambda folder: (folder / "pull_cache" / "state.json").write_text("{not json"), {},
                       square.CACHE_UNREADABLE),
    "another version": (lambda folder: _edit_state(folder, version=2), {}, square.CACHE_UNREADABLE),
    "changes missing": (lambda folder: (folder / "pull_cache" / "stock_changes.jsonl").unlink(), {},
                        square.CACHE_UNREADABLE),
    "changes garbled": (lambda folder: (folder / "pull_cache" / "stock_changes.jsonl").write_text("[1, 2]\n"),
                        {}, square.CACHE_UNREADABLE),
    "location set": (lambda folder: _edit_state(folder, location_ids=["L1"]), {},
                     "your Square locations or their time zones changed since the last pull"),
    "time zone": (lambda folder: _edit_state(folder, time_zones={"L1": "America/Denver",
                                                                 "L2": "America/New_York"}), {},
                  "your Square locations or their time zones changed since the last pull"),
    "sales.csv missing": (lambda folder: (folder / "sales.csv").unlink(), {},
                          "sales.csv is missing from the folder"),
    "--days raised": (lambda folder: None, {"days": 200},
                      "this pull reaches further back than the last one did (was --days raised?)"),
    "last pull in the future": (lambda folder: None, {"now": T1 - timedelta(hours=1)},
                                "the last pull's time is later than now (is this computer's clock right?)"),
    "last pull too old": (lambda folder: None, {"now": T1 + timedelta(days=29)},
                          "the last pull was more than 28 days ago"),
}


@pytest.mark.parametrize("trigger", list(TRIGGERS))
def test_each_reason_to_read_everything_again(fake_square, tmp_path, trigger):
    spoil, kwargs, reason = TRIGGERS[trigger]
    folder = tmp_path / "a"
    run(fake_square, folder, T1)
    spoil(folder)
    kwargs = dict(kwargs)
    now = kwargs.pop("now", T1 + timedelta(days=1))
    days = kwargs.get("days", 168)
    fake_square.requests.clear()
    messages = []
    summary = run(fake_square, folder, now, messages, **kwargs)
    assert summary["full"] and summary["full_reason"] == reason
    assert f"Reading all of the history from Square: {reason}." in messages
    starts = [body["updated_after"] for body in _requests(fake_square, "/v2/inventory/changes/batch-retrieve")]
    assert min(starts) == _stamp(square._whole_second(now - timedelta(days=days + 3)))
    # Exactly what a pull into a new folder writes, and a usable cache again.
    run(fake_square, tmp_path / "b", now, **{k: v for k, v in kwargs.items() if k != "full"})
    _same_files(folder, tmp_path / "b")
    assert square.read_last_pull(folder)[0] is not None


def test_a_repeat_pull_says_so_and_since_when(fake_square, tmp_path):
    run(fake_square, tmp_path, T1)
    messages = []
    summary = run(fake_square, tmp_path, T2, messages)
    day = T1.astimezone().date().isoformat()
    assert f"Reading what changed since your last pull ({day}). Use --full to read everything again." in messages
    assert summary["orders_since"] == (T1 - timedelta(days=7)).astimezone().date().isoformat()
    assert any(m.startswith("Reading stock changes recorded since ") for m in messages)
    assert any(m.startswith("Reading completed orders closed since ") for m in messages)


def test_a_failed_pull_leaves_the_last_cache_and_the_next_pull_works(fake_square, tmp_path):
    _busy_shop(fake_square)
    folder = tmp_path / "a"
    run(fake_square, folder, T1)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    _a_week_passes(fake_square)
    fake_square.refuse["/v2/orders/search"] = 403  # after the stock changes are read
    with pytest.raises(square.SquareError):
        run(fake_square, folder, T2)
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    del fake_square.refuse["/v2/orders/search"]
    assert not run(fake_square, folder, T2)["full"]
    run(fake_square, tmp_path / "b", T2)
    _same_files(folder, tmp_path / "b")


def test_cached_changes_merge_by_id_and_content_and_age():
    def change(key, recorded_hour, quantity="1"):
        moment = T1 + timedelta(hours=recorded_hour)
        return square.Change(key, "ADJUSTMENT", moment, (("V1", "L1", Decimal(quantity)),), None, "", "", moment)

    cached = [change("a", 1), change("b", 2), change("", 3), change("old", -5)]
    fresh = [change("a", 1, "9"), change("", 3), change("c", 4)]
    merged = square.merge_cached_changes(cached, fresh, T1)
    assert [(c.key, c.effects[0][2]) for c in merged] == [
        ("a", Decimal(9)), ("", Decimal(1)), ("c", Decimal(1)), ("b", Decimal(1))]
    # Round trip through the cache file keeps every field, fractions of a second included.
    exact = change("x", 2)._replace(when=T1 + timedelta(microseconds=1500), recount=("V1", "L1"),
                                    effects=(("V1", "L1", Decimal("-1.50")),))
    assert square.change_from_line(square.change_line(exact)) == exact
    assert str(square.change_from_line(square.change_line(exact)).effects[0][2]) == "-1.50"


def test_pull_full_from_the_command_line(fake_square, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("SQUARE_BASE_URL", fake_square.base_url)
    out = tmp_path / "data"
    assert cli.main(["pull", "--out", str(out)]) == 0
    first = capsys.readouterr()
    assert f"Reading all of the history from Square: {square.NO_CACHE}." in first.err
    assert cli.main(["pull", "--out", str(out)]) == 0
    second = capsys.readouterr()
    assert "Reading what changed since your last pull (" in second.err
    assert "Use --full to read everything again." in second.err
    assert "completed orders read (closed since " in second.out
    repeat = {name: (out / name).read_bytes() for name in PULL_FILES}
    assert cli.main(["pull", "--out", str(out), "--full"]) == 0
    third = capsys.readouterr()
    assert "Reading all of the history from Square: you asked for --full." in third.err
    assert "completed orders read, " in third.out and "closed since" not in third.out
    assert {name: (out / name).read_bytes() for name in PULL_FILES} == repeat
    for printed in (first, second, third):
        assert TOKEN not in printed.out + printed.err
    assert all(TOKEN not in path.read_text() for path in out.rglob("*") if path.is_file())
