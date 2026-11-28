from dataclasses import replace

import pytest

from urban_energy.study.joint_target import Candidate, attribution, frontier, outcome_metrics, select_target


@pytest.fixture
def baseline():
    return Candidate("baseline", "none", 9.0, 12.0, 4.0, 1.0, 1.0, 3.0, 0.5, 0.0, 0.0, (), {})


def test_gross_target_and_shared_meter_exclusion(baseline):
    shared = replace(baseline, variant="shared", outside_event=0.0)
    choice = replace(baseline, variant="wet", private_event=8.5, heat_event=0.8)
    target, selected, status = select_target(baseline, [shared, choice])
    assert (target, selected, status) == (1.0, choice, "shortfall")
    assert outcome_metrics(baseline, selected, target)["deficit_kwh"] == pytest.approx(0.3)


def test_missing_and_zero_baselines_are_inapplicable(baseline):
    assert select_target(replace(baseline, heat_event=None), []) == (None, None, "unknown_baseline")
    assert select_target(replace(baseline, private_event=0, heat_event=0), []) == (None, None, "zero_baseline")


def test_quota_precedes_burden_and_hot_cold_costs_do_not_cancel(baseline):
    near_miss = replace(baseline, variant="near", private_event=8.1)
    wet = replace(baseline, variant="wet", private_event=7.7, delay=30.0)
    heat = replace(baseline, thermal="target_1", private_event=8.0, cold=0.0, hot=0.1)
    assert select_target(baseline, [near_miss, heat, wet]) == (1.0, wet, "met")
    assert set(item.key for item in frontier(baseline, [near_miss, heat, wet])) == {
        near_miss.key, heat.key, wet.key,
    }


def test_attribution_and_full_horizon_recovery(baseline):
    wet = replace(baseline, variant="wet", private_event=7.0, heat_event=1.2, private_recovery=14.0)
    heat = replace(baseline, thermal="target_1", heat_event=0.4, heat_recovery=3.4)
    both = replace(wet, thermal=heat.thermal, heat_event=0.5, heat_recovery=3.5)
    options = {item.key: item for item in (baseline, wet, heat, both)}
    effects = attribution(options, baseline, both)
    assert effects["wet_only_hvac_gain_effect_kwh"] == pytest.approx(-0.2)
    assert effects["thermal_only_hvac_electric_reduction_kwh"] == pytest.approx(0.6)
    assert effects["wet_thermal_interaction_kwh"] == pytest.approx(0.1)
    metrics = outcome_metrics(baseline, both, 1.0)
    assert metrics["achieved_kwh"] == 2.5
    assert metrics["gross_recovery_increment_kwh"] == 2.5
    assert metrics["gross_event_plus_recovery_reduction_kwh"] == 0.0


def test_recovery_exposure_affects_quota_choice(baseline):
    substantial_tail = replace(baseline, thermal="target_1", heat_event=0,
                               row={"recovery_occupied_cold_kh": "0.75"})
    short_exposure = replace(baseline, variant="wet", private_event=8, cold=0.7, delay=20)
    assert select_target(baseline, [substantial_tail, short_exposure]) == (1.0, short_exposure, "met")
