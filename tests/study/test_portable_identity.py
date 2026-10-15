"""Frozen-input rejection and real relocated CPU execution, including rebranch."""
import copy
import csv
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_alpha_study import _pair_task, REPO
from urban_energy.study.cohort import HOUSEHOLD_FILE, TRACE_FILE, WEATHER_FILE
from urban_energy.study.experiment import run_pair, sha256
from urban_energy.study.portable import export_portable
from urban_energy.study.rebranch import rebranch


def _freeze(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    data = tmp_path / "data"
    raw = data / "raw/households"
    raw.mkdir(parents=True)
    (raw / HOUSEHOLD_FILE).write_text("household_id,floor_area_m2\n446,60\n")
    with (raw / TRACE_FILE).open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["household_id", "time", "interval_minutes",
            "occupancy", "sleeping", "total_kw"])
        writer.writeheader()
        for i in range(96):
            writer.writerow(dict(household_id="446", time=f"{i//4:02d}:{i%4*15:02d}",
                interval_minutes=15, occupancy=1, sleeping=0, total_kw=.15))
    weather = data / "raw/weather" / WEATHER_FILE
    weather.parent.mkdir()
    shutil.copyfile(REPO / "data/fixtures/synthetic/weather/synth_tmy.epw", weather)
    task = _pair_task(tmp_path / "task", .25, "portable")
    def rename(value):
        if isinstance(value, dict):
            return {("446" if k == "h" else k): rename(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rename(v) for v in value]
        return "446" if value == "h" else value
    (source / "configs").mkdir()
    for arm in ("no_dr", "with_dr"):
        cfg = rename(yaml.safe_load(Path(task[f"{arm}_config"]).read_text()))
        cfg["scenario"]["calendar_start"] = "2025-12-30T00:00:00+01:00"
        cfg["scenario"]["weather"] = {"epw_path": str(weather)}
        cfg["closed_loop"]["weather"] = {"solar": "off"}
        cfg["closed_loop"]["source"] = {"kind": "hvac15min", "path": str(raw / TRACE_FILE),
            "household_ids": ["446"], "tile_days": 1, "expand_to_members": False}
        target = source / "configs" / f"{arm}.yaml"
        target.write_text(yaml.safe_dump(cfg, sort_keys=False))
        task[f"{arm}_config"] = str(target)
        task[f"{arm}_sha256"] = sha256(target)
    task["household_ids"] = ["446"]
    task["output_dir"] = str(source / "runs/portable")
    task.pop("task_sha256")
    task["task_sha256"] = hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()
    (source / "profiles").mkdir()
    profile = source / "profiles/r000.json"
    profile.write_text(json.dumps([dict(policy_profile=cfg["closed_loop"]["policy"]["profiles"][0],
        scenario_person=cfg["scenario"]["persons"][0], provenance={"test": True})]))
    (source / "cohort").mkdir()
    (source / "cohort/cohort_manifest.csv").write_text("household_id,carrier\n446,electricity\n")
    for name in ("category_audit.json", "policy_parameters.json"):
        (source / name).write_text("{}")
    snap = source / "source_snapshot/src/urban_energy"
    snap.parent.mkdir(parents=True)
    shutil.copytree(REPO / "src/urban_energy", snap, ignore=shutil.ignore_patterns("__pycache__"))
    matrix = dict(tasks=[task], selected_ids=["446"],
        scenarios={task["scenario_id"]: task["scenario"]}, decision_check_s=900,
        input_hashes={str(p): sha256(p) for p in [raw / HOUSEHOLD_FILE, raw / TRACE_FILE, weather, profile]},
        source_hashes={str(p.relative_to(source / "source_snapshot")): sha256(p) for p in snap.rglob("*.py")})
    path = source / "matrix.json"
    path.write_text(json.dumps(matrix))
    return path, data


@pytest.mark.parametrize("target", ["config", "input", "source", "profile", "other_data_root"])
def test_export_rejects_changed_frozen_identity(tmp_path, target):
    path, data = _freeze(tmp_path)
    matrix = json.loads(path.read_text())
    if target == "config":
        changed = Path(matrix["tasks"][0]["no_dr_config"])
        cfg = yaml.safe_load(changed.read_text())
        cfg["closed_loop"]["household_overrides"]["446"]["terminal"]["room_feedback_alpha"] = .9
        changed.write_text(yaml.safe_dump(cfg))
    elif target == "other_data_root":
        changed_data = tmp_path / "changed_data"
        shutil.copytree(data, changed_data)
        changed = changed_data / "raw/households" / TRACE_FILE
        changed.write_text(changed.read_text().replace("0.15", "999.0"))
        data = changed_data
    else:
        changed = {"input": data / "raw/households" / TRACE_FILE,
            "source": path.parent / "source_snapshot/src/urban_energy/study/experiment.py",
            "profile": path.parent / "profiles/r000.json"}[target]
        changed.write_text(changed.read_text() + "\n# changed\n")
    with pytest.raises(ValueError, match="changed|differs"):
        export_portable(path, tmp_path / "bundle", data_root=data)
    assert not (tmp_path / "bundle").exists()


def _run_moved(bundle, cwd):
    command = ("import sys;sys.path.insert(0,sys.argv[1]);"
        "from urban_energy.study.experiment import run_matrix;"
        "raise SystemExit(run_matrix(sys.argv[2],1))")
    return subprocess.run([sys.executable, "-c", command,
        str(bundle / "source_snapshot/src"), str(bundle / "matrix.json")],
        cwd=cwd, capture_output=True, text=True, timeout=60)


def test_initial_bundle_and_remote_rebranch_run_without_original_inputs(tmp_path):
    path, data = _freeze(tmp_path)
    exported = export_portable(path, tmp_path / "bundle", data_root=data)
    moved = tmp_path / "moved"
    shutil.move(exported.parent, moved)
    shutil.rmtree(data)  # Absolute original weather/activity paths are inaccessible.
    outside = tmp_path / "unrelated_cwd"
    outside.mkdir()
    done = _run_moved(moved, outside)
    assert done.returncode == 0, done.stdout + done.stderr
    manifest = json.loads((moved / "manifest.json").read_text())
    for entry in ("run_study.sh", "requirements-cpu.txt", "README.txt"):
        assert manifest["files"][entry] == sha256(moved / entry)
    matrix = json.loads((moved / "matrix.json").read_text())
    assert matrix["portable"]["original_input_hashes"]
    # Rebranch accepts the bundle's relative task/config/input paths from any cwd.
    branch = rebranch(moved / "matrix.json", tmp_path / "current300", 300)
    branch_result = _run_moved(branch.parent, outside)
    assert branch_result.returncode == 0, branch_result.stdout + branch_result.stderr


def test_shared_warmup_export_relocates_and_preserves_original_checkpoint(tmp_path):
    path, data = _freeze(tmp_path)
    task = json.loads(path.read_text())["tasks"][0]
    result = run_pair(task)
    assert result["status"] == "completed", result.get("error")
    branch = rebranch(path, tmp_path / "current300", 300)
    bundle = export_portable(branch, tmp_path / "bundle", data_root=data)
    moved = tmp_path / "moved"
    shutil.move(bundle.parent, moved)
    shutil.rmtree(data)
    outside = tmp_path / "unrelated_cwd"
    outside.mkdir()
    done = _run_moved(moved, outside)
    assert done.returncode == 0, done.stdout + done.stderr
    matrix = json.loads((moved / "matrix.json").read_text())
    shared = matrix["tasks"][0]["shared_warmup"]
    original = json.loads((moved / shared["checkpoint"]).read_text())
    assert original["weather"] == shared["portable_weather"]["original_identity"]
    assert sha256(moved / shared["checkpoint"]) == shared["sha256"]


def test_export_rejects_changed_shared_checkpoint(tmp_path):
    path, data = _freeze(tmp_path)
    result = run_pair(json.loads(path.read_text())["tasks"][0])
    assert result["status"] == "completed", result.get("error")
    branch = rebranch(path, tmp_path / "current300", 300)
    shared = json.loads(branch.read_text())["tasks"][0]["shared_warmup"]
    Path(shared["checkpoint"]).write_text("{}")
    with pytest.raises(ValueError, match="changed"):
        export_portable(branch, tmp_path / "bundle", data_root=data)
