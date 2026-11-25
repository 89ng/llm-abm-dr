"""Freeze occupied-peak configurations from the original cohort and protocol."""
from __future__ import annotations

import argparse
import json
from functools import cache
from pathlib import Path

import yaml

from urban_energy.building_assignment import load_verified_bundle
from urban_energy.study.experiment import save_json, sha256
from urban_energy.study.normalization import PreferencePrior
from urban_energy.study.prepare import prepare
from urban_energy.study.schedule import load_schedule_profile
from urban_energy.study.ventilation import VENTILATION_ACH

ORIGINAL_IDS = (
    "446", "668", "389", "684", "917", "345", "691", "284", "251", "947", "753",
    "785", "788", "23", "473", "721", "248", "361", "747", "202", "407",
)
SMOKE_IDS = ("446", "917", "23")


_input_sha256 = cache(sha256)


def _config_controls(path):
    path = Path(path)
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg.pop("outputs_dir")
    cfg["closed_loop"].pop("extra_ventilation", None)
    source = cfg["closed_loop"]["source"]
    source["path"] = _input_sha256(path.parent / source["path"])
    weather = cfg["scenario"]["weather"]
    weather["epw_path"] = _input_sha256(path.parent / weather["epw_path"])
    return cfg


def _check_baseline(new_matrix, accepted, accepted_dir, *, smoke, corrected_building_match=False):
    for key in ("assumptions", "base_seed", "profile_version", "thermal_recipe",
                "thermal_seed", "thermal_realization_ids", "equipment_recipe",
                "equipment_scenarios", "qb_equipment_fallback", "schedule_recipe",
                "schedule_profile_sha256", "windows", "warmup_days",
                "decision_check_s", "physics_substep_s", "scenarios", "reference_hashes"):
        if new_matrix[key] != accepted[key]:
            raise ValueError(f"frozen pilot differs from accepted baseline for {key}")
    if smoke or corrected_building_match:
        return
    for key in ("thermal_profile_sha256", "equipment_profile_sha256"):
        if new_matrix[key] != accepted[key]:
            raise ValueError(f"frozen pilot differs from accepted baseline for {key}")
    accepted_tasks = {task["task_id"]: task for task in accepted["tasks"]}
    if ({task["task_id"] for task in new_matrix["tasks"]} != set(accepted_tasks)
            or len(new_matrix["tasks"]) != 40 or new_matrix["selected_ids"] != list(ORIGINAL_IDS)):
        raise ValueError("frozen matrix differs from the accepted original 21×10×4 pilot")
    for task in new_matrix["tasks"]:
        original = accepted_tasks[task["task_id"]]
        if task["warmup_decision_check_s"] != original["warmup_decision_check_s"]:
            raise ValueError(f"{task['task_id']}: changed warmup decision grid")
        for arm in ("no_dr", "with_dr"):
            original_path = accepted_dir / original[f"{arm}_config"]
            if sha256(original_path) != original[f"{arm}_sha256"]:
                raise ValueError(f"{task['task_id']} {arm}: accepted config changed")
            if _config_controls(original_path) != _config_controls(task[f"{arm}_config"]):
                raise ValueError(f"{task['task_id']} {arm}: changed control inputs")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accepted-matrix", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--building-assignments", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--corrected-building-match", action="store_true",
                        help="Prepare new physical inputs from a verified schema-2 bundle")
    parser.add_argument("--allow-unresolved-households", action="store_true",
                        help="Omit unresolved original-cohort households and record their statuses")
    args = parser.parse_args(argv)
    if args.allow_unresolved_households and not args.corrected_building_match:
        parser.error("--allow-unresolved-households requires --corrected-building-match")
    accepted_path = args.accepted_matrix.resolve()
    accepted_dir = accepted_path.parent
    accepted = json.loads(accepted_path.read_text(encoding="utf-8"))
    if (accepted["selected_ids"] != list(ORIGINAL_IDS) or len(accepted["tasks"]) != 40
            or accepted["thermal_seed"] != 21261016 or accepted["thermal_recipe"] != "geak2009"
            or accepted["thermal_realization_ids"] != ["t000"]
            or accepted["equipment_recipe"] != "survey_primary_v1"
            or accepted["schedule_recipe"] != "daily_peak_17_22_v1"):
        raise ValueError("expected the accepted original 21-household pilot matrix")
    schedule = load_schedule_profile(
        accepted_dir / accepted["tasks"][0]["schedule_profile"], accepted["schedule_profile_sha256"])
    output_dir = args.output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"output directory is not empty: {output_dir}")
    policy = json.loads((accepted_dir / "policy_parameters.json").read_text(encoding="utf-8"))
    requested_ids = SMOKE_IDS if args.smoke else ORIGINAL_IDS
    selected_ids = list(requested_ids)
    unresolved_status_by_id = {}
    assignment_schema = json.loads(
        (args.building_assignments / "manifest.json").read_text(encoding="utf-8")
    ).get("schema_version", 1)
    if assignment_schema == 2 and not args.corrected_building_match:
        parser.error("A schema-2 bundle requires --corrected-building-match")
    if args.corrected_building_match:
        _, unresolved, assignment_manifest = load_verified_bundle(
            args.building_assignments, args.data_root)
        if assignment_manifest["schema_version"] != 2:
            raise ValueError("--corrected-building-match requires a verified schema-2 bundle")
        records = json.loads(
            (args.building_assignments / "assignments.json").read_text(encoding="utf-8"))
        unresolved_status_by_id = {
            record["household_id"]: record["status"] for record in records
            if record["household_id"] in unresolved and record["household_id"] in requested_ids
        }
        if unresolved_status_by_id and not args.allow_unresolved_households:
            raise ValueError(
                "Original cohort has unresolved building assignments. "
                "To prepare the resolved subset, use --allow-unresolved-households. "
                f"Unresolved: {unresolved_status_by_id}")
        selected_ids = [hid for hid in requested_ids if hid not in unresolved_status_by_id]
        if not selected_ids:
            raise ValueError("No requested households have resolved building assignments")
    building_match = {}
    if args.corrected_building_match:
        building_match = dict(
            building_assignment_schema=assignment_manifest["schema_version"],
            building_assignment_manifest_sha256=sha256(args.building_assignments / "manifest.json"),
            requested_ids=list(requested_ids), unresolved_status_by_id=unresolved_status_by_id,
        )
    cases = {}
    for scenario in VENTILATION_ACH:
        path = prepare(
            data_root=args.data_root, building_assignments=args.building_assignments,
            output_dir=output_dir / scenario, repo_root=Path(__file__).resolve().parents[1],
            households=selected_ids,
            replicates=1 if args.smoke else 10, scenarios=accepted["scenarios"].values(),
            warmup_days=accepted["warmup_days"],
            decision_check_s=accepted["decision_check_s"],
            warmup_decision_check_s=accepted["tasks"][0]["warmup_decision_check_s"],
            physics_substep_s=accepted["physics_substep_s"],
            variant=accepted["tasks"][0]["variant"], profile_version=accepted["profile_version"],
            preference=PreferencePrior(**accepted["assumptions"]["preference"]),
            initial_offset=accepted["assumptions"]["initial_offset_K"], policy_overrides=policy,
            base_seed=accepted["base_seed"], thermal_recipe=accepted["thermal_recipe"],
            thermal_seed=accepted["thermal_seed"], equipment_recipe=accepted["equipment_recipe"],
            qb_equipment_fallback=accepted["qb_equipment_fallback"],
            unknown_strategy=accepted["unknown_strategy"], ventilation_scenario=scenario,
            schedule_spec=dict(
                recipe=accepted["schedule_recipe"], evaluation_start=schedule["evaluation_start"],
                event_days=schedule["event_days"], post_event_observation_h=schedule["post_event_observation_h"],
            ),
        )
        matrix = json.loads(path.read_text(encoding="utf-8"))
        _check_baseline(matrix, accepted, accepted_dir, smoke=args.smoke,
                        corrected_building_match=args.corrected_building_match)
        if building_match:
            matrix["building_match_cohort"] = building_match
            save_json(path, matrix)
        cases[scenario] = dict(matrix=str(path.relative_to(output_dir)), sha256=sha256(path))
        print(path, flush=True)
    save_json(output_dir / "study_manifest.json", dict(
        accepted_matrix=str(accepted_path), accepted_matrix_sha256=sha256(accepted_path),
        selected_ids=selected_ids, **building_match,
        replicates=1 if args.smoke else 10, scenarios=cases,
    ))


if __name__ == "__main__":
    main()
