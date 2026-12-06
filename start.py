"""Guided first run from the downloaded project folder."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent


def start():
    if sys.version_info < (3, 11):
        print("Install Python 3.11 or newer from python.org/downloads, then run this again.")
        return 1
    sys.path.insert(0, str(ROOT / "src"))
    from square_order_forecast import cli, data

    print("What would you like to do?\n"
          "  1  Try the sample shop (no account needed)\n"
          "  2  Read sales and stock from my Square account\n"
          "  3  Plan from CSVs already on my computer\n"
          "  Q  Quit")
    while True:
        choice = input("Choose 1, 2, 3 or Q: ").strip().lower()
        if choice in {"1", "2", "3", "q"}:
            break
    if choice == "q":
        return 0
    if choice == "1":
        out = ROOT / "data" / "demo" / "suggested_orders.csv"
        print("Sample shop · two stores supplied by one warehouse")
        rc = cli.main(["plan", "--data", str(ROOT / "examples"), "--out", str(out)])
        if rc == 0:
            print(f"Open {out} in your spreadsheet app. Find Valley Dairy and check its case minimum.\n"
                  "When you are ready for your shop, run this guide again and choose 2 or 3.")
        return rc

    default_folder = ROOT / "data" / "store"
    print("Use a separate folder for each business. Keep this folder on your own computer.")
    folder_text = input(f"Store folder (Enter for {default_folder}): ").strip()
    folder = Path(folder_text).expanduser().resolve() if folder_text else default_folder
    if folder == ROOT or folder.is_relative_to(ROOT / "examples") or folder.is_relative_to(ROOT / "data" / "demo"):
        print("Choose a separate store folder. The sample shop has its own data.")
        return 1
    if choice == "2":
        if not (folder / "pull_cache").is_dir() and any(
            (folder / name).exists() for name in ("sales.csv", "stock.csv", "catalog.csv", "stock_history.csv")
        ):
            print("This folder already contains exports, but has no saved Square pull cache. "
                  "A full pull replaces sales, stock, stock history, catalog and the location list. "
                  "It keeps your item and vendor terms. To keep these exports, choose 3 or use a new folder.")
            if input("Type REFRESH to replace these exports with this shop's Square data: ").strip() != "REFRESH":
                print("Your existing files were kept.")
                return 0
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo("UTC")
        except ZoneInfoNotFoundError:
            python = "py -3" if sys.platform == "win32" else "python3"
            print(f"Time zone data is needed for Square. Run {python} -m pip install tzdata, "
                  "then open this guide again.")
            return 1
        print("The first pull can take a while. Run it when the stores are closed, so sales and "
              "counts stay aligned while Square is being read.")
        if input("Press Enter to connect now, or type Q to come back later: ").strip():
            return 0
        print("In your own Square Developer Console, open your app, then Credentials > Production.\n"
              "Your personal token has full account access. This tool only reads. Enter the token "
              "at the hidden prompt on your own terminal. See docs/square-setup.md for scoped OAuth.")
        rc = cli.main(["pull", "--out", str(folder), "--prompt-token"])
        if rc:
            return rc
    if not all((folder / name).is_file() for name in ("sales.csv", "items.csv")):
        import csv
        print(f"Your exports need the column names in docs/data-files.md. "
              f"The store folder is {folder}.")
        if input("Create missing blank CSV templates here? [y/N] ").strip().lower() in ("y", "yes"):
            folder.mkdir(parents=True, exist_ok=True)
            for name, fields in (("sales.csv", data.SALES_FIELDS), ("items.csv", (*data.ITEMS_FIELDS, "gtin")),
                                 ("stock.csv", data.STOCK_FIELDS), ("vendors.csv", data.VENDORS_FIELDS)):
                try:
                    with (folder / name).open("x", newline="", encoding="utf-8") as handle:
                        csv.writer(handle).writerow(fields)
                except FileExistsError:
                    continue  # Keep every existing export or owner edit intact.
            print("Starter headers are ready. Fill them with your own sales, stock and vendor terms.")
            print("Keep SKU and barcode columns as text in your spreadsheet so leading zeros survive.")
            return 0
        print(f"To plan from your exports, put sales.csv and items.csv in {folder}. "
              "Add stock.csv for counts and vendors.csv for delivery terms.\n"
              f"See {ROOT / 'docs' / 'data-files.md'} for columns. Then run this guide and choose 3.")
        return 1
    print(f"Before your first order, open the CSVs in {folder}:\n"
          "  locations.csv (if present): choose store, warehouse or ignore for each location.\n"
          "  items.csv: keep the items you buy; check supplier, cost per unit and units per case.\n"
          "  Each listed item with a supplier is planned at every selling location.\n"
          "  vendors.csv: check each supplier's minimum, days to deliver and days between orders.\n"
          "Have your latest stock counts and any outstanding purchase orders handy. "
          "Save and close your spreadsheets before continuing.")
    answer = input("Press Enter to calculate, or type Q to finish later: ").strip()
    if answer:
        print("Your files are ready. Choose 3 when you want to calculate.")
        return 0
    out = folder / "suggested_orders.csv"
    rc = cli.main(["plan", "--data", str(folder), "--out", str(out)])
    if rc == 0:
        print(f"Open {out} and review one supplier against your counts and open orders before buying.")
    return rc


if __name__ == "__main__":
    try:
        sys.exit(start())
    except OSError as exc:
        print(f"Could not open the store folder or file: {exc}. Choose a writable local folder.")
        sys.exit(1)
    except (EOFError, KeyboardInterrupt):
        print("\nSetup stopped. Run this guide again when ready.")
        sys.exit(1)
