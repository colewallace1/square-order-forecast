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
