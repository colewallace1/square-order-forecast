from __future__ import annotations

from square_order_forecast import data
from square_order_forecast.data import CatalogEntry, Item

CATALOG = {
    "V1": CatalogEntry("V1", sku="COF-1", gtin="012345678905"),
    "V2": CatalogEntry("V2", sku="cof-1 "),  # same SKU, other case and a stray space
    "V3": CatalogEntry("V3", sku="OAT-1", gtin="0049000028911"),
    "V4": CatalogEntry("V4", sku=""),
}


def test_rows_match_by_sku_then_barcode():
    rows = [
        Item("", sku=" Cof-1", vendor="Roaster", case_pack=6),     # both COF-1 variations
        Item("", sku="", vendor="Dairy", gtin="49000028911"),       # UPC without its leading zeros
        Item("", sku="NOPE", vendor="Merch", gtin="12345678905"),  # unknown SKU, known barcode
        Item("", sku="GONE-9", vendor="Old"),                       # matches nothing
        Item("", gtin="999"),                                       # matches nothing
        Item(""),                                                   # blank line: ignored
    ]
    items, unmatched = data.match_items(rows, CATALOG)
    assert items["V2"].vendor == "Roaster" and items["V2"].case_pack == 6
    assert items["V3"].vendor == "Dairy"
    # V1 matched the first row by SKU before the barcode row could claim it.
    assert items["V1"].vendor == "Roaster" and items["V1"].variation_id == "V1"
    assert [row.sku or row.gtin for row in unmatched] == ["GONE-9", "999"]


def test_variation_id_rows_win_and_ignore_their_sku():
    rows = [Item("", sku="COF-1", vendor="By SKU"), Item("V1", sku="OAT-1", vendor="By id")]
    items, unmatched = data.match_items(rows, CATALOG)
    assert items["V1"].vendor == "By id" and items["V2"].vendor == "By SKU"
    assert "V3" not in items and unmatched == []


def test_an_id_the_catalog_lacks_falls_back_to_sku_or_is_listed():
    # An item deleted in Square, or a typo'd id, must not be planned blind.
    rows = [Item("V9-DELETED", sku="OAT-1", vendor="Dairy"), Item("VX-TYPO", vendor="Dairy")]
    items, unmatched = data.match_items(rows, CATALOG)
    assert "V9-DELETED" not in items and "VX-TYPO" not in items
    assert items["V3"].vendor == "Dairy"  # found by its SKU instead
    assert [row.variation_id for row in unmatched] == ["VX-TYPO"]
    # With no catalog at all (your own CSVs), ids are taken as written.
    assert set(data.match_items(rows, {})[0]) == {"V9-DELETED", "VX-TYPO"}


def test_gtin_key_treats_upc_and_ean_alike():
    assert data.gtin_key("012345678905") == data.gtin_key("0012345678905") == data.gtin_key("12345678905")
    assert data.gtin_key(" 0 4900-0028911 ") == "49000028911"
    assert data.gtin_key("") == data.gtin_key("000") == ""


def test_items_csv_reads_optional_gtin_and_matches(tmp_path):
    path = tmp_path / "items.csv"
    path.write_text("variation_id,sku,name,vendor,unit_cost,case_pack,gtin\n"
                    ",,Oat Milk,Dairy,2.10,12,49000028911\n")
    assert data.read_items(path, CATALOG)["V3"].unit_cost_cents == 210
    # Without the gtin column the file still reads.
    path.write_text("variation_id,sku,name,vendor,unit_cost,case_pack\nV9,,X,Y,,\n")
    assert list(data.read_items(path)) == ["V9"]


def test_catalog_and_locations_read_price_gtin_and_role(tmp_path):
    (tmp_path / "catalog.csv").write_text("variation_id,sku,price,gtin\nV1,A,16.00,0123\nV2,B,,\n")
    catalog = data.read_catalog(tmp_path / "catalog.csv")
    assert (catalog["V1"].price_cents, catalog["V1"].gtin, catalog["V2"].price_cents) == (1600, "0123", None)
    (tmp_path / "locations.csv").write_text("location_id,name,role\nL1,Downtown,\nWH,Back,Warehouse\n")
    names, roles = data.read_locations(tmp_path / "locations.csv")
    assert names == {"L1": "Downtown", "WH": "Back"} and roles == {"L1": "store", "WH": "warehouse"}


def test_stock_history_reads_dates(tmp_path):
    path = tmp_path / "stock_history.csv"
    path.write_text("date,location_id,variation_id,on_hand\n2026-11-01,L1,V1,3\n2026-11-01,L1,V1,1.5\n")
    from datetime import date
    assert data.read_stock_history(path) == {("V1", "L1", date(2026, 11, 1)): 4.5}


def test_invalid_export_rows_name_the_file_and_line(tmp_path):
    import pytest
    path = tmp_path / "sales.csv"
    for row, message in (("2026-11-12,,A,1", "location_id"), ("2026-11-12,S,A,1,5", "too many columns"),
                         ("2026-11-12,S,A,NaN", "units is not a number")):
        path.write_text("date,location_id,variation_id,units\n" + row + "\n")
        with pytest.raises(data.DataError, match=message):
            data.read_sales(path)
