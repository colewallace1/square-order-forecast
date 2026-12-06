from __future__ import annotations

import csv
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from square_order_forecast import cli
from conftest import TOKEN

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def read(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def check_rows(rows):
    assert rows and list(rows[0]) == list(cli.ORDER_FIELDS)
    for row in rows:
        units, pack = int(row["order_units"]), row["case_pack"]
        assert units > 0 and (not pack or units % int(pack) == 0)
        if row["unit_cost"]:
            assert row["line_cost"] == f"{int(row['order_units']) * float(row['unit_cost']):.2f}"


def test_plan_on_examples_uses_the_warehouse_in_locations_csv(tmp_path, capsys):
    out = tmp_path / "suggested_orders.csv"
    assert cli.main(["plan", "--data", str(EXAMPLES), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    rows = read(out)
    check_rows(rows)
    assert {r["location"] for r in rows} == {"Warehouse"}
    statuses = {r["vendor"]: r["cart_status"] for r in rows}
    assert statuses == {"Ridgeline Roasters": "cost_missing", "Valley Dairy": "below_minimum"}
    assert "MUG-1" not in {r["sku"] for r in rows}  # sells, but has no vendor
    by_id = {r["variation_id"]: r for r in rows}
    assert by_id["V5"]["cost_test"] == "marginal_case_dropped"
    assert int(by_id["V5"]["order_units"]) < int(by_id["V5"]["exact_units"])
    assert by_id["V2"]["cost_test"] == "case_kept"
    assert by_id["V5"]["vendor"] == "Valley Dairy"  # items.csv row matched by SKU only
    assert "DEC-1" in {r["sku"] for r in rows}  # listed, never sold: planned from its category
    forecast = read(tmp_path / "forecast.csv")
    assert {r["location"] for r in forecast} == {"Downtown", "Uptown"}
    decaf = {r["location"]: r for r in forecast if r["variation_id"] == "V7"}
    assert decaf["Downtown"]["days_of_history"] != "0"  # on the shelf all window, unsold
    assert decaf["Uptown"]["days_of_history"] == "0"  # never stocked there
    assert {r["location"] for r in forecast if r["variation_id"] == "V3"} == {"Downtown", "Uptown"}
    assert read(tmp_path / "needs_vendor.csv") == [{
        "variation_id": "V3", "sku": "MUG-1", "gtin": "", "name": "Logo Mug", "reason": "vendor_blank",
        "units_sold": "14", "expected_units_per_week": "1.99"}]
    assert "have no vendor (not ordered): 1 (listed in needs_vendor.csv)" in printed
    assert [r["sku"] for r in read(tmp_path / "unmatched_items.csv")] == ["SYR-9"]
    assert "1 items.csv rows matched no catalog SKU" in printed
    assert "No stock_history.csv" not in printed
    assert "to the warehouse, Warehouse" in printed and "Meets vendor minimum:" in printed


def test_plan_per_store_on_examples(tmp_path, capsys):
    out = tmp_path / "per_store.csv"
    assert cli.main(["plan", "--data", str(EXAMPLES), "--per-store", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    rows = read(out)
    check_rows(rows)
    assert {r["location"] for r in rows} == {"Downtown", "Uptown"}
    statuses = {(r["vendor"], r["location"]): r["cart_status"] for r in rows}
    assert statuses[("Valley Dairy", "Uptown")] == "below_minimum"
    assert statuses[("Ridgeline Roasters", "Downtown")] == "cost_missing"  # tea has no cost
    assert "Logo Mug" not in {r["name"] for r in rows}
    cups = next(r for r in rows if r["variation_id"] == "V6")  # matched by barcode only
    assert cups["vendor"] == "Paper Goods Co" and cups["cart_status"] == "ready"
    uptown_tea = next(r for r in rows if r["sku"] == "TEA-1" and r["location"] == "Uptown")
    assert "negative_on_hand" in uptown_tea["flags"]
    assert "below_minimum (short 1 cases of 4 cases)" in printed


def test_warehouse_flag_wins_over_roles(tmp_path, capsys):
    folder = tmp_path / "data"
    shutil.copytree(EXAMPLES, folder)
    (folder / "locations.csv").write_text("location_id,name,role\nL1,Downtown,warehouse\nWH,Back,\n")
    out = tmp_path / "o.csv"
    assert cli.main(["plan", "--data", str(folder), "--warehouse", "WH", "--out", str(out)]) == 0
    assert {r["location"] for r in read(out)} == {"Back"}
    (folder / "locations.csv").write_text("location_id,role\nL1,warehouse\nWH,warehouse\n")
    assert cli.main(["plan", "--data", str(folder), "--out", str(out)]) == 1
    assert "more than one warehouse" in capsys.readouterr().err


def test_without_stock_history_the_plan_says_so(tmp_path, capsys):
    folder = tmp_path / "data"
    shutil.copytree(EXAMPLES, folder)
    (folder / "stock_history.csv").unlink()
    assert cli.main(["plan", "--data", str(folder), "--out", str(tmp_path / "o.csv")]) == 0
    assert capsys.readouterr().out.splitlines()[0] == cli.NO_STOCK_HISTORY_NOTE


def test_plan_reports_bad_vendor_terms(tmp_path, capsys):
    data = tmp_path / "data"
    shutil.copytree(EXAMPLES, data)
    (data / "vendors.csv").write_text("vendor,minimum,minimum_unit,lead_time_days,order_every_days\n"
                                      "Valley Dairy,4,boxes,2,7\n")
    assert cli.main(["plan", "--data", str(data), "--out", str(tmp_path / "o.csv")]) == 1
    assert "minimum_unit" in capsys.readouterr().err


def test_pull_writes_files_and_keeps_existing_items(fake_square, tmp_path, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    fake_square.orders = [{
        "id": "recent", "location_id": "L1", "state": "COMPLETED",
        "closed_at": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
        "line_items": [{"catalog_object_id": "V1", "quantity": "3"}],
    }]
    out = tmp_path / "data"
    out.mkdir()
    (out / "items.csv").write_text("variation_id,sku,name,vendor,unit_cost,case_pack\nV1,,Mine,Me,1,1\n")
    before = (out / "items.csv").read_text()
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("SQUARE_BASE_URL", fake_square.base_url)
    assert cli.main(["pull", "--out", str(out)]) == 0
    printed = capsys.readouterr()
    assert (out / "items.csv").read_text() == before
    for name in ("locations.csv", "catalog.csv", "sales.csv", "stock.csv", "stock_history.csv", "vendors.csv"):
        assert (out / name).exists(), name
    assert [r["units"] for r in read(out / "sales.csv")] == ["3"]
    assert TOKEN not in printed.out + printed.err
    assert all(TOKEN not in path.read_text() for path in out.rglob("*") if path.is_file())


def test_pull_prints_progress_to_stderr_and_the_summary_to_stdout(fake_square, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("SQUARE_BASE_URL", fake_square.base_url)
    out = tmp_path / "data"
    assert cli.main(["pull", "--out", str(out), "--workers", "2"]) == 0
    printed = capsys.readouterr()
    assert printed.out.startswith(f"Wrote locations.csv, catalog.csv, sales.csv, stock.csv, "
                                  f"stock_history.csv, items.csv, vendors.csv to {out}\n")
    assert "Reading" not in printed.out and "weeks" not in printed.out
    for phase in ("Reading locations", "Reading stock changes", "Reading current stock counts",
                  "Reading completed orders", "Writing files"):
        assert phase in printed.err, phase
    assert TOKEN not in printed.out + printed.err


@pytest.mark.parametrize("workers", ["0", "17"])
def test_pull_workers_must_be_1_to_16(workers, tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli.main(["pull", "--out", str(tmp_path), "--workers", workers])
    assert "--workers" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_pull_without_token_refuses(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SQUARE_ACCESS_TOKEN", raising=False)
    assert cli.main(["pull", "--out", str(tmp_path)]) == 2
    assert "SQUARE_ACCESS_TOKEN" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_ignored_location_plays_no_part(tmp_path):
    folder = tmp_path / "data"
    shutil.copytree(EXAMPLES, folder)
    out = tmp_path / "o.csv"
    (folder / "locations.csv").write_text(
        "location_id,name,timezone,role\nL1,Downtown,,store\nL2,Uptown,,ignore\nWH,Warehouse,,warehouse\n")
    assert cli.main(["plan", "--data", str(folder), "--per-store", "--out", str(out)]) == 0
    assert {r["location"] for r in read(out)} == {"Downtown"}
    assert {r["location"] for r in read(tmp_path / "forecast.csv")} <= {"Downtown", ""}


def test_transfer_days_must_be_at_least_one(capsys):
    with pytest.raises(SystemExit):
        cli.main(["plan", "--data", str(EXAMPLES), "--transfer-days", "0"])
    assert "at least 1 day" in capsys.readouterr().err


def test_plan_retry_clears_resolved_reports(tmp_path):
    store = tmp_path / "store"
    shutil.copytree(EXAMPLES, store)
    args = ["plan", "--data", str(store), "--out", str(store / "suggested_orders.csv")]
    assert cli.main(args) == 0
    assert read(store / "unmatched_items.csv") and read(store / "needs_vendor.csv")
    items = store / "items.csv"
    rows = items.read_text().replace("Logo Mug,,", "Logo Mug,Paper Goods Co,").splitlines()
    items.write_text("\n".join(row for row in rows if "Vanilla Syrup" not in row) + "\n")
    assert cli.main(args) == 0
    assert read(store / "unmatched_items.csv") == read(store / "needs_vendor.csv") == []


@pytest.mark.parametrize("filename", ["sales.csv", "items.csv", "forecast.csv", "needs_vendor.csv"])
def test_plan_cannot_overwrite_input_or_sidecar(tmp_path, capsys, filename):
    store = tmp_path / "store"
    shutil.copytree(EXAMPLES, store)
    before = {p.name: p.read_bytes() for p in store.iterdir()}
    assert cli.main(["plan", "--data", str(store), "--out", str(store / filename)]) == 1
    assert "overlaps" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in store.iterdir()} == before


def test_no_vendor_is_actionable(tmp_path, capsys):
    (tmp_path / "sales.csv").write_text("date,location_id,variation_id,units\n2026-11-12,S1,I1,2\n")
    (tmp_path / "items.csv").write_text("variation_id,sku,name,vendor,unit_cost,case_pack\nI1,,Mug,,,\n")
    assert cli.main(["plan", "--data", str(tmp_path), "--out", str(tmp_path / "orders.csv")]) == 0
    message = capsys.readouterr().out
    assert "Add a supplier" in message and "stock covers" not in message


def test_missing_part_of_warehouse_inventory_is_visible(tmp_path):
    args = ["plan", "--data", str(EXAMPLES), "--out", str(tmp_path / "orders.csv")]
    assert cli.main(args) == 0
    line = next(row for row in read(tmp_path / "orders.csv") if row["variation_id"] == "V5")
    assert line["on_hand"] == "" and "no_stock_count" in line["flags"]
    forecast = next(row for row in read(tmp_path / "forecast.csv")
                    if row["variation_id"] == "V5" and row["location"] == "Uptown")
    assert forecast["weeks_of_cover"] == ""


def test_prompted_pull_through_first_order(fake_square, tmp_path, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    fake_square.orders = [{"id": "o1", "location_id": "L1", "state": "COMPLETED",
                           "closed_at": (now - timedelta(days=2)).isoformat(),
                           "line_items": [{"catalog_object_id": "V1", "quantity": "6"}]}]
    monkeypatch.setenv("SQUARE_BASE_URL", fake_square.base_url)
    monkeypatch.delenv("SQUARE_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: TOKEN)
    assert cli.main(["pull", "--prompt-token", "--out", str(tmp_path)]) == 0
    assert cli.main(["plan", "--data", str(tmp_path), "--out", str(tmp_path / "orders.csv")]) == 0
    assert read(tmp_path / "orders.csv")
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert all(TOKEN not in p.read_text() for p in tmp_path.rglob("*") if p.is_file())
