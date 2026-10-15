"""Audit inputs and freeze an executable matrix before any study run."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import subprocess
import shutil
from pathlib import Path

import yaml

from .cohort import (MODES, EngineeringPriors, TerminalScenario, audit_cohort,
                     build_run_config, parse_scenario,
                     select_representative_households, study_windows)
from .experiment import save_json, sha256
from .normalization import PreferencePrior, freeze_profile, load_inputs, study_policy_parameters

_PRIOR_KEYS = ("proportional_band_K", "close_offset_K", "room_feedback_alpha",
               "feedback_reference_C", "hysteresis_half_band_K")


def prepare(*, data_root, output_dir, repo_root, count=20, households=None,
            replicates=10, modes=None, scenarios=None, warmup_days=7,
            evaluation_days=3, decision_check_s=900, physics_substep_s=60,
            variant="main", preference=None, policy_overrides=None,
            initial_offset=0., profile_version="predicted",
            base_seed=20261013, retain_full=False, priors=None,
            proportional_band_K=None, close_offset_K=None,
            room_feedback_alpha=None, feedback_reference_C=None,
            hysteresis_half_band_K=None, building_assignments=None):
    data_root, output_dir, repo_root = map(lambda p: Path(p).resolve(), (data_root, output_dir, repo_root))
    matrix_path = output_dir / "matrix.json"
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"output directory is not empty; choose a new directory: {output_dir}")
    base_priors = priors or EngineeringPriors()
    overrides = {"proportional_band_K": proportional_band_K,
                 "close_offset_K": close_offset_K,
                 "room_feedback_alpha": room_feedback_alpha,
                 "feedback_reference_C": feedback_reference_C,
                 "hysteresis_half_band_K": hysteresis_half_band_K}
    import dataclasses
    base_priors = dataclasses.replace(
        base_priors, **{k: v for k, v in overrides.items() if v is not None})
    if scenarios is not None:
        specs = [s if isinstance(s, TerminalScenario)
                 else parse_scenario(s) if isinstance(s, str)
                 else TerminalScenario.from_dict(s)
                 for s in scenarios]
    else:
        specs = [TerminalScenario(mode=m) for m in (modes or MODES)]
    specs = [s.resolved(base_priors) for s in specs]
    if len({s.scenario_id() for s in specs}) != len(specs):
        raise ValueError("duplicate scenario_id in requested scenarios")
    audit = audit_cohort(data_root, output_dir / "cohort", priors=base_priors,
                         building_assignments=building_assignments)
    inputs = load_inputs(data_root)
    ids = list(map(str, households)) if households else select_representative_households(audit, count)
    if not ids or not set(ids).issubset(audit["summary"]["eligible_ids"]):
        raise ValueError("requested household has incomplete/invalid inputs")
    params = study_policy_parameters(**(policy_overrides or {}))
    preference = preference or PreferencePrior()
    windows_raw = study_windows(warmup_days, evaluation_days)
    a, e, f, b = [windows_raw[k] for k in
                  ("evaluation_start_s", "event_start_s", "event_end_s", "evaluation_end_s")]
    windows = {"evaluation": [a, b], "pre_event": [a, e], "event": [e, f], "recovery": [f, b]}
    tasks = []
    path_hashes = {str(data_root / p): digest for p, digest in audit["summary"]["source_hashes"].items()}
    if building_assignments is not None:
        building_assignments = Path(building_assignments).resolve()
        for filename in ("manifest.json", "assignments.json", "households_with_reassigned_qbuildings.csv"):
            path = building_assignments / filename
            path_hashes[str(path)] = sha256(path)
    for path in (data_root/"derived/entity_crosswalk.csv", data_root/"derived/entity_crosswalk_verify.json",
                 data_root/"raw/households/hvac_flexibility_household_dataset.csv",
                 data_root/"raw/households/data_survey_for_llm.csv"):
        path_hashes[str(path)] = sha256(path)
    save_json(output_dir / "category_audit.json", inputs.audit)
    save_json(output_dir / "policy_parameters.json", params)
    normalized = getattr(inputs, profile_version)
    config_dir = output_dir / "configs"
    config_dir.mkdir(parents=True)
    for replicate in range(replicates):
        rid = f"r{replicate:03d}"
        profiles = [freeze_profile(normalized[hid], rid, base_seed,
                    preference=preference, parameters=params) for hid in ids]
        save_json(output_dir / "profiles" / f"{rid}.json", [f.to_dict() for f in profiles])
        profile_path = output_dir / "profiles" / f"{rid}.json"
        path_hashes[str(profile_path)] = sha256(profile_path)
        for spec in specs:
            sid = spec.scenario_id()
            task_id = f"{variant}-{sid}-{rid}"
            root = output_dir / "runs" / task_id
            cfg = build_run_config(ids, profiles, spec.mode, rid, root,
                data_root=data_root, dr_enabled=False, warmup_days=warmup_days,
                evaluation_days=evaluation_days, decision_check_s=decision_check_s,
                physics_substep_s=physics_substep_s, run_id=task_id,
                initial_temperature_offset_K=initial_offset, policy_params=params,
                base_seed=base_seed, priors=spec.priors_for(base_priors),
                building_assignments=building_assignments)
            dr = copy.deepcopy(cfg)
            dr["closed_loop"]["dr_events"] = [{"event_id": "winter-evening-001",
                "start_s": e, "end_s": f, "offered_delta_K": 2., "direction": "heating"}]
            task = dict(task_id=task_id, scenario_id=sid, mode=spec.mode,
                        scenario=spec.to_dict(), replicate_id=rid,
                        household_ids=ids,
                        output_dir=str(root), windows=windows, repo_root=str(repo_root),
                        variant=variant, retain_full=retain_full or replicate == 0)
            for arm, config in (("no_dr", cfg), ("with_dr", dr)):
                path = config_dir / f"{task_id}-{arm}.yaml"
                path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
                task[f"{arm}_config"] = str(path)
                task[f"{arm}_sha256"] = sha256(path)
            task["task_sha256"] = hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()
            tasks.append(task)
    source_hashes = {str(p.relative_to(repo_root)): sha256(p) for p in (repo_root/"src/urban_energy").rglob("*.py")}
    for relative in source_hashes:
        destination = output_dir / "source_snapshot" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo_root/relative, destination)
    matrix = dict(version="parameterized_paired_study_v2", tasks=tasks,
                  scenarios={s.scenario_id(): s.to_dict() for s in specs},
                  input_hashes=path_hashes,
                  source_hashes=source_hashes,
                  base_commit=subprocess.check_output(["git","-C",str(repo_root),"rev-parse","HEAD"], text=True).strip(),
                  eligible_count=audit["summary"]["eligible_households"], selected_ids=ids,
                  sample_design="purposive carrier and thermal-inertia coverage; unweighted mechanism sample",
                  profile_version=profile_version, base_seed=base_seed,
                  windows=windows, warmup_days=warmup_days, evaluation_days=evaluation_days,
                  decision_check_s=decision_check_s, physics_substep_s=physics_substep_s,
                  seed_semantics="entity/replicate/category frozen once; event/hazard separate streams; common warmup checkpoint per pair",
                  retention="all-step compact series and metrics; complete raw trace only when retain_full; failures retained",
                  assumptions=dict(preference=preference.__dict__, initial_offset_K=initial_offset))
    if building_assignments is not None:
        matrix["building_assignments"] = str(building_assignments)
    save_json(matrix_path, matrix)
    return matrix_path


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--building-assignments", type=Path, default=None,
                   help="Verified optional QBuildings assignment bundle; canonical identity/profile sources remain --data-root")
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--count", type=int, default=20)
    p.add_argument("--households", nargs="+")
    p.add_argument("--replicates", type=int, default=10)
    p.add_argument("--modes", nargs="+", choices=MODES, default=None)
    p.add_argument("--scenario", action="append", default=None,
        help="device scenario spec 'mode[:k=v,...]', repeatable; "
             "keys: a|alpha, tref, b|band, o|offset, hb; overrides --modes")
    p.add_argument("--proportional-band-K", type=float, default=None)
    p.add_argument("--close-offset-K", type=float, default=None)
    p.add_argument("--room-feedback-alpha", type=float, default=None)
    p.add_argument("--feedback-reference-C", type=float, default=None)
    p.add_argument("--hysteresis-half-band-K", type=float, default=None)
    p.add_argument("--warmup-days", type=int, default=7)
    p.add_argument("--evaluation-days", type=int, default=3)
    p.add_argument("--decision-check-s", type=int, default=900)
    p.add_argument("--physics-substep-s", type=int, default=60)
    p.add_argument("--variant", default="main")
    p.add_argument("--profile-version", choices=("predicted", "raw"), default="predicted")
    p.add_argument("--preference-C", type=float, default=20.)
    p.add_argument("--low-offset-K", type=float, default=1.)
    p.add_argument("--high-offset-K", type=float, default=2.)
    p.add_argument("--initial-offset-K", type=float, default=0.)
    p.add_argument("--hazard-multiplier", type=float, default=1.)
    p.add_argument("--retain-full", action="store_true")
    args = p.parse_args(argv)
    kwargs = vars(args)
    kwargs["scenarios"] = kwargs.pop("scenario")
    for name in _PRIOR_KEYS:
        kwargs[name] = kwargs.pop(name)
    tp, lo, hi = [kwargs.pop(k) for k in ("preference_C", "low_offset_K", "high_offset_K")]
    kwargs["preference"] = PreferencePrior(mean_C=tp, low_offset_K=lo, high_offset_K=hi)
    kwargs["initial_offset"] = kwargs.pop("initial_offset_K")
    multiplier = kwargs.pop("hazard_multiplier")
    if multiplier <= 0:
        p.error("hazard multiplier must be positive")
    base = study_policy_parameters()
    kwargs["policy_overrides"] = dict(
        lambda0_default_per_h=base["lambda0_default_per_h"]*multiplier,
        lambda0_by_activity={k:v*multiplier for k,v in base["lambda0_by_activity"].items()})
    kwargs["repo_root"] = Path(__file__).resolve().parents[3]
    print(prepare(**kwargs))


if __name__ == "__main__":
    main()
