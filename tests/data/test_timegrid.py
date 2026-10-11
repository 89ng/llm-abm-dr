"""D05: interval-overlap resampling conserves energy and durations."""
from __future__ import annotations

import pytest

from urban_energy.behavior.adapters.timegrid import (
    IntervalValue,
    resample_bin,
    resample_intervals,
)


def test_numeric_900_to_300_conserves_energy() -> None:
    src = [IntervalValue(0, 900, 1.0), IntervalValue(900, 1800, 0.5),
           IntervalValue(1800, 2700, 2.0)]
    out = resample_intervals(src, 300, 0, 9, "numeric")
    vals = [r.value for r in out]
    assert vals == [1.0] * 3 + [0.5] * 3 + [2.0] * 3
    src_e = sum(v.value * (v.end_s - v.start_s) for v in src)
    out_e = sum(r.value * (r.end_s - r.start_s) for r in out)
    assert out_e == pytest.approx(src_e)


def test_numeric_non_multiple_boundary() -> None:
    # 600 s cells onto a 300 s grid shifted by 150 s: energy still conserved
    src = [IntervalValue(0, 600, 1.0), IntervalValue(600, 1200, 0.0)]
    out = resample_intervals(src, 300, 150, 3, "numeric")
    assert out[0].value == pytest.approx(1.0)
    assert out[1].value == pytest.approx(0.5)
    src_e = sum(v.value * (v.end_s - v.start_s) for v in src)
    out_e = sum((r.value or 0.0) * (r.end_s - r.start_s) for r in out)
    # covered region [150,1050) only; energy there must equal source overlap
    expected = 1.0 * (600 - 150) + 0.0 * (1050 - 600)
    assert out_e == pytest.approx(expected)


def test_numeric_partial_coverage_is_unknown_not_zero() -> None:
    src = [IntervalValue(0, 300, 2.0)]
    out = resample_intervals(src, 300, 0, 2, "numeric")
    assert out[0].value == 2.0
    assert out[1].value is None and out[1].coverage == 0.0
    # half-covered bin -> None with coverage fraction, never zero-filled
    out2 = resample_intervals(src, 600, 0, 1, "numeric")
    assert out2[0].value is None and out2[0].coverage == pytest.approx(0.5)


def test_categorical_no_interpolation_majority_wins() -> None:
    src = [IntervalValue(0, 900, "sleep"), IntervalValue(900, 1800, "work_away")]
    out = resample_intervals(src, 300, 0, 6, "categorical")
    assert [r.value for r in out] == ["sleep"] * 3 + ["work_away"] * 3
    # split bin: dominant share wins
    r = resample_bin(src, 600, 1200, "categorical")
    assert r.value == "sleep"  # 300s sleep vs 300s work -> earliest wins tie
    r = resample_bin(src, 600, 1300, "categorical")
    assert r.value == "work_away"  # 400s work > 300s sleep


def test_boolean_occupancy_duration_conserved() -> None:
    src = [IntervalValue(0, 900, True), IntervalValue(900, 1800, False),
           IntervalValue(1800, 2700, True)]
    out = resample_intervals(src, 300, 0, 9, "boolean")
    occ_s_src = sum((v.end_s - v.start_s) for v in src if v.value)
    occ_s_out = sum((r.end_s - r.start_s) for r in out if r.value)
    assert occ_s_out == occ_s_src == 1800
