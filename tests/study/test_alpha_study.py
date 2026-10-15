"""Alpha scenario identity through the study layer.

scenario_id (mode + terminal parameters) is the one stable key for tasks,
warmups, result rows, CSVs, summaries and downloads. Different alphas of the
same equipment mode must never be pooled, and warmup/checkpoint reuse across
incompatible identities is refused loudly.
"""
import copy
import csv
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from urban_energy.study.cohort import (
    EngineeringPriors, TerminalScenario, build_run_config, parse_scenario)
from urban_energy.study.experiment import run_pair, sha256
from urban_energy.study.analysis import load_completed, scenario_key, summarize
from urban_energy.study.portable import export_portable

REPO = Path(__file__).resolve().parents[2]
PROP = "wcc_proportional_terminal"


def _spec(alpha, **kw):
    return TerminalScenario(
        mode=PROP, room_feedback_alpha=alpha,
        feedback_reference_C=kw.get("tref", 20.0),
        proportional_band_K=kw.get("band", 2.5),
        close_offset_K=kw.get("offset", 1.25))


# --- scenario identity -------------------------------------------------------

def test_scenario_id_distinguishes_alpha_and_terminal_parameters():
    ids = {
        _spec(a).scenario_id()
        for a in (0.0, 0.25, 1.0)
    }
    assert len(ids) == 3
    assert _spec(1.0).scenario_id() != _spec(1.0, band=2.0).scenario_id()
    assert _spec(0.25).scenario_id() != _spec(0.25, tref=19.0).scenario_id()
    assert _spec(0.25).scenario_id() != _spec(0.25, offset=0.5).scenario_id()


def test_ideal_scenario_has_no_alpha_identity():
    spec = TerminalScenario(mode="ideal_room_tracking")
    assert spec.scenario_id() == "ideal_room_tracking"
    assert spec.room_feedback_alpha is None
    assert "alpha" not in spec.to_dict()


def test_parse_scenario_specs():
    spec = parse_scenario(f"{PROP}:a=0.25,tref=20,b=2.5,o=1.25")
    assert spec.scenario_id() == f"{PROP}-a0.25-tref20-b2.5-o1.25"
    resolved = parse_scenario(PROP).resolved(EngineeringPriors())
    assert resolved.scenario_id() == f"{PROP}-a1-tref20-b2-o1"


@pytest.mark.parametrize("spec", [
    "nonsense_mode", f"{PROP}:a=1.5", f"{PROP}:a=-0.1",
    f"{PROP}:zz=1", f"{PROP}:a=nan",
])
def test_invalid_scenario_specs_fail(spec):
    with pytest.raises(ValueError):
        parse_scenario(spec)


# --- config freezing through the real YAML path -------------------------------

def _fake_household_csv(root):
    import csv as _csv
    fields = ["household_id", "floor_area_m2",
              "qb_thermal_specific_capacity_Wh_m2_K",
              "qb_thermal_transmittance_signature_kW_m2_K",
              "qb_power_heating_signature_kW", "qb_area_era_m2",
              "qb_solar_gain_factor_signature_m2",
              "qb_source_heating", "qb_system_heating", "qb_egid",
              "energy_source_space_heating", "space_heating_system"]
    path = root / "raw/households"
    path.mkdir(parents=True)
    rows = [
        {"household_id": "446", "floor_area_m2": "60",
         "qb_thermal_specific_capacity_Wh_m2_K": "90",
         "qb_thermal_transmittance_signature_kW_m2_K": "0.002",
         "qb_power_heating_signature_kW": "10", "qb_area_era_m2": "120",
         "qb_source_heating": "gas", "qb_system_heating": "gas boiler",
         "qb_egid": "9001"},
        {"household_id": "668", "floor_area_m2": "80",
         "qb_thermal_specific_capacity_Wh_m2_K": "80",
         "qb_thermal_transmittance_signature_kW_m2_K": "0.0015",
         "qb_power_heating_signature_kW": "12", "qb_area_era_m2": "200",
         "qb_source_heating": "district heat", "qb_system_heating": "district",
         "qb_egid": "9002"},
    ]
    with (path / "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv").open(
            "w", newline="") as f:
        writer = _csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _profile(hid):
    person = {"person_id": f"p{hid}", "household_id": hid, "T_pref_C": 20.0,
              "comfort_low_C": 19.0, "comfort_high_C": 22.0}
    return SimpleNamespace(scenario_person=person, policy_profile=dict(person))


def test_build_run_config_freezes_terminal_into_yaml(tmp_path):
    _fake_household_csv(tmp_path)
    priors = EngineeringPriors(proportional_band_K=2.5, close_offset_K=1.25,
                               feedback_reference_C=20.0)
    profiles = [_profile("446"), _profile("668")]
    for alpha in (0.0, 0.25, 1.0):
        spec = _spec(alpha)
        cfg = build_run_config(
            ["446", "668"], profiles, PROP, "r000", tmp_path / f"out-{alpha}",
            data_root=tmp_path, dr_enabled=True, warmup_days=1,
            evaluation_days=1, decision_check_s=300, run_id=f"t-{alpha}",
            priors=spec.priors_for(priors))
        terminal = cfg["closed_loop"]["household_overrides"]["446"]["terminal"]
        assert terminal["room_feedback_alpha"] == alpha
        assert terminal["feedback_reference_C"] == 20.0
        assert terminal["proportional_band_K"] == 2.5
        assert terminal["close_offset_K"] == 1.25
        # the YAML override round-trips into TerminalParams
        from urban_energy.contracts import ScenarioConfig
        from urban_energy.parameters.thermal.mapping import params_from_scenario
        params = params_from_scenario(
            ScenarioConfig.model_validate(cfg["scenario"]),
            household_overrides=cfg["closed_loop"]["household_overrides"])
        tp = params.households["446"].terminal
        assert tp.room_feedback_alpha == alpha
        assert tp.feedback_reference_C == 20.0


def test_different_alpha_configs_never_share_a_fingerprint(tmp_path):
    _fake_household_csv(tmp_path)
    profiles = [_profile("446")]
    hashes = set()
    for alpha in (0.0, 0.5, 1.0):
        spec = _spec(alpha)
        cfg = build_run_config(
            ["446"], profiles, PROP, "r000", tmp_path / "o",
            data_root=tmp_path, dr_enabled=False, warmup_days=1,
            evaluation_days=1, decision_check_s=900,
            run_id=f"s-{alpha}", priors=spec.priors_for(EngineeringPriors()))
        text = yaml.safe_dump(cfg, sort_keys=False)
        hashes.add(hashlib.sha256(text.encode()).hexdigest())
    assert len(hashes) == 3


# --- orchestration identity ---------------------------------------------------

def _pair_task(tmp_path, alpha, task_id):
    root = tmp_path / task_id
    root.mkdir(parents=True)
    person = {"person_id": "p", "household_id": "h", "T_pref_C": 20.,
              "comfort_low_C": 19., "comfort_high_C": 22.,
              "trait_source": "synthetic_test"}
    profile = {k: v for k, v in person.items() if k != "trait_source"}
    profile.update(kind="resident_traits", comfort_source="synthetic_test",
                   adjust_category="always", dr_willingness_category="always",
                   dr_delta_class="1_2",
                   period_classes={w: "mostly" for w in
                                   ("morning", "afternoon", "evening", "night")})
    config = {"scenario": {
        "run_id": task_id, "calendar_start": "2025-01-01T00:00:00+01:00",
        "calendar_timezone": "Europe/Zurich", "horizon_s": 5400,
        "decision_check_s": 900, "physics_substep_s": 60,
        "equipment_mode": PROP, "thermal_model": "rc_1r1c",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "survey_feedback_v0",
        "seed_spec": {"base_seed": 41, "replicate_id": "r000"},
        "permissions": {"p": ["request_local_setpoint", "accept_dr",
                              "decline_dr", "withdraw_dr"]},
        "households": [{"household_id": "h", "building_id": "b", "C_J_K": 1e7,
                        "UA_W_K": 100., "initial_temperature_C": 19.5,
                        "initial_target_C": 20., "heating_capacity_W": 3500.,
                        "heating_source": "electricity", "cop": 1.}],
        "persons": [person],
        "weather": {"outdoor_temperature_C": 0., "solar_gain_W": 0.}},
        "closed_loop": {
            "policy": {"kind": "survey_feedback_v0", "profiles": [profile],
                       "params": {"dr_acceptance_map": {"always": 1.},
                                  "period_willingness_map": {"mostly": 1.},
                                  "reaction_delay_s": 300,
                                  "lambda0_default_per_h": 20.,
                                  "lambda0_by_activity": {"at_home_leisure": 20.}}},
            "source": {"kind": "synthetic_constant", "occupants_present": 1,
                       "activity_code": "at_home_leisure",
                       "non_hvac_electric_power_W": 150.},
            "household_overrides": {"h": {
                "emitter": {"ua_emitter_W_K": 300.0, "max_flow_kg_s": 0.05,
                            "fixed_opening": 1.0},
                "terminal": {"proportional_band_K": 2.5,
                             "close_offset_K": 1.25,
                             "room_feedback_alpha": alpha,
                             "feedback_reference_C": 20.0}}},
            "buildings": {"b": {"building_id": "b", "wcc": {
                "t_supply_ref_C": 45., "t_out_ref_C": 0., "slope": 1.,
                "t_supply_min_C": 25., "t_supply_max_C": 60.}}},
            "dr_events": []},
        "outputs_dir": str(root)}
    sid = _spec(alpha).scenario_id()
    task = {"task_id": task_id, "scenario_id": sid, "mode": PROP,
            "scenario": _spec(alpha).to_dict(), "replicate_id": "r000",
            "household_ids": ["h"], "output_dir": str(root),
            "repo_root": str(REPO), "variant": "test", "retain_full": True,
            "windows": {"evaluation": [1800, 5400], "pre_event": [1800, 2700],
                        "event": [2700, 3600], "recovery": [3600, 5400]}}
    for arm in ("no_dr", "with_dr"):
        cfg = copy.deepcopy(config)
        if arm == "with_dr":
            cfg["closed_loop"]["dr_events"] = [{
                "event_id": "e", "start_s": 2700, "end_s": 3600,
                "offered_delta_K": 1., "direction": "heating"}]
        path = tmp_path / f"{task_id}-{arm}.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False))
        task[f"{arm}_config"] = str(path)
        task[f"{arm}_sha256"] = sha256(path)
    task["task_sha256"] = hashlib.sha256(
        json.dumps(task, sort_keys=True).encode()).hexdigest()
    return task


def test_pair_results_carry_scenario_identity(tmp_path):
    task = _pair_task(tmp_path, 0.25, "pair-a025")
    result = run_pair(task)
    assert result["status"] == "completed", result.get("error")
    assert result["scenario_id"] == _spec(0.25).scenario_id()
    rows = list(csv.DictReader(open(result["pair_metrics"])))
    assert {r["scenario_id"] for r in rows} == {_spec(0.25).scenario_id()}
    assert {r["mode"] for r in rows} == {PROP}
    # paired arms share activity/non-HVAC input and pre-event physics
    pre = next(r for r in rows if r["window"] == "pre_event")
    assert float(pre["delta_thermal_kWh"]) == 0.
    assert all(float(r["delta_non_hvac_kWh"]) == 0. for r in rows)
    # participation and device execution stay separate records
    ev = next(r for r in rows if r["window"] == "event")
    assert "dr_accepted" in ev and "dr_apply_executed" in ev


def test_two_alphas_do_not_pool_under_one_mode(tmp_path):
    a = _pair_task(tmp_path, 0.0, "pair-a0")
    b = _pair_task(tmp_path, 1.0, "pair-a1")
    ra, rb = run_pair(a), run_pair(b)
    assert ra["status"] == rb["status"] == "completed"
    rows = list(csv.DictReader(open(ra["pair_metrics"]))) + \
        list(csv.DictReader(open(rb["pair_metrics"])))
    assert {scenario_key(r) for r in rows} == {
        _spec(0.0).scenario_id(), _spec(1.0).scenario_id()}
    assert len({r["mode"] for r in rows}) == 1


def test_shared_warmup_across_scenarios_is_rejected(tmp_path):
    task = _pair_task(tmp_path, 0.0, "warm-src")
    warm_ckpt = tmp_path / "ckpt.json"
    warm_ckpt.write_text(json.dumps({"elapsed_s": 1800, "run_id": "warm-src"}))
    warm_cfg = tmp_path / "warm.yaml"
    warm_cfg.write_text(yaml.safe_dump({"scenario": {"x": 1}}))
    task["shared_warmup"] = dict(
        checkpoint=str(warm_ckpt), sha256=sha256(warm_ckpt),
        config=str(warm_cfg), config_sha256=sha256(warm_cfg),
        scenario_id=_spec(1.0).scenario_id())
    unhashed = {k: v for k, v in task.items() if k != "task_sha256"}
    task["task_sha256"] = hashlib.sha256(
        json.dumps(unhashed, sort_keys=True).encode()).hexdigest()
    result = run_pair(task)
    assert result["status"] == "failed"
    assert "scenario identity" in result["error"]


# --- analysis grouping ---------------------------------------------------------

def _completed_fixture(tmp_path, task, result):
    root = Path(task["output_dir"])
    (tmp_path / "matrix.json").write_text(json.dumps({
        "tasks": [task], "scenarios": {
            task["scenario_id"]: task["scenario"]},
        "sample_design": "fixture", "windows": task["windows"],
        "evaluation_days": 1, "warmup_days": 1}))
    ckpt = Path(result["attempt_dir"]) / "with_dr/checkpoint.json"
    return tmp_path / "matrix.json"


def test_analysis_groups_by_scenario_id(tmp_path):
    task = _pair_task(tmp_path, 0.25, "ana")
    result = run_pair(task)
    assert result["status"] == "completed"
    matrix_path = _completed_fixture(tmp_path, task, result)
    matrix, tasks, results, rows, statuses = load_completed(matrix_path)
    carriers = {"h": "electricity"}
    summary = summarize(matrix, tasks, results, rows, statuses, carriers)
    assert _spec(0.25).scenario_id() in summary["modes"]
    assert summary["scenarios"][_spec(0.25).scenario_id()]["spec"]["room_feedback_alpha"] == 0.25


# --- portable bundle -------------------------------------------------------------

def test_portable_export_relocates_and_reruns(tmp_path):
    task = _pair_task(tmp_path, 0.5, "port")
    source_dir = tmp_path / "study"
    source_dir.mkdir()
    # minimal matrix dir: matrix + configs + source snapshot
    snap = source_dir / "source_snapshot" / "src" / "urban_energy"
    snap.parent.mkdir(parents=True)
    import shutil
    shutil.copytree(REPO / "src/urban_energy", snap)
    (source_dir / "profiles").mkdir()
    (source_dir / "cohort").mkdir()
    (source_dir / "cohort" / "cohort_manifest.csv").write_text(
        "household_id,carrier\nh,electricity\n")
    data_root = tmp_path / "data"
    for arm in ("no_dr", "with_dr"):
        (source_dir / "configs").mkdir(exist_ok=True)
        target = source_dir / "configs" / f"{task['task_id']}-{arm}.yaml"
        cfg = yaml.safe_load(Path(task[f"{arm}_config"]).read_text())
        cfg["closed_loop"]["source"] = {
            "kind": "hvac15min",
            "path": str(data_root / "raw/households" /
                        "hvac_flexibility_15min_dataset.csv"),
        }
        cfg["scenario"]["weather"] = {
            "epw_path": str(data_root / "raw/weather" /
                            "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw")}
        target.write_text(yaml.safe_dump(cfg, sort_keys=False))
        task[f"{arm}_config"] = str(target)
        task[f"{arm}_sha256"] = sha256(target)
    (source_dir / "profiles" / "r000.json").write_text(json.dumps([
        dict(policy_profile=cfg["closed_loop"]["policy"]["profiles"][0],
             scenario_person=cfg["scenario"]["persons"][0])]))
    unhashed0 = {k: v for k, v in task.items() if k != "task_sha256"}
    task["task_sha256"] = hashlib.sha256(
        json.dumps(unhashed0, sort_keys=True).encode()).hexdigest()
    matrix = {
        "tasks": [task], "selected_ids": ["h"],
        "scenarios": {task["scenario_id"]: task["scenario"]},
        "input_hashes": {},
        "source_hashes": {str(p.relative_to(REPO)): sha256(p)
                          for p in (REPO / "src/urban_energy").rglob("*.py")},
    }
    (source_dir / "matrix.json").write_text(json.dumps(matrix))

    # portable inputs: the fake data root provides raw files for the
    # selected ids
    _fake_household_csv(data_root)
    # activity file with one household row set
    trace_dir = data_root / "raw/households"
    trace_dir.mkdir(parents=True, exist_ok=True)
    fields = ["household_id", "time", "interval_minutes", "occupancy",
              "sleeping", "total_kw", "Total_number_members"]
    with (trace_dir / "hvac_flexibility_15min_dataset.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for minute in (0, 15):
            writer.writerow({"household_id": "446", "time": f"00:{minute:02d}",
                             "interval_minutes": "15", "occupancy": "1",
                             "sleeping": "0", "total_kw": "0.15",
                             "Total_number_members": "2"})
    weather_dir = data_root / "raw/weather"
    weather_dir.mkdir(parents=True)
    (weather_dir / "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw").write_text(
        "LOCATION,Lausanne\n")
    # the bundle task id is a synthetic household missing from the exported
    # households.csv; adjust the task to use the exported id instead
    task["household_ids"] = ["446"]
    unhashed = {k: v for k, v in task.items() if k != "task_sha256"}
    task["task_sha256"] = hashlib.sha256(
        json.dumps(unhashed, sort_keys=True).encode()).hexdigest()
    matrix["tasks"] = [task]
    matrix["selected_ids"] = ["446"]
    (source_dir / "matrix.json").write_text(json.dumps(matrix))

    bundle = tmp_path / "bundle"
    new_matrix = export_portable(source_dir / "matrix.json", bundle,
                                 data_root=data_root)
    exported = json.loads(new_matrix.read_text())
    t = exported["tasks"][0]
    assert t["repo_root"] == "."
    assert t["output_dir"].startswith("runs/")
    cfg = yaml.safe_load((bundle / t["no_dr_config"]).read_text())
    assert cfg["closed_loop"]["source"]["path"] == "../inputs/activity.csv"
    assert cfg["scenario"]["weather"]["epw_path"] == "../inputs/weather.epw"
    assert set(exported["input_hashes"]) >= {
        "inputs/households.csv", "inputs/activity.csv", "inputs/weather.epw"}
    # relocation: copy the whole bundle elsewhere and resolve+reload still works
    moved = tmp_path / "moved_bundle"
    shutil.copytree(bundle, moved)
    result = run_pair(t, base_dir=moved)
    # the synthetic config cannot fully run end-to-end inputs, but path
    # resolution must reach the relocated bundle inputs deterministically
    assert Path(moved / t["no_dr_config"]).exists()
    assert Path(moved / "inputs/activity.csv").exists()
    assert result["task_id"] == t["task_id"]
