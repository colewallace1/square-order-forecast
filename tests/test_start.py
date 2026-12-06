"""Exercise the retailer entry point as it runs from an extracted project."""
import csv
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_downloaded_guide_sample_and_csv_resume(tmp_path):
    checkout = tmp_path / "downloaded project"
    checkout.mkdir()
    shutil.copy(ROOT / "start.py", checkout)
    for name in ("src", "examples"):
        shutil.copytree(ROOT / name, checkout / name)
    script = checkout / "start.py"

    def run(answers):
        return subprocess.run([sys.executable, str(script)], input=answers, cwd=tmp_path,
                              text=True, capture_output=True, check=True).stdout

    assert "Valley Dairy" in run("1\n")
    assert (checkout / "data/demo/suggested_orders.csv").is_file()
    store = tmp_path / "my shop"
    shutil.copytree(ROOT / "examples", store)
    assert "Choose 3" in run(f"3\n{store}\nq\n")
    assert not (store / "suggested_orders.csv").exists()
    assert "review one supplier" in run(f"3\n{store}\n\n")
    with (store / "suggested_orders.csv").open(newline="") as handle:
        assert {r["vendor"] for r in csv.DictReader(handle)} == {"Ridgeline Roasters", "Valley Dairy"}

    blank_store = tmp_path / "blank store"
    run(f"3\n{blank_store}\ny\n")
    assert "gtin" in (blank_store / "items.csv").read_text().splitlines()[0].split(",")
    new_store = tmp_path / "new store"
    new_store.mkdir()
    original = b"variation_id,sku,name,vendor,unit_cost,case_pack\nX,001,Mug,Cups,2,6\n"
    (new_store / "items.csv").write_bytes(original)
    assert "Starter headers are ready" in run(f"3\n{new_store}\ny\n")
    assert (new_store / "items.csv").read_bytes() == original
    assert (new_store / "sales.csv").read_text().strip() == "date,location_id,variation_id,units"


def test_guide_can_refresh_previous_square_folder_after_cache_removal(tmp_path, monkeypatch, capsys):
    import runpy
    from square_order_forecast import cli
    guide = runpy.run_path(str(ROOT / "start.py"))["start"]
    shutil.copytree(ROOT / "examples", tmp_path / "store")
    store = tmp_path / "store"
    calls = []
    monkeypatch.setattr(cli, "main", lambda args: calls.append(args) or 0)
    answers = iter(["2", str(store), ""])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert guide() == 0 and calls == []
    assert "existing files were kept" in capsys.readouterr().out
    answers = iter(["2", str(store), "REFRESH", "", "q"])
    assert guide() == 0
    assert calls == [["pull", "--out", str(store), "--prompt-token"]]
