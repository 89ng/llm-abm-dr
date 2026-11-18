import pytest

from urban_energy.study.occupied_peak import (
    ARMS, METRICS, _contrast, _distribution, _indexed, _trace_blocks,
    _union_rows, _window_metadata,
)
from urban_energy.study.schedule import compile_schedule


def _arm_metrics(n, d, no_final=None, dr_final=None):
    row = {}
    for arm, cold, final in zip(ARMS.values(), (n, d), (no_final, dr_final)):
        row[f"{arm}_hvac_final_available"] = final is not None
        row[f"{arm}_hvac_final_unavailable_reason"] = None if final is not None else "unmetered"
        for metric in METRICS:
            row[f"{arm}_{metric}"] = final if metric.startswith("hvac_") else 0.
        row[f"{arm}_occupied_cold_degree_hours"] = cold
    return row


def test_cold_factorial_contrasts_preserve_zero_and_unavailable_final_energy():
    row = {}
    _contrast(row, _arm_metrics(5., 8.), _arm_metrics(0., 1.), None, None)
    key = "occupied_cold_degree_hours"
    assert [row[f"{prefix}_{key}"] for prefix in (
        "ordinary_no_dr", "ordinary_dr", "no_dr", "dr",
        "dr_delta", "ordinary_dr_delta", "ventilation_only_delta",
        "ventilation_with_dr_delta", "joint_delta_vs_ordinary_no_dr", "interaction_delta",
    )] == [0., 1., 5., 8., 3., 1., 5., 7., 8., 2.]
    assert row["dr_delta_hvac_final_kWh"] is None
    assert row["interaction_delta_hvac_final_kWh"] is None
    assert row["dr_min_temperature_C"] == 0.
    assert row["dr_occupied_min_temperature_C"] is None


def test_discontinuous_union_sums_integrals_and_weights_temperatures():
    rows = {
        ("h", "a"): _arm_metrics(1., 2.),
        ("h", "b"): _arm_metrics(3., 5.),
    }
    rows["h", "a"]["dr_mean_temperature_C"] = 18.
    rows["h", "b"]["dr_mean_temperature_C"] = 20.
    rows["h", "a"]["dr_min_temperature_C"] = 16.
    rows["h", "b"]["dr_min_temperature_C"] = 17.
    _union_rows(rows, {"a": [0, 10], "b": [50, 80]}, {"union": ["a", "b"]}, {"h"})
    union = rows["h", "union"]
    assert union["dr_occupied_cold_degree_hours"] == 7.
    assert union["dr_mean_temperature_C"] == 19.5
    assert union["dr_min_temperature_C"] == 16.
    assert union["dr_hvac_final_kWh"] is None


def test_coverage_rejects_duplicate_or_missing_pairs_and_counts_observed_zero():
    with pytest.raises(ValueError, match="duplicate"):
        _indexed(["h", "h"], str, "households", {"h"})
    with pytest.raises(ValueError, match="missing 1"):
        _indexed(["h"], str, "households", {"h", "i"})
    rows = [{"cold": value, "window": "peak"} for value in [0., 2., None]]
    [distribution] = _distribution(rows, ("cold",), ("window",), "household_draw")
    assert distribution["total_units"] == 3
    assert distribution["available_units"] == 2
    assert distribution["zero_units"] == 1
    assert distribution["median"] == 1.


def test_compact_step_records_are_reindexed_by_household():
    base = {"elapsed_s": "900", "interval_end_s": "1800", "dt_s": "900",
            "temperature_start_C": "18", "temperature_C": "18.2",
            "comfort_low_C": "19", "non_hvac_kW": "1"}
    rows = [{"household_id": hid, "occupied": occupied, **base}
            for hid, occupied in (("h2", "0"), ("h1", "1"))]
    [(start, end, indexed)] = _trace_blocks(rows, {"h1", "h2"})
    assert (start, end) == (900, 1800)
    assert indexed["h1"]["occupied"] is True
    assert indexed["h2"]["occupied"] is False


def test_peak_union_has_thirty_five_hours_and_no_contiguous_bounds():
    schedule = compile_schedule({
        "recipe": "daily_peak_17_22_v1", "evaluation_start": "2025-01-15T00:00:00+01:00",
        "event_days": 7,
    })
    peaks = [f"event_{i}" for i in range(1, 8)]
    recovery = [*(f"gap_{i}" for i in range(1, 7)), "post_recovery"]
    evidence = _window_metadata(schedule, {"peak_union": peaks, "recovery_union": recovery})
    assert evidence["peak_union"]["window_start_s"] is None
    assert evidence["peak_union"]["window_duration_h"] == 35
    assert evidence["gap_2"]["event_id"] == evidence["event_2"]["event_id"]

