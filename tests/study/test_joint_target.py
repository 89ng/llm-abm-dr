from dataclasses import replace

import numpy as np
import pytest

from urban_energy.study.joint_target import (
    EVENT_START, RECOVERY_END, Candidate, attribution, frontier, outcome_metrics, run, select_target, write_csv,
)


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


def test_fixed_window_fixture_writes_comparable_results(tmp_path):
    appliance = tmp_path / "inputs"
    thermal = tmp_path / "thermal"
    output = tmp_path / "results"
    appliance.mkdir()
    thermal.mkdir()
    quarter_hours = np.arange(EVENT_START, RECOVERY_END, np.timedelta64(15, "m"))
    hours = np.arange(EVENT_START, RECOVERY_END, np.timedelta64(1, "h"))
    options, roster, thermal_options, hourly = [], [], [], []
    for number in range(1, 17):
        hid = str(number)
        variant = f"{hid}:a00"
        known = number != 3
        options.append(dict(household_id=hid, variant_id=variant, is_baseline=True, is_voluntary=True,
                            household_size=2, event_private_group_count=0, qualifying_private_group_count=0,
                            eligible_private_group_count=0, private_group_statuses_json="{}", actions_json="[]"))
        roster.append(dict(household_id=hid, household_members=2, hvac_electric_known=known,
                           target_eligibility_reason="toy"))
        for mode in ("none", "voluntary"):
            key = dict(household_id=hid, variant_id=variant, thermal_option_id=mode)
            thermal_options.append(dict(**key, event_hvac_kwh_e=0 if known else None,
                                        recovery_hvac_kwh_e=0 if known else None,
                                        event_occupied_cold_kh=0, event_occupied_hot_kh=0,
                                        recovery_occupied_cold_kh=0, recovery_occupied_hot_kh=0))
            hourly.extend(dict(**key, timestamp=str(stamp), hvac_kwh_e=0 if known else None, hvac_kwh_th=0)
                          for stamp in hours)
    power = np.full((16, len(quarter_hours), 2), 200.0)
    np.savez(appliance / "appliance_profiles.npz", timestamps=quarter_hours.astype(str), values=power,
             channels=["private_meter_w", "outside_meter_w"], variant_id=[row["variant_id"] for row in options])
    write_csv(appliance / "appliance_options.csv", options)
    write_csv(thermal / "thermal_households.csv", roster)
    write_csv(thermal / "thermal_options.csv", thermal_options)
    write_csv(thermal / "thermal_hourly.csv", hourly)
    (thermal / "thermal_manifest.json").write_text("{}")
    rows = run(appliance, thermal, output)
    assert rows[0]["gross_baseline_kwh"] == pytest.approx(1)
    assert rows[0]["target_kwh"] == pytest.approx(0.1)
    assert rows[2]["target_mode"] == "not_applicable"
    assert rows[2]["voluntary_private_wet_reduction_kwh"] == 0
    assert (output / "manifest.json").is_file()
    assert "0 of 15 households" in (output / "report.md").read_text(encoding="utf-8")
