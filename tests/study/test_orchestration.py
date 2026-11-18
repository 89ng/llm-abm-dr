"""Independent orchestration checks around the real runner and frozen files."""
import copy
import csv
import gzip
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from urban_energy.study.experiment import run_pair, sha256
from urban_energy.study import experiment
from urban_energy.study.rebranch import rebranch
from urban_energy.study.prepare import prepare

REPO=Path(__file__).resolve().parents[2]


def fingerprint(task):
    task.pop("task_sha256",None)
    task["task_sha256"]=hashlib.sha256(json.dumps(task,sort_keys=True).encode()).hexdigest()
    return task


def build_task(root):
    root.mkdir(parents=True)
    person={"person_id":"p","household_id":"h","T_pref_C":20.,
            "comfort_low_C":19.,"comfort_high_C":22.,"trait_source":"synthetic_test"}
    profile={k:v for k,v in person.items() if k!="trait_source"}
    profile.update(kind="resident_traits",comfort_source="synthetic_test",
        adjust_category="always",dr_willingness_category="always",dr_delta_class="1_2",
        period_classes={w:"mostly" for w in ("morning","afternoon","evening","night")})
    config={"scenario":{"run_id":"fixture-run","calendar_start":"2025-01-01T00:00:00+01:00",
        "calendar_timezone":"Europe/Zurich","horizon_s":5400,"decision_check_s":900,
        "physics_substep_s":60,"equipment_mode":"ideal_room_tracking",
        "thermal_model":"rc_1r1c","behavior_source":"synthetic_fixture",
        "resident_policy":"survey_feedback_v0","seed_spec":{"base_seed":41,"replicate_id":"r000"},
        "permissions":{"p":["request_local_setpoint","accept_dr","decline_dr","withdraw_dr"]},
        "households":[{"household_id":"h","building_id":"b","C_J_K":1e7,"UA_W_K":100.,
            "initial_temperature_C":18.,"initial_target_C":20.,"heating_capacity_W":3500.,
            "heating_source":"electricity","cop":1.}],"persons":[person],
        "weather":{"outdoor_temperature_C":0.,"solar_gain_W":0.}},
        "closed_loop":{"policy":{"kind":"survey_feedback_v0","profiles":[profile],
            "params":{"dr_acceptance_map":{"always":1.},"period_willingness_map":{"mostly":1.},
                "reaction_delay_s":1800,"lambda0_default_per_h":20.,
                "lambda0_by_activity":{"at_home_leisure":20.}}},
            "source":{"kind":"synthetic_constant","occupants_present":1,
                "activity_code":"at_home_leisure","non_hvac_electric_power_W":150.},
            "dr_events":[]},"outputs_dir":str(root/"runs/fixture")}
    task={"task_id":"fixture","mode":"ideal_room_tracking","replicate_id":"r000",
        "household_ids":["h"],"output_dir":str(root/"runs/fixture"),"repo_root":str(REPO),
        "variant":"fixture","retain_full":True,"windows":{"evaluation":[1800,5400],
            "pre_event":[1800,2700],"event":[2700,3600],"recovery":[3600,5400]}}
    for arm in ("no_dr","with_dr"):
        cfg=copy.deepcopy(config)
        if arm=="with_dr":
            cfg["closed_loop"]["dr_events"]=[{"event_id":"fixture-event","start_s":2700,
                "end_s":3600,"offered_delta_K":1.,"direction":"heating"}]
        path=root/f"{arm}.yaml"
        path.write_text(yaml.safe_dump(cfg,sort_keys=False))
        task[f"{arm}_config"]=str(path)
        task[f"{arm}_sha256"]=sha256(path)
    return fingerprint(task)


@pytest.fixture
def completed_source(tmp_path):
    root=tmp_path/"original"
    task=build_task(root)
    result=run_pair(task)
    assert result["status"]=="completed",result.get("error")
    matrix={"tasks":[task],"input_hashes":{},"decision_check_s":900,
        "source_hashes":{str(p.relative_to(REPO)):sha256(p) for p in (REPO/"src/urban_energy").rglob("*.py")}}
    matrix_path=root/"matrix.json"
    matrix_path.write_text(json.dumps(matrix))
    for directory in ("profiles","cohort"):
        (root/directory).mkdir()
        (root/directory/"fixture.json").write_text("{}")
    for name in ("category_audit.json","policy_parameters.json"):
        (root/name).write_text("{}")
    return matrix_path,task,result


def test_real_grid_rebranch_preserves_warmup_state_and_both_arm_inputs(completed_source,tmp_path):
    original,old,result=completed_source
    warm=Path(result["attempt_dir"])/"warmup/checkpoint.json"
    state=json.loads(warm.read_text())
    assert state["resident_policy"]["persons"]
    assert state["resident_policy"]["rng"]
    assert state["comfort_map"]["p"]["occupied_cold_degree_hours"]>0
    frozen=rebranch(original,tmp_path/"fine",300)
    manifest=json.loads(frozen.read_text())
    task=manifest["tasks"][0]
    assert manifest["warmup_decision_check_s"]==900
    assert task["shared_warmup"]["sha256"]==result["shared_checkpoint_sha256"]
    configs={arm:yaml.safe_load(Path(task[f"{arm}_config"]).read_text()) for arm in ("no_dr","with_dr")}
    assert configs["no_dr"]["scenario"]["run_id"]=="fixture-run"
    assert configs["no_dr"]["scenario"]["decision_check_s"]==300
    copy_dr=copy.deepcopy(configs["with_dr"])
    copy_dr["closed_loop"]["dr_events"]=[]
    assert copy_dr==configs["no_dr"]
    fine=run_pair(task)
    assert fine["status"]=="completed",fine.get("error")
    assert fine["warmup_steps"]==0
    assert fine["shared_checkpoint_sha256"]==result["shared_checkpoint_sha256"]
    assert fine["no_dr_steps"]==12
    assert fine["with_dr_steps"]==12
    with gzip.open(Path(fine["attempt_dir"])/"no_dr/trace/observations.jsonl.gz","rt") as handle:
        first=json.loads(next(handle))
    assert first["elapsed_s"]==1800
    assert first["tick_id"]==state["tick"]+1
    assert first["persons"][0]["indoor_temperature_C"]==state["thermal_backend"]["state"]["households"]["h"]["t_air_C"]
    with open(fine["pair_metrics"],newline="") as handle:
        rows=list(csv.DictReader(handle))
    pre=next(r for r in rows if r["window"]=="pre_event")
    assert float(pre["delta_thermal_kWh"])==0.
    assert float(pre["delta_occupied_degree_hours"])==0.
    # Reusing a completed frozen task must not create a second attempt.
    assert run_pair(task)==fine
    assert not (Path(task["output_dir"])/"attempt_02").exists()


@pytest.mark.parametrize("change,match",[("checkpoint","checkpoint changed"),
    ("result_fingerprint","completed frozen task"),("source_fingerprint","task fingerprint"),
    ("warm_config","warmup configuration"),("incomplete","completed frozen task")])
def test_rebranch_rejects_altered_or_incomplete_source_before_writing(completed_source,tmp_path,change,match):
    matrix,task,result=completed_source
    if change=="checkpoint":
        path=Path(result["attempt_dir"])/"warmup/checkpoint.json"
        path.write_text(path.read_text()+"\n")
    elif change=="warm_config":
        path=Path(result["attempt_dir"])/"warmup_config.yaml"
        cfg=yaml.safe_load(path.read_text())
        cfg["scenario"]["households"][0]["UA_W_K"]+=1
        path.write_text(yaml.safe_dump(cfg))
    elif change=="source_fingerprint":
        content=json.loads(matrix.read_text())
        content["tasks"][0]["variant"]="changed"
        matrix.write_text(json.dumps(content))
    else:
        path=Path(task["output_dir"])/"pair_result.json"
        result["task_sha256"]="changed" if change=="result_fingerprint" else result["task_sha256"]
        result["status"]="failed" if change=="incomplete" else result["status"]
        path.write_text(json.dumps(result))
    output=tmp_path/"must_not_exist"
    with pytest.raises(ValueError,match=match):
        rebranch(matrix,output,300)
    assert not output.exists()


def test_failed_attempt_evidence_survives_successful_retry(tmp_path,monkeypatch):
    task=build_task(tmp_path/"retry")
    original_runner=experiment.run_closed_loop
    async def fail_once(**kwargs):
        monkeypatch.setattr(experiment,"run_closed_loop",original_runner)
        raise RuntimeError("injected independent first-attempt failure")
    monkeypatch.setattr(experiment,"run_closed_loop",fail_once)
    failed=run_pair(task)
    assert failed["status"]=="failed"
    assert "independent first-attempt failure" in failed["error"]
    first=Path(failed["attempt_dir"])
    marker=first/"failure_evidence.txt"
    marker.write_text("independent failure marker")
    passed=run_pair(task)
    assert passed["status"]=="completed",passed.get("error")
    assert passed["attempt"]==2
    assert marker.read_text()=="independent failure marker"


def test_completed_cache_does_not_hide_a_changed_config(completed_source):
    _,task,result=completed_source
    path=Path(task["with_dr_config"])
    path.write_text(path.read_text()+"\n")
    with pytest.raises(ValueError,match="config changed"):
        run_pair(task)
    assert not (Path(task["output_dir"])/"attempt_02").exists()


def test_mismatched_paired_configuration_fails_before_runner(tmp_path):
    task=build_task(tmp_path/"unpaired")
    path=Path(task["with_dr_config"])
    cfg=yaml.safe_load(path.read_text())
    cfg["scenario"]["persons"][0]["comfort_low_C"]=18.
    path.write_text(yaml.safe_dump(cfg))
    task["with_dr_sha256"]=sha256(path)
    fingerprint(task)
    result=run_pair(task)
    assert result["status"]=="failed"
    assert "paired configs differ" in result["error"]
    assert not (Path(result["attempt_dir"])/"warmup").exists()


def test_partial_output_is_preserved_by_prepare_and_rebranch(tmp_path):
    output=tmp_path/"existing_partial"
    output.mkdir()
    evidence=output/"category_audit.json"
    evidence.write_text('{"original_evidence": true}')
    with pytest.raises(FileExistsError):
        prepare(data_root=tmp_path/"missing-data",output_dir=output,repo_root=REPO)
    with pytest.raises(FileExistsError):
        rebranch(tmp_path/"missing-matrix.json",output,300)
    assert evidence.read_text()=='{"original_evidence": true}'
    assert list(output.iterdir())==[evidence]


def test_compact_nonfirst_draw_preserves_ledger(tmp_path):
    full = build_task(tmp_path / "full")
    compact = build_task(tmp_path / "compact")
    for task, retain in ((full, True), (compact, False)):
        task.update(replicate_id="r005", retain_full=retain)
        for arm in ("no_dr", "with_dr"):
            path = Path(task[f"{arm}_config"])
            cfg = yaml.safe_load(path.read_text())
            cfg["scenario"]["seed_spec"]["replicate_id"] = "r005"
            path.write_text(yaml.safe_dump(cfg, sort_keys=False))
            task[f"{arm}_sha256"] = sha256(path)
        fingerprint(task)

    reference = run_pair(full)
    result = run_pair(compact)
    assert reference["status"] == "completed", reference.get("error")
    assert result["status"] == "completed", result.get("error")
    ledger = json.loads(Path(result["event_ledger"]).read_text())
    assert ledger == json.loads(Path(reference["event_ledger"]).read_text())
    assert ledger["events"][0]["households"][0]["occupied_at_start"] is True
    assert ledger["full_cycle_check"]["status"] == "closed"

    arm = Path(result["attempt_dir"]) / "with_dr"
    assert list((arm / "trace").glob("*.jsonl*")) == []
    retention = json.loads((arm / "trace_retention.json").read_text())
    assert retention["policy"] == "full_step_metrics_and_compact_series"
    assert (arm / "timeseries.csv.gz").is_file()
