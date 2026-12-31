"""Analytic exposure, crossing, masking and temporal alignment checks."""

import pytest

from urban_energy.comfort import ComfortEvaluator, ComfortSegment, PersonComfortProfile
from urban_energy.study.comfort_metrics import (
    TemperatureSegment,
    habitual_evening_temperatures,
    paired_evening_metrics,
    stated_tolerance,
)

H = 3600


def evaluator(low=19):
    ev = ComfortEvaluator()
    ev.reset([PersonComfortProfile(person_id="p", household_id="h", low_C=low, high_C=22)])
    return ev


def segment(a, b, present=True, **kwargs):
    return ComfortSegment(
        household_id="h",
        t_start_C=a,
        t_end_C=b,
        household_occupied=present,
        dt_s=kwargs.pop("dt_s", 900),
        **kwargs,
    )


def test_away_resets_streak_but_not_exposure():
    ev = evaluator()
    state = {}
    for present, expected in zip([True, False, True], [900, 0, 900]):
        state = ev.advance(state, [segment(18, 18, present)])
        assert state["p"].continuous_discomfort_s == expected == ev.continuous_discomfort_s("p")
    assert state["p"].uncomfortable_occupied_s == 1800
    assert ev.normative_exposure("p").c19_Kh == 0.5


@pytest.mark.parametrize("a,b,polarity", [(18, 23, "cold"), (23, 18, "hot")])
def test_polarity_survives_checkpoint_and_crossings(a, b, polarity):
    ev = evaluator()
    state = ev.advance({}, [segment(a, a)])
    assert state["p"].continuous_discomfort_s == 900
    snapshot = ev.snapshot()
    assert snapshot["internal"]["p"]["polarity"] == polarity
    recovered = ComfortEvaluator()
    recovered.restore(snapshot)
    state = recovered.advance(state, [segment(a, b)])
    assert state["p"].continuous_discomfort_s == 180
    state = recovered.advance(state, [segment(b, b)])
    assert state["p"].continuous_discomfort_s == 1080
    state = recovered.advance(state, [segment(a, a)])
    assert state["p"].continuous_discomfort_s == 900
    assert recovered.normative_exposure("p").c19_Kh == pytest.approx(0.525 if a == 18 else 0.275)


def test_normative_is_independent_of_personal_band_and_clips_at_window_edges():
    ev = evaluator(low=14)
    state = ev.advance(
        {},
        [
            segment(15, 21, dt_s=3 * H, local_start_s=16 * H, t_mass_start_C=19, t_mass_end_C=25),
            segment(18, 18, dt_s=2 * H, local_start_s=22 * H, t_mass_start_C=20, t_mass_end_C=20),
        ],
    )
    assert state["p"].occupied_cold_degree_hours == 0
    exposure = ev.normative_exposure("p")
    assert exposure.c19_Kh == pytest.approx(2)
    assert exposure.c20_Kh == pytest.approx(4.25)
    assert exposure.operative_c19_Kh == 0
    assert exposure.operative_c20_Kh == pytest.approx(1.25)
    assert evaluator().normative_exposure("p").operative_c19_Kh is None


def seg(start, end, a, b, target=21, present=True, mass=None):
    return TemperatureSegment(start * H, end * H, a, b, present, target, mass, mass)


def test_union_grid_and_tolerance_bounds():
    baseline = [seg(16, 17.5, 20, 20), seg(17.5, 21.25, 20, 20), seg(21.25, 24, 20, 20)]
    arm = [seg(16, 20, 21, 17, 19.5), seg(20, 23, 17, 20)]
    result = paired_evening_metrics(baseline, arm, tolerance=stated_tolerance("1-2°C / 2-4°F"))
    assert result.baseline_cold_Kh == 0
    assert result.arm_cold_Kh == result.delta_cold_Kh == pytest.approx(4)
    assert result.service_Kh == pytest.approx(9)
    assert result.tail_service_Kh == pytest.approx(7)
    assert result.f_tail == pytest.approx(7 / 9)
    assert result.stated_excess_lower_Kh == pytest.approx(1)
    assert result.stated_excess_upper_Kh == pytest.approx(4)
    assert result.setpoint_violation_possible and not result.setpoint_violation_certain
    assert paired_evening_metrics(baseline, baseline).f_tail is None
    assert paired_evening_metrics(arm, baseline).delta_cold_Kh == pytest.approx(-4)
    with pytest.raises(ValueError, match="gaps"):
        paired_evening_metrics(baseline[:-1], arm)


def test_distinct_reference_and_zero_crossings():
    # T_B - T_a crosses zero at 20. The reference mask cuts through the triangle.
    b = [seg(17, 23, 17, 23, present=False, mass=20)]
    a = [seg(17, 23, 20, 20, mass=20)]
    ref = [seg(17, 21.5, 0, 0), seg(21.5, 23, 0, 0, present=False)]
    assert paired_evening_metrics(b, a).service_Kh == 0
    r = paired_evening_metrics(b, a, reference=ref)
    assert r.service_Kh == pytest.approx(1.125)
    assert r.f_tail == 1 and r.delta_cold_Kh == pytest.approx(-2)
    op = paired_evening_metrics(b, a, reference=ref, threshold_C=20, operative=True)
    assert op.service_Kh == pytest.approx(0.5625)
    assert op.baseline_cold_Kh == pytest.approx(2.25)
    with pytest.raises(ValueError, match="mass"):
        paired_evening_metrics(a, ref, operative=True)


@pytest.mark.parametrize(
    "raw,evening,bounds",
    [
        ("0°C / 0°F", None, (0, 0)),
        ("1–2°C", None, (1, 2)),
        ("3-4°C / 5-7°F", None, (3, 4)),
        (">4°C", None, (4, None)),
        ("More than 4°C / 7°F", None, (4, None)),
        ("3-4°C", "Never", (0, 0)),
        (None, "Never", (0, 0)),
    ],
)
def test_stated_ranges(raw, evening, bounds):
    t = stated_tolerance(raw, evening)
    assert (t.minimum_K, t.maximum_K) == bounds
    assert stated_tolerance("I dont know") is None
    r = paired_evening_metrics([seg(17, 23, 21, 21)], [seg(17, 23, 16, 16)], tolerance=t)
    assert r.stated_excess_upper_Kh == (5 - bounds[0]) * 6
    assert r.stated_excess_lower_Kh == (None if bounds[1] is None else (5 - bounds[1]) * 6)
    assert not r.setpoint_violation_possible


def test_pre_intervention_observations_only():
    history = [
        seg(16, 18, 17, 21),
        seg(18, 19, 19, 19, present=False),
        seg(41, 41.5, 22, 22),
        seg(41.5, 42, 22, 22),
        seg(42, 43, 0, 0),
    ]
    usual = habitual_evening_temperatures(history, before_s=42 * H)
    assert usual[17] == 21
    assert all(usual[h] is None for h in range(18, 23))
