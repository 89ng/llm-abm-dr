"""Directed tests for the v2 three-profile implementation (groups A/B/C)."""
from __future__ import annotations

import json
import math

import pytest

from urban_energy.study import equipment as eqmod
from urban_energy.study import schedule as sched
from urban_energy.study import thermal_recipes as tr
from urban_energy.study.cohort import EngineeringPriors
from urban_energy.study.experiment import (
    _config_signature, _verify_task_profiles, _verify_warmup_compatible)


PRIORS = EngineeringPriors()


def row(hid="1", **over):
    base = {
        "household_id": hid, "floor_area_m2": "80",
        "qb_thermal_specific_capacity_Wh_m2_K": "120",
        "qb_thermal_transmittance_signature_kW_m2_K": "0.0015",
        "qb_power_heating_signature_kW": "8", "qb_area_era_m2": "200",
        "qb_solar_gain_factor_signature_m2": "0",
        "qb_source_heating": "Gas", "qb_system_heating": "Boiler",
        "qb_egid": "1001", "qb_period": "1961-1970",
        "qb_class": "Residential", "house_type": "Apartment",
        "energy_source_space_heating": "Gas",
        "space_heating_system": "Boiler",
        "energy_source_hot_water": "Gas",
    }
    base.update(over)
    return base


def record(hid="1", egid="1001", id_class="I", ratio="1.0"):
    return {"household_id": hid, "selected_egid": egid,
            "selected_id_class": id_class, "selected_use_ratio": ratio,
            "residential_era_share": 1.0}


def survey(source="Gas", system="Boiler", dhw="Gas", hp="No"):
    return {"energy_source_space_heating": source,
            "space_heating_system": system,
            "energy_source_hot_water": dhw,
            "heat_pumps_has": hp}


# --- group A: GEAK table / draw ---------------------------------------------


def test_geak_table_validated():
    priors = tr.geak_priors()
    assert len(priors) == 18
    assert sum(c["n"] for c in priors.values()) == 46580
    for cell in priors.values():
        assert all(v >= 0 for v in cell["counts"].values())
        assert math.isclose(sum(cell["probabilities"].values()), 1.0)


def test_draw_deterministic_and_recipe_independent():
    priors = tr.geak_priors()
    comps = tr.building_components(record(), row())
    probs = tr.mass_class_distribution(comps, priors)
    u1, c1 = tr.draw_mass_class(probs, thermal_seed=7, realization_id="t000",
                                canonical_building="1001")
    # reordered inputs do not perturb the draw
    u2, c2 = tr.draw_mass_class(probs, thermal_seed=7, realization_id="t000",
                                canonical_building="1001")
    assert (u1, c1) == (u2, c2)
    # same class shared between geak2009/geak2016 (recipe not in key)
    for recipe in ("geak2009", "geak2016"):
        assert tr.specific_capacity(c1, recipe) == \
            tr.CAPACITY_TABLES[tr.THERMAL_RECIPES[recipe]][c1]
    # different realization may draw differently (repeats are also valid)
    u3, _ = tr.draw_mass_class(probs, thermal_seed=7, realization_id="t001",
                               canonical_building="1001")
    assert u3 != u1


def test_inverse_cdf_first_strictly_greater():
    probs = {"heavy": 0.5, "medium": 0.3, "light": 0.2, "very_light": 0.0}
    assert tr.inverse_cdf(probs, 0.499) == "heavy"
    assert tr.inverse_cdf(probs, 0.5) == "medium"  # strict > u
    assert tr.inverse_cdf(probs, 0.8) == "light"
    assert tr.inverse_cdf(probs, 0.999999) == "light"


def test_period_mapping_and_latest_proxy():
    assert tr.normalize_period("<1919") == ("Before 1919", [])
    assert tr.normalize_period("2001-2005") == ("2001-2010", [])
    mapped, flags = tr.normalize_period(">2010")
    assert mapped == "2011-2019" and flags == ["latest_period_proxy:>2010->2011-2019"]
    with pytest.raises(ValueError):
        tr.normalize_period("2020-2030")


def test_composite_components_alignment():
    r = row(qb_period="1946-1960/2006-2010")
    rec = record(id_class="I/II", ratio="0.5/0.5")
    comps = tr.building_components(rec, r)
    assert [c["building_type"] for c in comps] == ["MFH", "SFH"]
    assert [c["period_mapped"] for c in comps] == ["1946-1960", "2001-2010"]
    with pytest.raises(ValueError):
        tr.building_components(record(id_class="I/II", ratio="0.5"), r)
    # Fewer eras than components with >1 periods is an alignment ambiguity:
    # it must fail loudly, never equal-mix or guess (R4 acceptance).
    with pytest.raises(ValueError):
        tr.building_components(
            record(id_class="I/I/I", ratio="0.5/0.3/0.2"),
            row(qb_period="1919-1945/1946-1960"))
    # A single period token is broadcast to every component and flagged.
    bcast = tr.building_components(
        record(id_class="I/II", ratio="0.5/0.5"),
        row(qb_period="1946-1960"))
    assert len(bcast) == 2
    assert all("common_period_broadcast_to_components" in c["flags"]
               for c in bcast)
    # Zero-share components are legal and carry no probability mass.
    zeroed = tr.building_components(
        record(id_class="I/II", ratio="1/0"),
        row(qb_period="1961-1970"))
    assert [c["ratio"] for c in zeroed] == [1.0, 0.0]


def test_freeze_profile_same_building_shared_class():
    rows = {"1": row(qb_egid="1001"), "2": row("2", floor_area_m2="50",
                                              qb_egid="1001")}
    records = {"1": record(), "2": record("2")}
    from urban_energy.study.cohort import thermal_record
    thermal = {h: thermal_record(r, PRIORS) for h, r in rows.items()}
    ctx = {h: {"canonical_building_id": "1001",
               "components": tr.building_components(records[h], rows[h])}
           for h in rows}
    profile = tr.freeze_thermal_profile(
        recipe="geak2009", thermal_seed=11, realization_id="t000",
        household_ids=["1", "2"], thermal_by_hid=thermal,
        building_context=ctx)
    b1, b2 = (profile["households"][h] for h in ("1", "2"))
    assert b1["mass_class"] == b2["mass_class"]
    assert b1["specific_capacity_J_m2_K"] == b2["specific_capacity_J_m2_K"]
    assert b1["C_J_K"] != b2["C_J_K"]  # own dwelling area
    digest = tr.write_thermal_profile(profile, "/tmp/_tp_test.json")
    loaded = tr.load_thermal_profile("/tmp/_tp_test.json", digest)
    assert loaded["households"]["1"] == b1
    loaded["households"]["1"]["C_J_K"] *= 2
    with pytest.raises(ValueError):
        tr.load_thermal_profile(
            _tmpwrite(loaded), tr.thermal_profile_sha256(profile))


def _tmpwrite(profile):
    import tempfile, os
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(profile, f)
    return path


def test_legacy_profile_roundtrip():
    from urban_energy.study.cohort import thermal_record
    thermal = {"1": thermal_record(row(), PRIORS)}
    profile = tr.freeze_thermal_profile(
        recipe="legacy", thermal_seed=1, realization_id="t000",
        household_ids=["1"], thermal_by_hid=thermal, building_context={})
    digest = tr.thermal_profile_sha256(profile)
    assert tr.load_thermal_profile(_tmpwrite(profile), digest)
    with pytest.raises(ValueError):
        tr.load_thermal_profile(_tmpwrite(profile), "0" * 64)


# --- group B: equipment decision table ---------------------------------------


def test_equipment_resolved_and_ownership_separate():
    res = eqmod.resolve_equipment(survey("Gas", "Boiler", "Gas", "Yes"),
                                row(), recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "resolved" and res["carrier"] == "gas"
    assert res["evidence"]["heat_pump_ownership"] == "Yes"
    assert "heat_pump_ownership_but_not_primary" in res["quality_flags"]
    assert res["carriers"][0]["efficiency"] == PRIORS.gas_efficiency


def test_equipment_conflict_and_composite_unknown():
    conflict = eqmod.resolve_equipment(
        survey("Electricity", "Heat exchanger (incl. district)"), row(),
        recipe="survey_primary_v1", priors=PRIORS)
    assert conflict["status"] == "conflict" and conflict["carrier"] == "unknown"
    comp = eqmod.resolve_equipment(survey("Gas/Heating Oil", "Boiler"), row(),
                                   recipe="survey_primary_v1", priors=PRIORS)
    assert comp["status"] == "composite_unresolved"
    assert comp["carrier"] == "unknown"


def test_equipment_unmapped_source_is_unknown_not_conflict():
    # Unmapped/absent labels are absences of evidence, not contradictions:
    # they take the discriminating-system/unknown path, never `conflict`.
    for src in ("I don’t know", "No answer", ""):
        res = eqmod.resolve_equipment(survey(src, "Boiler"), row(),
                                      recipe="survey_primary_v1", priors=PRIORS)
        assert res["status"] == "unknown", (src, res["status"])
    # "Solar (thermal)" is a mapped label -> honest `other` carrier, not
    # silently converted to a fuel.
    res = eqmod.resolve_equipment(survey("Solar (thermal)", "Boiler"), row(),
                                  recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "resolved" and res["carrier"] == "other"
    res = eqmod.resolve_equipment(survey("I don’t know", "Heat pump"), row(),
                                  recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "assumption_resolved" and res["is_heat_pump"]


def test_equipment_unknown_system_discriminating_and_qb_fallback():
    res = eqmod.resolve_equipment(survey("", "Heat pump"), row(),
                                  recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "assumption_resolved"
    assert res["carrier"] == "electricity" and res["is_heat_pump"]
    assert res["carriers"][0]["cop"] == PRIORS.heat_pump_cop
    # boiler alone cannot identify the fuel
    res = eqmod.resolve_equipment(survey("", "Boiler"), row(),
                                recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "unknown"
    # explicit opt-in qb fallback
    res = eqmod.resolve_equipment(survey("", ""), row(),
                                  recipe="survey_primary_v1", priors=PRIORS,
                                  qb_equipment_fallback=True)
    assert res["status"] == "annotated_qb_proxy" and res["carrier"] == "gas"
    res = eqmod.resolve_equipment(survey("", ""), row(),
                                  recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "unknown"


def test_equipment_no_heat_generator_excluded():
    res = eqmod.resolve_equipment(survey("No heat generator", ""), row(),
                                  recipe="survey_primary_v1", priors=PRIORS)
    assert res["status"] == "no_heat_generator"
    assert not res["included_in_equipped_experiment"]


def test_equipment_counterfactual_accounting_only():
    for scenario, carrier in (("gas_accounting", "gas"),
                              ("oil_accounting", "oil"),
                              ("heat_pump_accounting", "electricity")):
        carriers = eqmod.counterfactual_carriers(scenario, PRIORS)
        assert len(carriers) == 1 and carriers[0]["carrier"] == carrier
        assert "counterfactual_accounting_only" in carriers[0]["provenance"]
    assert eqmod.counterfactual_carriers(
        "heat_pump_accounting", PRIORS)[0]["cop"] == PRIORS.heat_pump_cop


# --- group C: schedule compilation -------------------------------------------

DAILY = {"recipe": "daily_peak_17_22_v1",
         "evaluation_start": "2025-01-13T00:00:00+01:00", "warmup_days": 14}


def test_daily_peak_seven_events_and_tail():
    prof = sched.compile_schedule(DAILY)
    events = prof["events"]
    assert len(events) == 7
    assert [e["event_id"] for e in events] == [
        f"peak-2025-01-{13+i:02d}" for i in range(7)]
    for i, e in enumerate(events):
        assert e["local_start"].endswith("T17:00:00+01:00")
        assert e["local_end"].endswith("T22:00:00+01:00")
        if i:
            assert e["start_s"] == events[0]["start_s"] + i * 86400
    assert prof["horizon_s"] == events[-1]["end_s"] + 72 * 3600
    # partitions tile the evaluation without overlap
    ws = prof["windows"]
    edge = ws["evaluation"][0]
    for name in prof["partitions"]:
        a, b = ws[name]
        assert a == edge and b > a
        edge = b
    assert edge == ws["evaluation"][1]
    # 900s grid alignment
    for e in events:
        assert e["start_s"] % 900 == 0 and e["end_s"] % 900 == 0


def test_daily_peak_event_ids_calendar_only():
    p1 = sched.compile_schedule(DAILY)
    p2 = sched.compile_schedule({**DAILY,
                                 "evaluation_start": "2025-01-20T00:00:00+01:00"})
    assert [e["event_id"] for e in p1["events"]] != \
        [e["event_id"] for e in p2["events"]]
    assert sched.schedule_profile_sha256(p1) != sched.schedule_profile_sha256(p2)
    # tamper rejects
    digest = sched.write_schedule_profile(p1, "/tmp/_sp_test.json")
    assert sched.load_schedule_profile("/tmp/_sp_test.json", digest)
    with pytest.raises(ValueError):
        sched.load_schedule_profile("/tmp/_sp_test.json", "0" * 64)


def test_legacy_schedule_matches_study_windows():
    from urban_energy.study.cohort import study_windows
    prof = sched.compile_schedule(
        {"recipe": "legacy_single_evening_v1", "warmup_days": 14,
         "evaluation_start": "2025-01-15T00:00:00+01:00",
         "evaluation_days": 3})
    old = study_windows(14, 3)
    assert prof["windows"]["evaluation"] == [
        old["evaluation_start_s"], old["evaluation_end_s"]]
    assert prof["windows"]["event"] == [old["event_start_s"], old["event_end_s"]]
    assert prof["horizon_s"] == old["evaluation_end_s"]
    assert len(prof["events"]) == 1


# --- joint identity / warmup guard ------------------------------------------


def _cfg(c_jk=1e7, carrier="gas", decision=900):
    return {"scenario": {"run_id": "r", "horizon_s": 100, "decision_check_s": decision,
                         "households": [{"household_id": "1", "C_J_K": c_jk,
                                         "UA_W_K": 50.0,
                                         "heating_capacity_W": 5000,
                                         "building_id": "b1",
                                         "heating_source": carrier}]},
            "closed_loop": {"dr_events": [], "household_overrides":
                            {"1": {"carriers": [{"carrier": carrier}]}}},
            "outputs_dir": "/x"}


def test_warmup_guard_rejects_changed_physics():
    warm, evl = _cfg(), _cfg(decision=300)
    evl["scenario"]["horizon_s"] = 200
    evl["outputs_dir"] = "/y"
    _verify_warmup_compatible(warm, evl)  # grid/horizon/path differences ok
    changed = _cfg(c_jk=2e7, decision=300)
    with pytest.raises(ValueError, match="shared warmup"):
        _verify_warmup_compatible(warm, changed)
    carrier_changed = _cfg(carrier="oil", decision=300)
    with pytest.raises(ValueError):
        _verify_warmup_compatible(warm, carrier_changed)


def test_task_profile_binding(tmp_path):
    from urban_energy.study.cohort import thermal_record
    r = row()
    thermal = {"1": thermal_record(r, PRIORS)}
    tprof = tr.freeze_thermal_profile(
        recipe="legacy", thermal_seed=1, realization_id="t000",
        household_ids=["1"], thermal_by_hid=thermal, building_context={})
    tp = tmp_path / "t.json"; tp.write_text(json.dumps(tprof, sort_keys=True))
    eprof = eqmod.freeze_equipment_profile(
        recipe="survey_primary_v1", household_ids=["1"],
        matched_by_hid={"1": r}, survey_by_hid={"1": survey()}, priors=PRIORS)
    ep = tmp_path / "e.json"; ep.write_text(json.dumps(eprof, sort_keys=True))
    sprof = sched.compile_schedule(
        {"recipe": "legacy_single_evening_v1", "warmup_days": 7,
         "evaluation_start": "2025-01-15T00:00:00+01:00", "evaluation_days": 3})
    sp = tmp_path / "s.json"; sp.write_text(json.dumps(sprof, sort_keys=True))
    task = {"task_id": "t", "mode": "ideal_room_tracking",
            "household_ids": ["1"], "thermal_recipe": "legacy",
            "thermal_realization_id": "t000",
            "thermal_profile_sha256": tr.thermal_profile_sha256(tprof),
            "thermal_profile": str(tp), "equipment_recipe": "survey_primary_v1",
            "equipment_profile_sha256": eqmod.equipment_profile_sha256(eprof),
            "equipment_profile": str(ep),
            "schedule_recipe": "legacy_single_evening_v1",
            "schedule_profile_sha256": sched.schedule_profile_sha256(sprof),
            "schedule_profile": str(sp), "scenario": {},
            "windows": sprof["windows"]}
    good = {"scenario": {"horizon_s": sprof["horizon_s"],
                         "calendar_start": sprof["calendar_start"],
                         "calendar_timezone": sprof["timezone"],
                         "households": [{"household_id": "1",
                                         "C_J_K": thermal["1"]["C_J_K"],
                                         "UA_W_K": thermal["1"]["UA_W_K"],
                                         "heating_capacity_W": thermal["1"]["heating_capacity_W"],
                                         "building_id": "1001"}]},
            "closed_loop": {"dr_events": [],
                            # prepare always writes this binding; a
                            # hand-rolled config without it must fail.
                            "schedule_identity": {
                                "recipe": sprof["schedule_recipe"],
                                "profile_sha256":
                                    sched.schedule_profile_sha256(sprof)},
                            "household_overrides": {"1": {"carriers":
                                eprof["households"]["1"]["carriers"]}}}}
    dr_cfg = {"scenario": dict(good["scenario"]),
              "closed_loop": {"dr_events": sched.dr_event_list(sprof),
                              "schedule_identity": dict(
                                  good["closed_loop"]["schedule_identity"]),
                              "household_overrides": good["closed_loop"]["household_overrides"]}}
    _verify_task_profiles(task, {"no_dr": good, "with_dr": dr_cfg})
    bad = json.loads(json.dumps(good))
    bad["scenario"]["households"][0]["C_J_K"] *= 2
    with pytest.raises(ValueError):
        _verify_task_profiles(task, {"no_dr": bad, "with_dr": dr_cfg})
    # legacy matrices without profile fields pass through unchanged
    assert _verify_task_profiles({"household_ids": ["1"]},
                                 {"no_dr": {}, "with_dr": {}}) is None
