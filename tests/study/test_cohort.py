"""Study-boundary regressions: real units, selection and paired references."""
import csv
import json
import math
from copy import deepcopy
from types import SimpleNamespace

import pytest
import yaml

from urban_energy.contracts.scenario import ScenarioConfig
from urban_energy.parameters.thermal import params_from_scenario
from urban_energy.study.cohort import (
    APPLIANCE_COLS, HOUSEHOLD_FILE, TRACE_FILE, WEATHER_FILE,
    EngineeringPriors, audit_cohort, build_run_config, study_windows,
    select_representative_households, thermal_record,
)
from urban_energy.simulation.runner import load_wiring


def thermal_row(hid="0", **overrides):
    return {"household_id":hid,"floor_area_m2":"100",
        "qb_thermal_specific_capacity_Wh_m2_K":"90",
        "qb_thermal_transmittance_signature_kW_m2_K":"0.0015",
        "qb_area_era_m2":"1000","qb_power_heating_signature_kW":"50",
        "qb_source_heating":"Oil","qb_system_heating":"Boiler",
        "qb_solar_gain_factor_signature_m2":"0.05","qb_egid":"prototype-1",**overrides}


@pytest.fixture
def data_root(tmp_path):
    hh=tmp_path/"raw/households";hh.mkdir(parents=True)
    rows=[thermal_row(),thermal_row("1"),thermal_row("2",floor_area_m2=""),thermal_row("3")]
    with (hh/HOUSEHOLD_FILE).open("w",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=rows[0]);writer.writeheader();writer.writerows(rows)
    fields=["household_id","time","interval_minutes","occupancy","sleeping","total_kw",*APPLIANCE_COLS]
    with (hh/TRACE_FILE).open("w",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader()
        for hid in ("0","1","2"):
            for i in range(96):
                writer.writerow({"household_id":hid,"time":f"{i//4:02d}:{i%4*15:02d}",
                    "interval_minutes":15,"occupancy":1,"sleeping":int(i<24),
                    "total_kw":"" if hid=="1" and i==1 else .2,
                    **{c:0 for c in APPLIANCE_COLS}})
    weather=tmp_path/"raw/weather";weather.mkdir()
    (weather/WEATHER_FILE).write_text("audit-hash-only-fixture")
    return tmp_path


def frozen(hid="0"):
    person={"person_id":"p"+hid,"household_id":hid,"T_pref_C":20.,
        "comfort_low_C":19.,"comfort_high_C":22.,"trait_source":"frozen_test"}
    return SimpleNamespace(scenario_person=person,
        policy_profile={"kind":"resident_traits",**person})


def test_thermal_mapper_units_building_allocation_and_emitter_design():
    rec=thermal_record(thermal_row())
    assert rec["C_J_K"]==90*100*3600
    assert rec["UA_W_K"]==150
    assert rec["heating_capacity_W"]==5000
    assert rec["capacity_area_share"]==.1
    assert rec["carriers"][0]["carrier"]=="oil"
    assert rec["carriers"][0]["efficiency"]==.85
    e=rec["emitter"]
    flowcap=e["max_flow_kg_s"]*4186
    design_heat=flowcap*(-math.expm1(-e["ua_emitter_W_K"]/flowcap))*(52-20)
    assert design_heat==pytest.approx(5000)


def test_unknown_composite_stays_out_of_electricity_and_missing_area_is_explicit():
    unknown=thermal_record(thermal_row(qb_source_heating="Oil/Gas"))
    assert unknown["carriers"][0]["carrier"]=="unknown"
    assert "not_measured_final_energy" in unknown["carriers"][0]["provenance"]
    fallback=thermal_record(thermal_row(qb_area_era_m2="0"))
    assert fallback["heating_capacity_W"]==8000
    assert fallback["capacity_area_share"] is None
    assert "80.0W/m2" in fallback["heating_capacity_source"]


def test_strict_audit_excludes_unknown_load_and_preserves_supplied_aggregate(data_root,tmp_path):
    audit=audit_cohort(data_root,tmp_path/"audit")
    s=audit["summary"]
    assert s["candidate_households"]==4
    assert s["thermal_mapped_households"]==3
    assert s["eligible_ids"]==["0"]
    assert s["trajectory_totals"]["missing_total_kw"]==1
    assert s["trajectory_totals"]["aggregate_equal_appliance_rows"]==0
    assert s["trajectory_totals"]["aggregate_sum_kWh"]==pytest.approx((96*3-1)*.2*.25)
    assert s["trajectory_totals"]["appliance_sum_kWh"]==0
    assert s["reused_egids"]==1
    assert select_representative_households(audit,24)==["0"]
    assert (tmp_path/"audit/cohort_methods.md").exists()


def test_known_absence_of_heating_excluded_after_thermal_trace_screen(data_root):
    path=data_root/"raw/households"/HOUSEHOLD_FILE
    with path.open(newline="") as stream:
        rows=list(csv.DictReader(stream))
    rows[0]["qb_system_heating"]="No heat generator"
    with path.open("w",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=rows[0]);writer.writeheader();writer.writerows(rows)
    audit=audit_cohort(data_root)
    assert audit["summary"]["thermal_and_trajectory_eligible_households"]==1
    assert audit["summary"]["eligible_households"]==0
    assert "equipment:no_heat_generator" in audit["records"][0]["exclusion_reasons"]
    with pytest.raises(ValueError,match="equipment:no_heat_generator"):
        build_run_config(["0"],[frozen()],"ideal_room_tracking","r000",data_root,
            data_root=data_root)


@pytest.mark.parametrize("mode",["ideal_room_tracking","wcc_fixed_terminal","wcc_proportional_terminal","wcc_hysteresis_terminal"])
def test_scenario_loads_same_frozen_comfort_and_physical_permissions(data_root,tmp_path,mode):
    profile=frozen()
    config=build_run_config(["0"],[profile],mode,"r000",tmp_path,data_root=data_root)
    path=tmp_path/(mode+".yaml");path.write_text(yaml.safe_dump(config))
    scenario,wiring=load_wiring(path)
    assert scenario.persons[0].T_pref_C==profile.policy_profile["T_pref_C"]
    assert scenario.persons[0].comfort_low_C==profile.policy_profile["comfort_low_C"]
    assert scenario.persons[0].comfort_high_C==profile.policy_profile["comfort_high_C"]
    params=params_from_scenario(scenario,household_overrides=wiring["household_overrides"])
    actions=[a.value for a in params.capabilities().household_actions["0"]]
    assert ("request_local_setpoint" in actions)==(mode!="wcc_fixed_terminal")
    assert "accept_dr" not in actions
    assert "accept_dr" in [a.value for a in scenario.permissions["p0"]]
    assert not params.buildings
    assert not scenario.households[0].building_group_verified
    assert scenario.weather.epw_path.endswith(WEATHER_FILE)
    assert wiring["weather"]["solar"]=="off"
    assert wiring["source"]["tile_days"]==10
    assert scenario.calendar_start=="2025-01-08T00:00:00+01:00"


def test_pairing_only_changes_offer_and_warmup_stays_on_same_calendar(data_root,tmp_path):
    kwargs=dict(household_ids=["0"],frozen_profiles=[frozen()],equipment_mode="ideal_room_tracking",
        replicate_id="r003",output_dir=tmp_path,data_root=data_root)
    dr=build_run_config(**kwargs,dr_enabled=True)
    no=build_run_config(**kwargs,dr_enabled=False)
    expected=deepcopy(dr);expected["closed_loop"]["dr_events"]=[]
    assert no==expected
    long=build_run_config(**kwargs,warmup_days=14)
    assert long["scenario"]["calendar_start"]=="2025-01-01T00:00:00+01:00"
    assert study_windows()["event_start_s"]==7*86400+18*3600
    assert study_windows()["recovery_end_s"]-study_windows()["event_end_s"]==52*3600


def test_bad_reference_or_nonconserving_grid_rejected(data_root,tmp_path):
    profile=frozen();profile.policy_profile["comfort_low_C"]=18.
    kwargs=dict(household_ids=["0"],frozen_profiles=[profile],equipment_mode="ideal_room_tracking",
        replicate_id="r000",output_dir=tmp_path,data_root=data_root)
    with pytest.raises(ValueError,match="reference mismatch"):
        build_run_config(**kwargs)
    with pytest.raises(ValueError,match="divide900s"):
        build_run_config(**kwargs,decision_check_s=600)
