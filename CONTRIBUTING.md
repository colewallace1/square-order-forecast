# Contributing

Thanks for helping. Bug reports, clearer docs, new data sources and fixes are
all welcome.

## Set up

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
python -m pytest -q
```

Python 3.11 or newer, standard library only at runtime (plus `tzdata` on
Windows, which has no system time zone data). Please keep it that way: shop
owners install this on ordinary laptops.

## Layout

| Path | What it is |
| --- | --- |
| `src/square_order_forecast/cli.py` | `pull` and `plan` commands, summary printing |
| `src/square_order_forecast/square.py` | read-only Square client and the stock-history rebuild |
| `src/square_order_forecast/data.py` | CSV formats, SKU and barcode matching |
| `src/square_order_forecast/planner.py` | turns sales, stock and terms into forecasts and order lines |
| `src/square_order_forecast/demand_forecast.py` | the demand forecast |
| `src/square_order_forecast/supplier_order_policy.py` | order sizing and the case cost test |
| `src/square_order_forecast/warehouse_supply.py` | warehouse-to-store simulation |
| `examples/` | a small made-up shop used by the tests and the quick start |
| `docs/` | user documentation |
| `docs/images/` | README figures; redraw with `python3 docs/images/make_figures.py` |

## Changing the forecast or order sizing

Include a small, made-up example showing the inputs, the expected order, and
why the quantity should change. Run the forecast and planner regression tests.

## Rules for pull requests

- **Tests.** Add or update tests for what you change; `python -m pytest -q`
  must pass. CI runs Python 3.11 to 3.14 on Linux, plus macOS and Windows.
- **No real store data.** Never add real sales, stock, costs or vendor terms to
  `examples/`, tests or issues. Make up a small shop instead.
- **No secrets.** Never log, print or write a Square token. Tests use a fake
  Square server (`tests/conftest.py`); don't add tests that call the real API.
- **Read-only.** The Square client only calls read endpoints. A change that
  writes to Square will not be accepted.
- **Plain docs.** The readers are shop owners. Say what something does for
  them; explain jargon or leave it out.

## Releasing

Bump `__version__` in `src/square_order_forecast/__init__.py` and add a section to
`CHANGELOG.md`.
