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
from . import thermal_recipes as tr
from . import equipment as eqmod
from . import schedule as sched
from . import ventilation as vent

_PRIOR_KEYS = ("proportional_band_K", "close_offset_K", "room_feedback_alpha",
               "feedback_reference_C", "hysteresis_half_band_K")


def _thermal_seed(base_seed: int, thermal_seed) -> int:
    """Separate property-RNG stream; never aliased to behaviour seeds."""
    if thermal_seed is not None:
        return int(thermal_seed)
    return int(base_seed) + 1_000_003


def _building_context(ids, matched_rows, assignment_records,
                      allow_dwelling_fallback=False):
    """Per-household canonical building components for the GEAK recipes.

    Prefers the verified assignment record (id_class/ratio aligned to
    qb_period). A GEAK recipe requires repaired-match use evidence; without
    a bundle, an unapproved survey-dwelling-type fallback is only available
    behind an explicit opt-in and is always flagged. Each context also
    carries the raw source evidence (ERA, H signature, match record hash)
    that the frozen profile must record (spec §5/§8).
    """
    context = {}
    house_to_type = {"apartment": "I", "terraced house": "II",
                     "semi-detached house": "II", "detached house": "II"}
    for hid in map(str, ids):
        row = matched_rows[hid]
        record = (assignment_records or {}).get(hid)
        evidence = {
            "qb_egid": row.get("qb_egid"),
            "qb_period": row.get("qb_period"),
            "qb_area_era_m2": row.get("qb_area_era_m2"),
            "qb_thermal_transmittance_signature_kW_m2_K":
                row.get("qb_thermal_transmittance_signature_kW_m2_K"),
        }
        if record is not None and record.get("selected_id_class"):
            canonical = tr.canonical_building_id(record["selected_egid"])
            try:
                components = tr.building_components(record, row)
            except ValueError as exc:
                # Unaligned composite evidence cannot be parameterised by
                # the GEAK recipes. Record the rejection explicitly instead
                # of aborting the whole cohort; prepare excludes these ids
                # (or fails loudly when they were requested by name).
                context[hid] = {
                    "canonical_building_id": canonical,
                    "components": [],
                    "rejected": True,
                    "rejection_reason": str(exc),
                    "row_evidence": evidence,
                    "source_record": {
                        "selected_egid": record.get("selected_egid"),
                        "selected_id_class": record.get("selected_id_class"),
                        "selected_use_ratio": record.get("selected_use_ratio"),
                        "match_status": record.get("status")
                                        or record.get("match_status"),
                    },
                    "match_origin": "verified_assignment_record"}
                continue
            source_record = {
                "selected_egid": record.get("selected_egid"),
                "selected_id_class": record.get("selected_id_class"),
                "selected_use_ratio": record.get("selected_use_ratio"),
                "match_status": record.get("status")
                                  or record.get("match_status"),
            }
            source_record["record_sha256"] = hashlib.sha256(
                json.dumps(source_record, sort_keys=True,
                           default=str).encode()).hexdigest()
            match_origin = "verified_assignment_record"
        else:
            if not allow_dwelling_fallback:
                raise ValueError(
                    f"{hid}: GEAK recipe requires a verified assignment "
                    "record (selected_id_class); survey dwelling-type "
                    "fallback is not an approved default strategy "
                    "(spec §4.5) — pass allow_dwelling_fallback=True to "
                    "use the flagged fallback")
            use = house_to_type.get(str(row.get("house_type") or "").strip().lower())
            if use is None:
                raise ValueError(
                    f"{hid}: no assignment record and unmapped dwelling type "
                    f"{row.get('house_type')!r}; cannot build GEAK context")
            mapped, pflags = tr.normalize_period(row.get("qb_period"))
            canonical = tr.canonical_building_id(str(row["qb_egid"]))
            components = [{"use_class": use,
                           "building_type": {"I": "MFH", "II": "SFH"}[use],
                           "ratio": 1.0, "period_raw": row.get("qb_period"),
                           "period_mapped": mapped,
                           "flags": pflags + ["survey_dwelling_type_fallback"]}]
            source_record = {"record_sha256": None,
                             "match_status": "unverified_survey_fallback"}
            match_origin = "survey_dwelling_type_fallback_explicit_optin"
        context[hid] = {"canonical_building_id": canonical,
                        "components": components,
                        "row_evidence": evidence,
                        "source_record": source_record,
                        "match_origin": match_origin}
    return context


def prepare(*, data_root, output_dir, repo_root, count=20, households=None,
            replicates=10, modes=None, scenarios=None, warmup_days=7,
            evaluation_days=3, decision_check_s=900, physics_substep_s=60,
            warmup_decision_check_s=None,
            variant="main", preference=None, policy_overrides=None,
            initial_offset=0., profile_version="predicted",
            base_seed=20261013, retain_full=False, priors=None,
            proportional_band_K=None, close_offset_K=None,
            room_feedback_alpha=None, feedback_reference_C=None,
            hysteresis_half_band_K=None, building_assignments=None,
            thermal_recipe="legacy", thermal_seed=None, thermal_realizations=1,
            equipment_recipe="legacy_qb_first_v1", qb_equipment_fallback=False,
            unknown_strategy="thermal_only_unknown",
            strict_final_energy=False,
            schedule_spec=None,
            evaluation_start="2025-01-15T00:00:00+01:00",
            ventilation_scenario=None):
    data_root, output_dir, repo_root = map(lambda p: Path(p).resolve(), (data_root, output_dir, repo_root))
    if unknown_strategy not in ("thermal_only_unknown",
                                "strict_final_energy"):
        raise ValueError(f"unknown_strategy {unknown_strategy!r} must be "
                         "thermal_only_unknown or strict_final_energy")
    strict_final_energy = bool(
        strict_final_energy or unknown_strategy == "strict_final_energy")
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
                         building_assignments=building_assignments,
                         equipment_recipe=equipment_recipe,
                         qb_equipment_fallback=qb_equipment_fallback)
    inputs = load_inputs(data_root)
    retrofit_only = ({s.equipment_scenario for s in specs}
                     == {"counterfactual_heat_pump_retrofit"})
    ids = (list(map(str, households)) if households else
           select_representative_households(
               audit, count, allow_no_heat_generator=retrofit_only))
    eligible = set(audit["summary"]["eligible_ids"])
    if retrofit_only:
        # The named counterfactual installs the device it declares, so a
        # household excluded ONLY because its record says no heat
        # generator is admissible through the public prepare path too;
        # every other exclusion reason still applies, and the observed
        # scenario continues to refuse these households downstream.
        eligible |= {r["household_id"] for r in audit["records"]
                     if r["exclusion_reasons"]
                     == ["equipment:no_heat_generator"]}
    if not ids or not set(ids).issubset(eligible):
        raise ValueError("requested household has incomplete/invalid inputs")
    params = study_policy_parameters(**(policy_overrides or {}))
    preference = preference or PreferencePrior()
    tasks = []
    path_hashes = {str(data_root / p): digest for p, digest in audit["summary"]["source_hashes"].items()}
    assignment_records = None
    if building_assignments is not None:
        building_assignments = Path(building_assignments).resolve()
        for filename in ("manifest.json", "assignments.json", "households_with_reassigned_qbuildings.csv"):
            path = building_assignments / filename
            path_hashes[str(path)] = sha256(path)
        assignment_records = {str(r["household_id"]): r for r in
            json.loads((building_assignments/"assignments.json").read_text())}
    # --- matched rows + frozen physical/equipment/schedule profiles --------
    from .cohort import load_household_rows, thermal_record
    unresolved_match_ids: set | None = None
    assignment_schema = None
    if building_assignments is not None:
        from ..building_assignment import load_verified_bundle
        matched_rows, _unresolved, assignment_manifest = load_verified_bundle(
            building_assignments, data_root)
        unresolved_match_ids = {str(x) for x in _unresolved}
        assignment_schema = assignment_manifest.get("schema_version", 1)
    else:
        matched_rows = load_household_rows(data_root)
    thermal_by_hid = {hid: thermal_record(matched_rows[hid], base_priors)
                      for hid in ids}
    tseed = _thermal_seed(base_seed, thermal_seed)
    if thermal_recipe != "legacy":
        building_context = _building_context(ids, matched_rows, assignment_records)
        rejected = {h: c["rejection_reason"] for h, c in
                    building_context.items() if c.get("rejected")}
        if rejected:
            if households is not None:
                raise ValueError(
                    f"requested households rejected by {thermal_recipe} "
                    f"thermal inputs: {sorted(rejected)}")
            # Ambiguous composite evidence excludes the household from the
            # GEAK-parameterised cohort; the rejection is recorded rather
            # than silently parameterised.
            ids = [h for h in ids if h not in rejected]
            if not ids:
                raise ValueError(
                    "no household survives GEAK thermal-input validation")
            thermal_by_hid = {h: v for h, v in thermal_by_hid.items()
                              if h in ids}
            building_context = {h: c for h, c in building_context.items()
                                if not c.get("rejected")}
    else:
        building_context = {}
        rejected = {}
    realization_ids = [f"t{i:03d}" for i in range(int(thermal_realizations))]
    thermal_profiles = {}
    for rid_t in realization_ids:
        profile = tr.freeze_thermal_profile(
            recipe=thermal_recipe, thermal_seed=tseed, realization_id=rid_t,
            household_ids=ids, thermal_by_hid=thermal_by_hid,
            building_context=building_context)
        path = output_dir/"thermal_profiles"/f"{rid_t}.json"
        tsha = tr.write_thermal_profile(profile, path)
        thermal_profiles[rid_t] = dict(path=path, profile=profile, sha256=tsha)
        path_hashes[str(path)] = sha256(path)
    survey_rows = eqmod.load_survey_rows(data_root)
    survey_map = eqmod.survey_by_household(inputs.crosswalk, survey_rows)
    equipment_profile = eqmod.freeze_equipment_profile(
        recipe=equipment_recipe, household_ids=ids,
        matched_by_hid=matched_rows, survey_by_hid=survey_map,
        priors=base_priors, qb_equipment_fallback=qb_equipment_fallback,
        unresolved_match_ids=unresolved_match_ids,
        strict_final_energy=strict_final_energy)
    eq_path = output_dir/"equipment_profile.json"
    eq_sha = eqmod.write_equipment_profile(equipment_profile, eq_path)
    path_hashes[str(eq_path)] = sha256(eq_path)
    sched_spec = dict(schedule_spec or {})
    sched_spec.setdefault("recipe", "legacy_single_evening_v1")
    sched_spec.setdefault("evaluation_start", evaluation_start)
    sched_spec.setdefault("warmup_days", warmup_days)
    if sched_spec["recipe"] == "legacy_single_evening_v1":
        sched_spec.setdefault("evaluation_days", evaluation_days)
    elif evaluation_days is not None and \
            schedule_spec and "evaluation_days" in schedule_spec:
        # Caller explicitly combined evaluation_days with a derived-horizon
        # recipe: let the compiler reject contradictions instead of
        # silently ignoring the argument.
        sched_spec.setdefault("evaluation_days", evaluation_days)
    schedule_profile = sched.compile_schedule(sched_spec)
    sp_path = output_dir/"schedule_profile.json"
    sp_sha = sched.write_schedule_profile(schedule_profile, sp_path)
    path_hashes[str(sp_path)] = sha256(sp_path)
    windows = {k: list(v) for k, v in schedule_profile["windows"].items()}
    schedule_events = sched.dr_event_list(schedule_profile)
    horizon_s = schedule_profile["horizon_s"]
    eval_span_days = (horizon_s - warmup_days*86400 + 86399)//86400
    # Single source of truth for the calendar anchor: the compiled schedule.
    # The function argument only seeds the schedule spec; configs must use
    # the schedule's own evaluation_start.
    evaluation_start = schedule_profile["evaluation_start"]
    for path in (data_root/"derived/entity_crosswalk.csv", data_root/"derived/entity_crosswalk_verify.json",
                 data_root/"raw/households/hvac_flexibility_household_dataset.csv",
                 data_root/"raw/households/data_survey_for_llm.csv"):
        path_hashes[str(path)] = sha256(path)
    save_json(output_dir / "category_audit.json", inputs.audit)
    save_json(output_dir / "policy_parameters.json", params)
    normalized = getattr(inputs, profile_version)
    if assignment_schema == 2:
        # Bind only the prototype reference while preserving canonical survey
        # evidence, person/household identifiers and the existing RNG streams.
        normalized = {hid: normalized[hid] for hid in ids}
        for hid, entry in normalized.items():
            normalized[hid] = dataclasses.replace(
                entry, profile=entry.profile.model_copy(
                    update={"building_id": thermal_by_hid[hid]["building_id"]}))
    config_dir = output_dir / "configs"
    config_dir.mkdir(parents=True)
    ventilation_binding = {}
    for replicate in range(replicates):
        rid = f"r{replicate:03d}"
        profiles = [freeze_profile(normalized[hid], rid, base_seed,
                    preference=preference, parameters=params) for hid in ids]
        save_json(output_dir / "profiles" / f"{rid}.json", [f.to_dict() for f in profiles])
        profile_path = output_dir / "profiles" / f"{rid}.json"
        path_hashes[str(profile_path)] = sha256(profile_path)
        for spec in specs:
            sid = spec.scenario_id()
            for t_r, tprof in thermal_profiles.items():
                tag = f"-{t_r}" if len(thermal_profiles) > 1 else ""
                task_id = f"{variant}-{sid}{tag}-{rid}"
                root = output_dir / "runs" / task_id
                cfg = build_run_config(ids, profiles, spec.mode, rid, root,
                    data_root=data_root, dr_enabled=False, warmup_days=warmup_days,
                    evaluation_days=eval_span_days, decision_check_s=decision_check_s,
                    physics_substep_s=physics_substep_s, run_id=task_id,
                    initial_temperature_offset_K=initial_offset, policy_params=params,
                    base_seed=base_seed, priors=spec.priors_for(base_priors),
                    building_assignments=building_assignments,
                    thermal_overlay=tprof["profile"]["households"],
                    equipment_profile=equipment_profile,
                    equipment_scenario=spec.equipment_scenario or "observed",
                    horizon_s=horizon_s, evaluation_start=evaluation_start)
                if ventilation_scenario is not None:
                    if not ventilation_binding:
                        source_path = cfg["closed_loop"]["source"]["path"]
                        vp = vent.freeze_profile(
                            ventilation_scenario, cfg, schedule_profile, sp_sha,
                            path_hashes[source_path])
                        vp["winter_comfort_category_by_household"] = {
                            hid: inputs.raw[hid].profile.comfort_winter for hid in ids
                        }
                        vp["winter_comfort_source"] = dict(
                            source_field="comfort_winter",
                            raw_survey_sha256=path_hashes[str(
                                data_root / "raw/households/data_survey_for_llm.csv")],
                            crosswalk_sha256=path_hashes[str(
                                data_root / "derived/entity_crosswalk.csv")],
                            overall_field=None,
                        )
                        vp_path = output_dir / vent.PROFILE_NAME
                        save_json(vp_path, vp)
                        vp_sha = sha256(vp_path)
                        path_hashes[str(vp_path)] = vp_sha
                        ventilation_binding = dict(
                            ventilation_scenario=vp["ventilation_scenario"],
                            ventilation_profile=str(vp_path),
                            ventilation_profile_sha256=vp_sha)
                    ventilation = vent.runtime_wiring(vp)
                    if ventilation is not None:
                        cfg["closed_loop"]["extra_ventilation"] = ventilation
                dr = copy.deepcopy(cfg)
                dr["closed_loop"]["dr_events"] = copy.deepcopy(schedule_events)
                # Bind every config to the frozen schedule so a later
                # warmup-reuse check can prove which schedule produced
                # the checkpoint — identical-looking configs without this
                # binding can never share a warmup.
                schedule_identity = {
                    "recipe": schedule_profile["schedule_recipe"],
                    "profile_sha256": sp_sha}
                for arm_config in (cfg, dr):
                    arm_config["closed_loop"]["schedule_identity"] = \
                        dict(schedule_identity)
                task = dict(task_id=task_id, scenario_id=sid, mode=spec.mode,
                        scenario=spec.to_dict(), replicate_id=rid,
                        household_ids=ids,
                        output_dir=str(root), windows=windows, repo_root=str(repo_root),
                        variant=variant, retain_full=retain_full or replicate == 0,
                        thermal_recipe=thermal_recipe, thermal_realization_id=t_r,
                        thermal_profile_sha256=tprof["sha256"],
                        thermal_profile=str(tprof["path"]),
                        equipment_recipe=equipment_recipe,
                        equipment_profile_sha256=eq_sha,
                        equipment_profile=str(eq_path),
                        schedule_recipe=schedule_profile["schedule_recipe"],
                        schedule_profile_sha256=sp_sha,
                        schedule_profile=str(sp_path),
                        warmup_decision_check_s=(
                            warmup_decision_check_s or decision_check_s),
                        **ventilation_binding)
                if ventilation_binding:
                    vent.verify_task(task, {"no_dr": cfg, "with_dr": dr}, schedule_profile)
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
    # Public reference artifacts declared by the recipes (GEAK prior CSV
    # and its manifest). They are copied beside the frozen profiles and
    # bound by hash so portable export can actually deliver the declared
    # provenance instead of only naming it.
    reference_hashes = {}
    ref_src = repo_root / "data/reference/thermal"
    if ref_src.is_dir():
        for p in sorted(ref_src.iterdir()):
            if not p.is_file():
                continue
            rel = f"reference/thermal/{p.name}"
            dest = output_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest)
            reference_hashes[rel] = sha256(dest)
    matrix = dict(version="parameterized_paired_study_v2", tasks=tasks,
                  scenarios={s.scenario_id(): s.to_dict() for s in specs},
                  input_hashes=path_hashes,
                  source_hashes=source_hashes,
                  reference_hashes=reference_hashes,
                  base_commit=subprocess.check_output(["git","-C",str(repo_root),"rev-parse","HEAD"], text=True).strip(),
                  eligible_count=audit["summary"]["eligible_households"], selected_ids=ids,
                  sample_design="purposive carrier and thermal-inertia coverage; unweighted mechanism sample",
                  profile_version=profile_version, base_seed=base_seed,
                  thermal_recipe=thermal_recipe, thermal_seed=tseed,
                  thermal_realization_ids=realization_ids,
                  equipment_recipe=equipment_recipe,
                  unknown_strategy=("strict_final_energy" if strict_final_energy
                                    else "thermal_only_unknown"),
                  equipment_scenarios=sorted({(s.equipment_scenario or "observed") for s in specs}),
                    qb_equipment_fallback=bool(qb_equipment_fallback),
                  schedule_recipe=schedule_profile["schedule_recipe"],
                  thermal_profile_sha256={r: t["sha256"] for r, t in thermal_profiles.items()},
                  equipment_profile_sha256=eq_sha, schedule_profile_sha256=sp_sha,
                  windows=windows, warmup_days=warmup_days, evaluation_days=eval_span_days,
                  decision_check_s=decision_check_s, physics_substep_s=physics_substep_s,
                  seed_semantics="entity/replicate/category frozen once; event/hazard separate streams; common warmup checkpoint per pair",
                  retention="all-step compact series and metrics; complete raw trace only when retain_full; failures retained",
                  assumptions=dict(preference=preference.__dict__, initial_offset_K=initial_offset))
    matrix.update(ventilation_binding)
    if rejected:
        matrix["thermal_rejected_ids"] = dict(sorted(rejected.items()))
    if building_assignments is not None:
        matrix["building_assignments"] = str(building_assignments)
    save_json(matrix_path, matrix)
    return matrix_path


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--building-assignments", type=Path, default=None,
                   help="Verified QBuildings assignment bundle for the physical prototype; survey and person identifiers come from --data-root")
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
    p.add_argument("--evaluation-days", type=int, default=None,
                   help="legacy recipe evaluation span (default 3); an "
                        "explicit value combined with a derived-horizon "
                        "schedule recipe is rejected if inconsistent")
    p.add_argument("--decision-check-s", type=int, default=900)
    p.add_argument("--warmup-decision-check-s", type=int, default=None,
                   help="decision grid used for the warmup segment "
                        "(default: same as evaluation grid)")
    p.add_argument("--physics-substep-s", type=int, default=60)
    p.add_argument("--variant", default="main")
    p.add_argument("--profile-version", choices=("predicted", "raw"), default="predicted")
    p.add_argument("--preference-C", type=float, default=20.)
    p.add_argument("--low-offset-K", type=float, default=1.)
    p.add_argument("--high-offset-K", type=float, default=2.)
    p.add_argument("--initial-offset-K", type=float, default=0.)
    p.add_argument("--hazard-multiplier", type=float, default=1.)
    p.add_argument("--retain-full", action="store_true")
    p.add_argument("--thermal-recipe", choices=list(tr.THERMAL_RECIPES),
                   default="legacy")
    p.add_argument("--thermal-seed", type=int, default=None,
                   help="separate physical-property seed (default base_seed+1000003)")
    p.add_argument("--thermal-realizations", type=int, default=1)
    p.add_argument("--equipment-recipe", choices=list(eqmod.EQUIPMENT_RECIPES),
                   default="legacy_qb_first_v1")
    p.add_argument("--qb-equipment-fallback", action="store_true",
                   help="explicit opt-in: QB labels annotate missing survey equipment")
    p.add_argument("--unknown-strategy",
                   choices=("thermal_only_unknown", "strict_final_energy"),
                   default="thermal_only_unknown",
                   help="thermal_only_unknown keeps unresolved equipment on "
                        "delivered-heat equivalents with final energy "
                        "unavailable; strict_final_energy refuses prepare")
    p.add_argument("--schedule-recipe", choices=list(sched.SCHEDULE_RECIPES),
                   default="legacy_single_evening_v1")
    p.add_argument("--event-days", type=int, default=None,
                   help="daily_peak recipe: consecutive event days (default 7)")
    p.add_argument("--post-event-observation-h", type=int, default=None,
                   help="daily_peak recipe: observation tail after last event (default 72)")
    p.add_argument("--ventilation-scenario", choices=tuple(vent.VENTILATION_ACH),
                   help="freeze occupied-evening ventilation from the authoritative replay")
    p.add_argument("--evaluation-start", default="2025-01-15T00:00:00+01:00",
                   help="local-midnight ISO datetime with offset")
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
    recipe = kwargs.pop("schedule_recipe")
    schedule_spec = {"recipe": recipe,
                     "evaluation_start": kwargs.pop("evaluation_start")}
    if kwargs["evaluation_days"] is None:
        kwargs.pop("evaluation_days")
    elif recipe != "legacy_single_evening_v1":
        # Let the compiler reject a conflicting explicit evaluation_days.
        schedule_spec["evaluation_days"] = kwargs.pop("evaluation_days")
    if kwargs.get("event_days") is not None:
        schedule_spec["event_days"] = kwargs.pop("event_days")
    else:
        kwargs.pop("event_days")
    if kwargs.get("post_event_observation_h") is not None:
        schedule_spec["post_event_observation_h"] = kwargs.pop(
            "post_event_observation_h")
    else:
        kwargs.pop("post_event_observation_h")
    kwargs["schedule_spec"] = schedule_spec
    print(prepare(**kwargs))


if __name__ == "__main__":
    main()
