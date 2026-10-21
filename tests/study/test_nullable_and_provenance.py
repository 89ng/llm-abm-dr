"""Regression counterexamples for the handoff-19 closure round:

nullable final-energy contract, composite-carrier order invariance,
event-union identity validation, modern-H component provenance and
occupancy-None semantics.
"""
from __future__ import annotations

import csv
import gzip
import json

import pytest

from urban_energy.study import equipment as eqmod
from urban_energy.study import thermal_recipes as tr
from urban_energy.study.analysis import _union_pair_rows, aggregate_series
from urban_energy.study.cohort import EngineeringPriors
from urban_energy.study.experiment import _occupancy_at

PRIORS = EngineeringPriors()


def _survey(source, system, dhw="Gas", hp="No", shares=None):
    row = {"energy_source_space_heating": source,
           "space_heating_system": system,
           "energy_source_hot_water": dhw,
           "heat_pumps_has": hp}
    if shares is not None:
        row["space_heating_delivered_heat_shares"] = shares
    return row


def _matched(**over):
    base = {"qb_source_heating": "Gas", "qb_system_heating": "Boiler"}
    base.update(over)
    return base


def test_composite_other_availability_is_order_invariant():
    """A 50/50 Gas/Other mix is unaccountable in both slot orders, and the
    largest-share slot can never flip the measured-energy claim."""
    for source, shares in (("Gas/Other", "0.5/0.5"),
                           ("Other/Gas", "0.5/0.5"),
                           ("Other/Gas", "0.3/0.7"),
                           ("Gas/Other", "0.7/0.3")):
        res = eqmod.resolve_equipment(
            _survey(source, "Boiler/Boiler", shares=shares), _matched(),
            recipe="survey_primary_v1", priors=PRIORS)
        assert res["final_energy_available"] is False, (source, shares)
        assert res["unavailable_reason"], (source, shares)
        assert {c["carrier"] for c in res["carriers"]
                if c["share"] > 0} == {"gas", "other"}
        with pytest.raises(ValueError, match="strict"):
            eqmod.resolve_equipment(
                _survey(source, "Boiler/Boiler", shares=shares), _matched(),
                recipe="survey_primary_v1", priors=PRIORS,
                strict_final_energy=True)


def test_composite_unknown_component_also_order_invariant():
    for source, shares in (("Gas/I don’t know", "0.5/0.5"),
                           ("I don’t know/Gas", "0.5/0.5")):
        res = eqmod.resolve_equipment(
            _survey(source, "Boiler/Boiler", shares=shares), _matched(),
            recipe="survey_primary_v1", priors=PRIORS)
        assert res["final_energy_available"] is False
        assert res["status"] in ("composite_unresolved", "unresolved")


def _write_series(path, rows):
    with gzip.open(path, "wt") as f:
        f.write("household_id,elapsed_s,interval_end_s,heat_kW,"
                "hvac_electric_kW\n")
        for r in rows:
            f.write(",".join(map(str, r)) + "\n")


def test_aggregate_series_averages_known_subset_only(tmp_path):
    """One accountable 2 kW household plus one unaccountable household:
    the mean electricity is 2 kW over the known subset — never 1 kW
    after zero-filling the unknown."""
    arm = tmp_path / "run/no_dr"
    arm.mkdir(parents=True)
    _write_series(arm / "timeseries.csv.gz", [
        ("1", 0, 300, 5.0, 2.0),
        ("2", 0, 300, 3.0, ""),          # unmetered electricity: null
    ])
    tasks = {"t": {"household_ids": ["1", "2"], "scenario_id": "m",
                   "mode": "m"}}
    results = {"t": {"attempt_dir": str(tmp_path / "run"),
                     "no_dr_steps": 1, "with_dr_steps": 1}}
    (tmp_path / "run/with_dr").mkdir()
    _write_series(tmp_path / "run/with_dr/timeseries.csv.gz", [
        ("1", 0, 300, 5.0, 2.0), ("2", 0, 300, 3.0, "")])
    agg = aggregate_series(tasks, results)
    per_t = agg["m", "no_dr"]
    (tkey,) = per_t.keys()
    assert per_t[tkey]["heat_kW"] == pytest.approx(4.0)
    assert per_t[tkey]["hvac_electric_kW"] == pytest.approx(2.0)
    assert per_t[tkey]["hvac_electric_known_n"] == 1
    assert per_t[tkey]["n_households"] == 2


def test_union_row_validates_member_identity():
    def member(window, **over):
        row = {"task_id": "t", "household_id": "1", "scenario_id": "s",
               "mode": "m", "replicate_id": "r0", "variant": "v",
               "window": window,
               "thermal_recipe": "geak2009",
               "thermal_realization_id": "t000",
               "thermal_profile_sha256": "a" * 64,
               "equipment_recipe": "survey_primary_v1",
               "equipment_profile_sha256": "b" * 64,
               "schedule_recipe": "daily_peak_17_22_v1",
               "schedule_profile_sha256": "c" * 64,
               "equipment_scenario": "observed"}
        row.update(over)
        return row

    rows = [member("event_1"), member("event_2")]
    out = _union_pair_rows(rows, {"event_1", "event_2"},
                           {"event_1": 18000, "event_2": 18000})
    assert len(out) == 1
    assert out[0]["thermal_profile_sha256"] == "a" * 64
    assert out[0]["schedule_recipe"] == "daily_peak_17_22_v1"

    rows[1]["thermal_profile_sha256"] = "d" * 64
    with pytest.raises(ValueError, match="disagree on thermal_profile"):
        _union_pair_rows(rows, {"event_1", "event_2"})


def test_union_row_preserves_unavailable_reason():
    def member(window, final, reason):
        return {"task_id": "t", "household_id": "1", "scenario_id": "s",
                "mode": "m", "replicate_id": "r0", "variant": "v",
                "window": window,
                "dr_hvac_final_kWh": final,
                "dr_hvac_final_available": "False" if final is None
                else "True",
                "dr_hvac_final_unavailable_reason": reason,
                "no_dr_hvac_final_kWh": 1.0,
                "no_dr_hvac_final_available": "True"}
    out = _union_pair_rows(
        [member("event_1", None, "carrier 'other' is an accounting "
                "equivalent, not metered final energy"),
         member("event_2", None, "carrier 'other' is an accounting "
                "equivalent, not metered final energy")],
        {"event_1", "event_2"}, {"event_1": 18000, "event_2": 18000})
    assert out[0]["dr_hvac_final_available"] is False
    assert out[0]["dr_hvac_final_kWh"] is None
    assert "accounting equivalent" in out[0]["dr_hvac_final_unavailable_reason"]
    assert out[0]["no_dr_hvac_final_kWh"] == 2.0


def test_modern_h_component_marks_extrapolation():
    """A positive-share 2006-2010 component carries the modern-default
    H signature even when the aggregate row H is diluted by older mass."""
    from urban_energy.study.cohort import thermal_record
    thermal = {"1": thermal_record(
        {"household_id": "1", "floor_area_m2": "80",
         "qb_thermal_specific_capacity_Wh_m2_K": "120",
         "qb_thermal_transmittance_signature_kW_m2_K": "0.0016087211740041",
         "qb_power_heating_signature_kW": "8", "qb_area_era_m2": "200",
         "qb_solar_gain_factor_signature_m2": "0",
         "qb_source_heating": "Gas", "qb_system_heating": "Boiler",
         "qb_egid": "884717/280073891"},
        PRIORS)}
    ctx = {"1": {"building_id": "884717/280073891",
                 "canonical_building_id": "884717/280073891",
                 "row_evidence": {
                     "qb_thermal_transmittance_signature_kW_m2_K":
                         "0.0016087211740041"},
                 "components": tr.building_components(
                     {"selected_id_class": "I/I",
                      "selected_use_ratio": "0.654/0.346"},
                     {"qb_period": "1946-1960/2006-2010"}),
                 "source_record": {}}}
    profile = tr.freeze_thermal_profile(
        recipe="geak2009", thermal_seed=1, realization_id="t000",
        household_ids=["1"], thermal_by_hid=thermal, building_context=ctx)
    entry = profile["households"]["1"]
    assert entry["h_period_extrapolation"] is True
    assert any(c["period_raw"] == "2006-2010" and c["ratio"] > 0
               for c in entry["h_component_provenance"])


def test_pre1990_component_stays_unflagged():
    from urban_energy.study.cohort import thermal_record
    thermal = {"1": thermal_record(
        {"household_id": "1", "floor_area_m2": "80",
         "qb_thermal_specific_capacity_Wh_m2_K": "120",
         "qb_thermal_transmittance_signature_kW_m2_K": "0.00191",
         "qb_power_heating_signature_kW": "8", "qb_area_era_m2": "200",
         "qb_solar_gain_factor_signature_m2": "0",
         "qb_source_heating": "Gas", "qb_system_heating": "Boiler",
         "qb_egid": "x"},
        PRIORS)}
    ctx = {"1": {"building_id": "x",
                 "canonical_building_id": "x",
                 "row_evidence": {
                     "qb_thermal_transmittance_signature_kW_m2_K":
                         "0.00191"},
                 "components": tr.building_components(
                     {"selected_id_class": "I/I",
                      "selected_use_ratio": "0.5/0.5"},
                     {"qb_period": "<1919/1961-1970"}),
                 "source_record": {}}}
    profile = tr.freeze_thermal_profile(
        recipe="geak2009", thermal_seed=1, realization_id="t000",
        household_ids=["1"], thermal_by_hid=thermal, building_context=ctx)
    assert profile["households"]["1"]["h_period_extrapolation"] is False


def test_occupancy_none_stays_none_and_missing_is_not_home_default(tmp_path):
    obs = tmp_path / "trace"
    obs.mkdir()
    with (obs / "observations.jsonl").open("w") as f:
        f.write(json.dumps({
            "elapsed_s": 100,
            "persons": [{"household_id": "1", "presence": None},
                        {"household_id": "2", "presence": True},
                        {"household_id": "3"}]}) + "\n")
    occupied = _occupancy_at(tmp_path, [100], ["1", "2", "3"])
    assert occupied[(100, "1")] is None      # explicit null -> unknown
    assert occupied[(100, "2")] is True
    assert occupied.get((100, "3")) is None  # absent field -> unknown, not True
