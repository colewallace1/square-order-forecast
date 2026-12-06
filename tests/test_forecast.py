"""Pins the copied forecast and sizing modules so any drift from the source is visible."""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from pathlib import Path

import pytest

from square_reorder import demand_forecast as m

MODULE = Path(m.__file__)


def test_model_constants_are_pinned():
    assert m.FORECAST_VERSION == "hurdle-geometric-cycle37a.v4"
    assert m.CALIBRATION_VERSION == "cycle39-completed-surface-2026-08-19.v1"
    assert m.HISTORY_DAYS == 168
    assert m.HALF_LIFE_DAYS == 42.0
    assert (m.ROOT_DOW_PRIOR_DAYS, m.CATEGORY_PRIOR_DAYS) == (56.0, 28.0)
    assert (m.CROSS_STORE_PRIOR_DAYS, m.LOCAL_ITEM_PRIOR_DAYS) == (14.0, 14.0)
    assert (m.TRACKER_HALVES, m.TRACKER_HALF_DAYS, m.TRACKER_SUPPORT_FLOOR) == (3, 14, 5.0)
    assert (m.TRACKER_DEADBAND, m.TRACKER_SHRINK, m.TRACKER_CAP) == (0.05, 60.0, (0.7, 1.4))
    assert (m.NO_C2, m.NO_C3, m.EPS) == ("__NO_C2__", "__NO_C3__", 1e-8)
    assert [m.service_percentile_for_horizon(d) for d in (1, 14, 15, 30)] == [0.90, 0.90, 0.95, 0.95]


def test_copy_carries_provenance_header_then_the_verbatim_source():
    lines = MODULE.read_bytes().splitlines(keepends=True)
    assert lines[0].startswith(b"# Copied byte for byte from the original buying planner "
                               b"(src/fina_coach/demand_forecast.py")
    assert lines[1].startswith(b"# Kept identical")
    body = b"".join(lines[3:])
    # sha256 of the original planner's src/fina_coach/demand_forecast.py at the commit in the header.
    assert hashlib.sha256(body).hexdigest() == SOURCE_SHA256


SOURCE_SHA256 = "09f03996d059507d6296265db79b785d3aad68bf16fd8b12572a4da7e1850972"

# sha256 of each original source file at the commit in its header.
COPIED_SHA256 = {
    "demand_forecast": SOURCE_SHA256,
    "supplier_order_policy": "221cc2c149a57df5a463e9a7e39d378f20648eeb6ba5ddf1032a1abae069118e",
    "warehouse_supply": "5b812dd605f5193aa96f867d272bdff1c60abf9f32fc955123c64270c75fd215",
}


@pytest.mark.parametrize("name", sorted(COPIED_SHA256))
def test_every_copied_module_is_verbatim(name):
    path = MODULE.with_name(f"{name}.py")
    lines = path.read_bytes().splitlines(keepends=True)
    assert lines[0].startswith(
        f"# Copied byte for byte from the original buying planner (src/fina_coach/{name}.py, commit ".encode())
    assert lines[1].startswith(b"# Kept identical")
    assert lines[2].startswith(b"# SPA-nnn and research paths")
    assert hashlib.sha256(b"".join(lines[3:])).hexdigest() == COPIED_SHA256[name]


def test_compound_pmf_regression():
    pmf = m.compound_pmf([0.3, 0.6, 0.45], 0.4)
    assert pmf[0] == pytest.approx(0.7 * 0.4 * 0.55, abs=1e-12)
    assert pmf[1] == pytest.approx(0.16920000000108992, abs=1e-12)
    assert pmf[5] == pytest.approx(0.08040384000051792, abs=1e-12)
    assert (m.pmf_quantile(pmf, 0.90), m.pmf_quantile(pmf, 0.95)) == (8, 9)


def test_forecast_regression():
    origin = date(2026, 11, 8)
    observations = []
    for age in range(168):
        day = origin - timedelta(days=age)
        observations += [
            m.DemandObservation(1, 1, day, float(age % 3), "Coffee", "Beans"),
            m.DemandObservation(2, 1, day, float(age % 2), "Coffee", "Beans"),
            m.DemandObservation(1, 2, day, 2.0 if age % 4 == 0 else 0.0, "Coffee", "Beans"),
        ]
    contexts = m.build_contexts(observations, target_location_ids=[1, 2], origin=origin)
    forecast = contexts[1].forecast(item=1, c2="Coffee", c3="Beans",
                                    future_dates=m.future_dates(origin, 7), model_name="latest")
    assert forecast.geometric_q == pytest.approx(0.6665715095872361, abs=1e-12)
    assert forecast.occurrence_probabilities[0] == pytest.approx(0.5872677999415797, abs=1e-12)
    assert sum(forecast.expected_units) == pytest.approx(6.204934099571602, abs=1e-9)
    assert forecast.local_effective_days == pytest.approx(57.27615656542348, abs=1e-9)
