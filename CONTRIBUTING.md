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
| `src/square_reorder/cli.py` | `pull` and `plan` commands, summary printing |
| `src/square_reorder/square.py` | read-only Square client and the stock-history rebuild |
| `src/square_reorder/data.py` | CSV formats, SKU and barcode matching |
| `src/square_reorder/planner.py` | turns sales, stock and terms into forecasts and order lines |
| `src/square_reorder/demand_forecast.py` | shared math: the demand forecast |
| `src/square_reorder/supplier_order_policy.py` | shared math: order sizing and the case cost test |
| `src/square_reorder/warehouse_supply.py` | shared math: warehouse-to-store simulation |
| `examples/` | a small made-up shop used by the tests and the quick start |
| `docs/` | user documentation |
| `docs/images/` | README figures; redraw with `python3 docs/images/make_figures.py` |

## The shared math files

`demand_forecast.py`, `supplier_order_policy.py` and `warehouse_supply.py` are
copied byte for byte from the original planner: the hosted buying planner this
tool's math came from (see the
[README](README.md#where-the-math-comes-from)). Keeping them identical means
both give the same answer on the same inputs. `tests/test_forecast.py` pins
each file's SHA-256, and fails on any edit.

- Bugs in them are very welcome as issues, with a small input that shows the
  problem. A fix lands in the original planner first and is copied here, with
  the new hash.
- Changes that would make this tool's numbers differ from the original
  planner's need a discussion in an issue before a pull request.
- Everything else (the planner glue, data loading, Square client, CLI, docs)
  is open for ordinary pull requests.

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

Bump `__version__` in `src/square_reorder/__init__.py` and add a section to
`CHANGELOG.md`.
