"""Freeze a finer evaluation grid using already-verified common warmup states."""
import argparse
import copy
import hashlib
import json
import shutil
from pathlib import Path

import yaml

from .experiment import (_resolve_task, _verify_warmup_compatible, _warmup_config,
                         save_json, sha256)
from . import ventilation as vent
from .schedule import load_schedule_profile
from ..config import resolve_path


def rebranch(matrix_path, output_dir, decision_check_s=300):
    matrix_path, output_dir = Path(matrix_path).resolve(), Path(output_dir).resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError("choose a new frozen output directory")
    if decision_check_s <= 0 or 900 % decision_check_s:
        raise ValueError("evaluation decision grid must divide the input's 900s grid")
    original = json.loads(matrix_path.read_text())
    # Bind new experiments to the completed, recorded state before making
    # any output. Rehashing an altered checkpoint would hide its alteration.
    vent.verify_matrix(original, matrix_path.parent)
    resolved_tasks = []
    for original_task in original["tasks"]:
        fingerprint = hashlib.sha256(json.dumps(
            {k:v for k,v in original_task.items() if k != "task_sha256"}, sort_keys=True).encode()).hexdigest()
        if fingerprint != original_task["task_sha256"]:
            raise ValueError("source task fingerprint changed")
        old = _resolve_task(original_task, matrix_path.parent)
        resolved_tasks.append(old)
        result = json.loads((Path(old["output_dir"])/"pair_result.json").read_text())
        if result.get("task_sha256") != old["task_sha256"] or result.get("status") != "completed":
            raise ValueError("source result does not match a completed frozen task")
        cp_path = Path(result["attempt_dir"])/"warmup/checkpoint.json"
        if sha256(cp_path) != result["shared_checkpoint_sha256"]:
            raise ValueError("completed warmup checkpoint changed")
        source_config = Path(old["no_dr_config"])
        if sha256(source_config) != old["no_dr_sha256"]:
            raise ValueError("source no-DR configuration changed")
        if sha256(old["with_dr_config"]) != old["with_dr_sha256"]:
            raise ValueError("source DR configuration changed")
        no_dr = yaml.safe_load(source_config.read_text())
        with_dr = yaml.safe_load(Path(old["with_dr_config"]).read_text())
        schedule = (load_schedule_profile(old["schedule_profile"], old["schedule_profile_sha256"])
                    if old.get("ventilation_scenario") else None)
        vent.verify_task(old, {"no_dr": no_dr, "with_dr": with_dr}, schedule)
        for field in ("ventilation_scenario", "ventilation_profile_sha256"):
            if result.get(field) != old.get(field):
                raise ValueError("completed warmup ventilation identity differs from source task")
        expected_warm = _warmup_config(no_dr, old)
        warm_cfg_path = Path(result["attempt_dir"])/"warmup_config.yaml"
        actual_warm = yaml.safe_load(warm_cfg_path.read_text())
        # Compare canonically, not textually: a copied warmup config may
        # spell identical inputs as '../inputs' vs '../../inputs' or carry
        # a bundle-rooted outputs_dir. Identity is bound by the physics
        # signature, the schedule identity, and input CONTENT hashes —
        # not by path spelling.
        try:
            _verify_warmup_compatible(
                actual_warm, expected_warm,
                warm_base=warm_cfg_path.parent,
                eval_base=source_config.parent,
                repo_root=old.get("repo_root"))
        except ValueError as exc:
            raise ValueError(
                "completed warmup configuration differs from source "
                f"task: {exc}") from exc
    matrix = copy.deepcopy(original)
    # Frozen v2 profile artifacts are copied first so the rebranched tasks
    # reference the copies under this output root — portable export and
    # relocation must never reach back into the source matrix tree.
    profile_targets = {}
    if (matrix_path.parent/"thermal_profiles").is_dir():
        shutil.copytree(matrix_path.parent/"thermal_profiles",
                        output_dir/"thermal_profiles")
    for name in ("equipment_profile.json", "schedule_profile.json", vent.PROFILE_NAME):
        src = matrix_path.parent/name
        if src.exists():
            shutil.copyfile(src, output_dir/name)
    def _copied_profile(task, field):
        """Redirect a task's profile path to the copy under output_dir."""
        src = task.get(field)
        if not src:
            return
        p = Path(src)
        if field == "thermal_profile":
            cand = output_dir/"thermal_profiles"/p.name
        else:
            cand = output_dir/p.name
        if cand.exists():
            # Path relocation never changes identity: the task's recorded
            # sha256 still binds the content.
            task[field] = str(cand)
    matrix["input_hashes"] = {
        str(Path(raw) if Path(raw).is_absolute() else (matrix_path.parent / raw).resolve()): digest
        for raw, digest in original["input_hashes"].items()}
    matrix["input_hashes"][str(matrix_path.resolve())] = sha256(matrix_path)
    if matrix.get("ventilation_profile"):
        target = output_dir / Path(matrix["ventilation_profile"]).name
        matrix["ventilation_profile"] = str(target)
        matrix["input_hashes"][str(target)] = matrix["ventilation_profile_sha256"]
    matrix["tasks"] = []
    config_dir = output_dir/"configs"
    config_dir.mkdir(parents=True)
    for old in resolved_tasks:
        result = json.loads((Path(old["output_dir"])/"pair_result.json").read_text())
        if result["status"] != "completed":
            raise ValueError(f"source pair is not completed: {old['task_id']}")
        task = copy.deepcopy(old)
        task["variant"] = f"evaluation_{decision_check_s}s"
        task["task_id"] = (f"{task['variant']}-"
            f"{task.get('scenario_id', task['mode'])}-{task['replicate_id']}")
        task["output_dir"] = str(output_dir/"runs"/task["task_id"])
        attempt = Path(result["attempt_dir"])
        cp = attempt/"warmup/checkpoint.json"
        config = attempt/"warmup_config.yaml"
        for field in ("thermal_profile", "equipment_profile",
                      "schedule_profile", "ventilation_profile"):
            _copied_profile(task, field)
        task["shared_warmup"] = dict(checkpoint=str(cp), sha256=sha256(cp),
            config=str(config), config_sha256=sha256(config),
            decision_check_s=task.get("warmup_decision_check_s") or original["decision_check_s"],
            scenario_id=task.get("scenario_id", task["mode"]),
            # Reuse is bound to the same frozen research identity: a warmup
            # produced under another schedule/thermal/equipment profile is
            # rejected even when the plain config signature agrees.
            thermal_profile_sha256=task.get("thermal_profile_sha256"),
            equipment_profile_sha256=task.get("equipment_profile_sha256"),
            schedule_profile_sha256=task.get("schedule_profile_sha256"),
            rationale="fixed common operational initial state; same policy/device with a coarser declared warmup grid")
        for field in ("ventilation_scenario", "ventilation_profile_sha256"):
            if task.get(field) is not None:
                task["shared_warmup"][field] = task[field]
        matrix["input_hashes"][str(cp)] = sha256(cp)
        matrix["input_hashes"][str(config)] = sha256(config)
        for arm in ("no_dr", "with_dr"):
            path = Path(old[f"{arm}_config"])
            if sha256(path) != old[f"{arm}_sha256"]:
                raise ValueError("source configuration changed")
            cfg = yaml.safe_load(path.read_text())
            # The new configs live in another directory. Preserve the actual
            # consumed inputs, including a relocated bundle's ../inputs paths.
            source = cfg["closed_loop"].get("source") or {}
            if source.get("path"):
                source["path"] = str(resolve_path(source["path"], path.parent, Path(old["repo_root"])))
            weather = cfg["scenario"].get("weather") or {}
            if weather.get("epw_path"):
                weather["epw_path"] = str(resolve_path(weather["epw_path"], path.parent, Path(old["repo_root"])))
            cfg["scenario"]["decision_check_s"] = decision_check_s
            cfg["outputs_dir"] = task["output_dir"]
            target = config_dir/f"{task['task_id']}-{arm}.yaml"
            target.write_text(yaml.safe_dump(cfg, sort_keys=False))
            task[f"{arm}_config"] = str(target)
            task[f"{arm}_sha256"] = sha256(target)
        task.pop("task_sha256")
        task["task_sha256"] = hashlib.sha256(json.dumps(task,sort_keys=True).encode()).hexdigest()
        matrix["tasks"].append(task)
    repo = Path(__file__).resolve().parents[3]
    matrix["source_hashes"] = {str(p.relative_to(repo)):sha256(p) for p in (repo/"src/urban_energy").rglob("*.py")}
    for relative in matrix["source_hashes"]:
        dest = output_dir/"source_snapshot"/relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo/relative, dest)
    for name in ("profiles", "cohort"):
        shutil.copytree(matrix_path.parent/name, output_dir/name)
    # Public reference artifacts travel with the frozen identity so a
    # rebranched matrix still carries (and can re-export) its declared
    # thermal provenance.
    if (matrix_path.parent/"reference").is_dir():
        shutil.copytree(matrix_path.parent/"reference",
                        output_dir/"reference")
    for name in ("category_audit.json", "policy_parameters.json"):
        shutil.copyfile(matrix_path.parent/name, output_dir/name)
    matrix["initialization_matrix"] = str(matrix_path.resolve())
    matrix["warmup_decision_check_s"] = (
        matrix["tasks"][0]["shared_warmup"]["decision_check_s"]
        if matrix["tasks"] else original["decision_check_s"])
    matrix["decision_check_s"] = decision_check_s
    matrix["evaluation_decision_check_s"] = decision_check_s
    save_json(output_dir/"matrix.json", matrix)
    return output_dir/"matrix.json"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--matrix", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--decision-check-s", type=int, default=300)
    args = p.parse_args()
    print(rebranch(args.matrix,args.output_dir,args.decision_check_s))
