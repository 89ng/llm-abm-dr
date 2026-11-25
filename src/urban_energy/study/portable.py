"""Export a relocation-safe minimal run bundle for CPU-first execution.

The bundle carries only what a frozen matrix actually consumes:

* ``source_snapshot/`` — the exact src/ tree recorded in the matrix;
* ``configs/`` — frozen arm configs with bundle-relative input paths;
* ``inputs/`` — consumed-field-only household rows, selected-household
  activity rows and the weather file (no names, addresses or biographies);
* ``profiles/``, ``cohort/`` — frozen per-replicate profiles and the
  cohort manifest the analysis layer reads;
* ``matrix.json`` — task fingerprints unchanged in *content*: config,
  output and repo paths are re-frozen as bundle-relative, so the bundle
  can be copied anywhere and still run with ``study.experiment``.

Run after relocation::

    PYTHONPATH=<bundle>/source_snapshot/src python -m urban_energy.study.experiment \
        --matrix <bundle>/matrix.json --workers N

``run_matrix`` resolves relative ``input_hashes`` and task paths against
the matrix directory; ``run_pair`` additionally binds the source snapshot
through ``Path(__file__)``, so the imported code is always the recorded
one.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import shutil
from pathlib import Path

import yaml

from ..behavior.adapters.hvac15min import APPLIANCE_COLS
from .cohort import HOUSEHOLD_FILE, TRACE_FILE, WEATHER_FILE, thermal_record
from . import ventilation as vent
from .experiment import save_json, sha256

# Household-table fields the run actually consumes (strict thermal mapping,
# carrier classification, building grouping and the no-heat-generator
# exclusion). Identity/survey text fields never enter the bundle.
HOUSEHOLD_FIELDS = (
    "household_id", "floor_area_m2",
    "qb_thermal_specific_capacity_Wh_m2_K",
    "qb_thermal_transmittance_signature_kW_m2_K",
    "qb_power_heating_signature_kW", "qb_area_era_m2",
    "qb_solar_gain_factor_signature_m2",
    "qb_source_heating", "qb_system_heating", "qb_egid",
    "energy_source_space_heating", "space_heating_system",
)
ACTIVITY_FIELDS = (
    "household_id", "time", "interval_minutes", "occupancy", "sleeping",
    "total_kw", "Total_number_members", *APPLIANCE_COLS,
)

CPU_REQUIREMENTS = "numpy==1.26.4\npydantic==2.14.0\nPyYAML==6.0.2\n"


def _bound_path(raw, base):
    path = Path(raw)
    return path if path.is_absolute() else base / path


def _verified_building_assignments(matrix, source_dir, data_root):
    """Bind the optional native assignment bundle before authorizing rebinding."""
    raw = matrix.get("building_assignments")
    if raw is None:
        return None
    bundle = _bound_path(raw, source_dir).resolve()
    bindings = {str(_bound_path(p, source_dir).resolve()): digest
                for p, digest in matrix["input_hashes"].items()}
    for name in ("manifest.json", "assignments.json", "households_with_reassigned_qbuildings.csv"):
        path = bundle / name
        if bindings.get(str(path)) != sha256(path):
            raise ValueError("building assignment file is not bound by the frozen matrix: " + name)
    from ..building_assignment import load_verified_bundle
    rows, unresolved, manifest = load_verified_bundle(bundle, data_root)
    selected = set(matrix["selected_ids"])
    if selected & unresolved or not selected.issubset(rows):
        raise ValueError("selected building assignment is unresolved or missing")
    records = json.loads((bundle / "assignments.json").read_text())
    return dict(root=bundle, rows=rows, manifest=manifest, records=records,
                by_id={r["household_id"]: r for r in records})


def _runtime_profile_values(profiles, config, assignment,
                            thermal_profile=None):
    """Permit only declared building_id/C changes, checked against inputs.

    ``thermal_profile`` (the frozen, hash-bound artifact) is the ONLY allowed
    source of a C override: C_J_K must match the profile exactly while
    UA_W_K, heating_capacity_W and building_id stay bound to the verified
    source rows. Any other physical drift rejects the export.
    """
    expected = copy.deepcopy(profiles)
    if assignment is not None:
        households = {h["household_id"]: h for h in config["scenario"]["households"]}
        if len(households) != len(profiles):
            raise ValueError("corrected household/profile coverage differs")
        for profile in expected:
            hid = profile["scenario_person"]["household_id"]
            row = assignment["rows"][hid]
            physical = thermal_record(row)
            actual = households[hid]
            checks = ("building_id", "C_J_K", "UA_W_K", "heating_capacity_W")
            for key in checks:
                want = physical[key]
                if key == "C_J_K" and thermal_profile is not None:
                    entry = thermal_profile["households"].get(hid)
                    if entry is None or entry["C_J_K"] != actual.get(key):
                        raise ValueError(
                            f"C override not bound by frozen thermal profile: {hid}")
                    continue
                if actual.get(key) != want:
                    raise ValueError(f"corrected building config differs from verified assignment: {hid}:{key}")
            for field in ("policy_profile", "scenario_person"):
                if "building_id" in profile[field]:
                    frozen_building_id = (physical["building_id"]
                                          if assignment["manifest"].get("schema_version", 1) == 2
                                          else assignment["by_id"][hid]["original_egid"])
                    if profile[field]["building_id"] != frozen_building_id:
                        raise ValueError(f"frozen profile building reference differs from verified assignment: {hid}:{field}")
                    profile[field]["building_id"] = physical["building_id"]
    if assignment is None:
        # building_id is the single runtime-rebound field: inside a
        # portable bundle there is no assignment bundle to re-derive it
        # from, and the frozen config is itself hash-bound, so the
        # profiles' canonical id may legitimately differ from the
        # config's resolved proxy id.
        cfg_persons = {p["person_id"]: p for p in config["scenario"]["persons"]}
        cfg_policy = {p["person_id"]: p
                      for p in config["closed_loop"]["policy"]["profiles"]}
        for profile in expected:
            pid = profile["scenario_person"]["person_id"]
            for field, actual in (("scenario_person", cfg_persons.get(pid)),
                                  ("policy_profile", cfg_policy.get(pid))):
                if actual is not None and "building_id" in profile[field]:
                    profile[field]["building_id"] = actual.get("building_id")
    return expected


def _assignment_audit(assignment, selected_ids):
    """Selected proxy IDs and hash chain only; no geographic or survey detail."""
    manifest, root = assignment["manifest"], assignment["root"]
    by_id = {r["household_id"]: r for r in assignment["records"]}
    corrected = manifest.get("schema_version", 1) == 2
    keys = ("household_id", "original_egid", "selected_egid", "status", "thermal")
    if corrected:
        keys += ("match_grade", "distance_origin")
    return dict(schema="portable_building_assignment_audit_v1", selected_ids=selected_ids,
                rules=manifest["rules"],
                source_hashes={name: item["sha256"] for name, item in manifest["sources"].items()},
                assignment_bundle_hashes={name: sha256(root / name) for name in
                    ("manifest.json", "assignments.json", "households_with_reassigned_qbuildings.csv")},
                crosswalk_sha256=manifest["crosswalk_verification"]["crosswalk_sha256"],
                matcher_sha256=manifest["matcher_implementation"]["sha256"],
                runtime_reference_policy=(
                    "Frozen behavior profile and runtime building_id follow the verified proxy"
                    if corrected else
                    "Only runtime building_id follows the verified proxy; frozen behavior profiles stay unchanged"),
                assignments=[{key: by_id[hid][key] for key in keys}
                             for hid in selected_ids])


def _verify_frozen(matrix, source_dir, data_root, assignment=None):
    """Check the original identity before transforming any paths or bytes."""
    profile_verification = {}
    vent.verify_matrix(matrix, source_dir)
    bound_inputs = {str(_bound_path(raw, source_dir).resolve())
                    for raw in matrix["input_hashes"]}
    for raw, expected in matrix["input_hashes"].items():
        path = _bound_path(raw, source_dir)
        if sha256(path) != expected:
            raise ValueError(f"frozen input changed: {raw}")
        # An explicitly supplied relocated data root must contain the exact
        # recorded originals, before consumed fields are selected for export.
        parts = path.parts
        for marker in ("raw", "derived"):
            if marker in parts:
                candidate = data_root.joinpath(*parts[parts.index(marker):])
                if sha256(candidate) != expected:
                    raise ValueError(f"export data input differs from freeze: {candidate}")
                break
    snapshot = source_dir / "source_snapshot"
    actual_sources = {str(p.relative_to(snapshot))
                      for p in (snapshot / "src/urban_energy").rglob("*.py")}
    if actual_sources != set(matrix["source_hashes"]):
        raise ValueError("frozen source snapshot file coverage changed")
    for relative, expected in matrix["source_hashes"].items():
        if sha256(snapshot / relative) != expected:
            raise ValueError(f"frozen source snapshot changed: {relative}")
    # Declared public reference artifacts must exist in the source tree
    # with the frozen content before they can be delivered in a bundle.
    for relative, expected in (matrix.get("reference_hashes") or {}).items():
        path = source_dir / relative
        if not path.exists() or sha256(path) != expected:
            raise ValueError(f"frozen reference artifact changed: {relative}")
    for task in matrix["tasks"]:
        fingerprint = hashlib.sha256(json.dumps(
            {k: v for k, v in task.items() if k != "task_sha256"},
            sort_keys=True).encode()).hexdigest()
        if fingerprint != task["task_sha256"]:
            raise ValueError(f"frozen task fingerprint changed: {task['task_id']}")
        for arm in ("no_dr", "with_dr"):
            path = _bound_path(task[f"{arm}_config"], source_dir)
            if sha256(path) != task[f"{arm}_sha256"]:
                raise ValueError(f"frozen {arm} config changed: {path}")
        # Frozen v2 profiles: verify content hashes and internal consistency
        # before trusting them as the C-override source.
        task_thermal = task_schedule = None
        if task.get("thermal_profile_sha256"):
            from .thermal_recipes import load_thermal_profile
            from .equipment import load_equipment_profile
            from .schedule import load_schedule_profile
            task_thermal = load_thermal_profile(
                _bound_path(task["thermal_profile"], source_dir),
                task["thermal_profile_sha256"])
            load_equipment_profile(
                _bound_path(task["equipment_profile"], source_dir),
                task["equipment_profile_sha256"])
            task_schedule = load_schedule_profile(
                _bound_path(task["schedule_profile"], source_dir),
                task["schedule_profile_sha256"])
        configs = {arm: yaml.safe_load(_bound_path(task[f"{arm}_config"], source_dir).read_text())
                   for arm in ("no_dr", "with_dr")}
        task_resolved = dict(task)
        if task.get("ventilation_profile"):
            task_resolved["ventilation_profile"] = _bound_path(task["ventilation_profile"], source_dir)
        vent.verify_task(task_resolved, configs, task_schedule)
        profile_path = source_dir / "profiles" / f"{task['replicate_id']}.json"
        if profile_path.exists():
            profile_verification[profile_path.name] = (
                "full_file_sha256" if str(profile_path.resolve()) in bound_inputs else
                "legacy: consumed policy/person values checked against frozen configs; historical provenance fields unbound")
            # Older matrices did not hash profile files. Their consumed values
            # are already bound by each arm's verified config checksum.
            profiles = json.loads(profile_path.read_text())
            for arm in ("no_dr", "with_dr"):
                config = configs[arm]
                expected = _runtime_profile_values(profiles, config, assignment,
                                                   thermal_profile=task_thermal)
                if ([p["policy_profile"] for p in expected] != config["closed_loop"]["policy"]["profiles"]
                        or [p["scenario_person"] for p in expected] != config["scenario"]["persons"]):
                    raise ValueError(f"frozen profile/config mismatch: {profile_path}:{arm}")
        shared = task.get("shared_warmup")
        if shared:
            if shared.get("scenario_id") != task.get("scenario_id", task["mode"]):
                raise ValueError("shared warmup scenario identity mismatch")
            for field in ("ventilation_scenario", "ventilation_profile_sha256"):
                if shared.get(field) != task.get(field):
                    raise ValueError("shared warmup ventilation identity mismatch")
            for field, digest in (("checkpoint", "sha256"), ("config", "config_sha256")):
                if sha256(_bound_path(shared[field], source_dir)) != shared[digest]:
                    raise ValueError(f"shared warmup {field} changed since freeze")
    return profile_verification


def _filtered_csv(source: Path, target: Path, fields, wanted_ids: set[str]) -> int:
    kept = 0
    with source.open(newline="", encoding="utf-8-sig") as src, \
            target.open("w", newline="", encoding="utf-8") as dst:
        reader = csv.DictReader(src)
        present = [f for f in fields if f in (reader.fieldnames or [])]
        writer = csv.DictWriter(dst, fieldnames=present)
        writer.writeheader()
        for row in reader:
            if row.get("household_id") not in wanted_ids:
                continue
            writer.writerow({k: row.get(k, "") for k in present})
            kept += 1
    return kept


def _rewrite_config(config: dict, *, config_dir: Path, bundle_root: Path,
                    task_dir_rel: str) -> dict:
    """Point a frozen arm config at bundle inputs using config_dir-relative
    paths so ``resolve_path`` keeps working after relocation."""
    cfg = copy.deepcopy(config)
    source = cfg["closed_loop"].get("source") or {}
    if source.get("kind") == "hvac15min":
        source["path"] = "../inputs/activity.csv"
    weather = cfg["scenario"].get("weather") or {}
    if weather.get("epw_path"):
        weather["epw_path"] = "../inputs/weather.epw"
    cfg["outputs_dir"] = task_dir_rel
    return cfg


def export_portable(matrix_path, output_dir, *, data_root):
    matrix_path = Path(matrix_path).resolve()
    output_dir = Path(output_dir).resolve()
    data_root = Path(data_root).resolve()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"output directory is not empty: {output_dir}")
    source_dir = matrix_path.parent
    matrix = json.loads(matrix_path.read_text())
    selected = set(matrix.get("selected_ids") or
                   {h for t in matrix["tasks"] for h in t["household_ids"]})
    assignment = _verified_building_assignments(matrix, source_dir, data_root)
    profile_verification = _verify_frozen(matrix, source_dir, data_root, assignment)
    output_dir.mkdir(parents=True)
    (output_dir / "inputs").mkdir()
    (output_dir / "configs").mkdir()

    # consumed-field-only inputs -------------------------------------------
    n_hh = _filtered_csv(
        (assignment["root"] / "households_with_reassigned_qbuildings.csv" if assignment
         else data_root / "raw/households" / HOUSEHOLD_FILE),
        output_dir / "inputs/households.csv", HOUSEHOLD_FIELDS, selected)
    n_rows = _filtered_csv(
        data_root / "raw/households" / TRACE_FILE,
        output_dir / "inputs/activity.csv", ACTIVITY_FIELDS, selected)
    shutil.copyfile(data_root / "raw/weather" / WEATHER_FILE,
                    output_dir / "inputs/weather.epw")
    if n_hh != len(selected):
        raise ValueError(
            f"portable household export found {n_hh} of {len(selected)} ids")
    if not n_rows:
        raise ValueError("portable activity export is empty")

    # frozen profiles / cohort manifest (analysis + identity) --------------
    for name in ("profiles", "cohort", "thermal_profiles", "reference"):
        src = source_dir / name
        if src.is_dir():
            shutil.copytree(src, output_dir / name)
    for name in ("category_audit.json", "policy_parameters.json",
                 "equipment_profile.json", "schedule_profile.json", vent.PROFILE_NAME):
        src = source_dir / name
        if src.exists():
            shutil.copyfile(src, output_dir / name)

    if assignment is not None:
        save_json(output_dir / "cohort/building_assignment_audit.json",
                  _assignment_audit(assignment, matrix["selected_ids"]))

    # source snapshot: reuse the frozen copy; rebuild only when absent -----
    snapshot_src = source_dir / "source_snapshot"
    snapshot_dst = output_dir / "source_snapshot"
    if snapshot_src.is_dir():
        shutil.copytree(snapshot_src, snapshot_dst,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    else:
        raise ValueError("matrix has no source_snapshot to export")

    # rewrite tasks + configs to bundle-relative identity ------------------
    tasks = []
    for old in matrix["tasks"]:
        fingerprint = hashlib.sha256(json.dumps(
            {k: v for k, v in old.items() if k != "task_sha256"},
            sort_keys=True).encode()).hexdigest()
        if fingerprint != old["task_sha256"]:
            raise ValueError(f"frozen task fingerprint changed: {old['task_id']}")
        task = copy.deepcopy(old)
        task["output_dir"] = f"runs/{task['task_id']}"
        task["repo_root"] = "."
        for arm in ("no_dr", "with_dr"):
            cfg = yaml.safe_load(_bound_path(old[f"{arm}_config"], source_dir).read_text())
            cfg = _rewrite_config(cfg, config_dir=output_dir / "configs",
                                  bundle_root=output_dir,
                                  task_dir_rel=task["output_dir"])
            target = output_dir / "configs" / f"{task['task_id']}-{arm}.yaml"
            target.write_text(yaml.safe_dump(cfg, sort_keys=False),
                              encoding="utf-8")
            task[f"{arm}_config"] = f"configs/{target.name}"
            task[f"{arm}_sha256"] = sha256(target)
        for field in ("thermal_profile", "equipment_profile", "schedule_profile",
                      "ventilation_profile"):
            if task.get(field):
                task[field] = str(Path(task[field]).relative_to(source_dir)) \
                    if Path(task[field]).is_absolute() else task[field]
        if task.get("shared_warmup"):
            shared = dict(task["shared_warmup"])
            warm_dir = output_dir / "warmups" / task["task_id"]
            warm_dir.mkdir(parents=True, exist_ok=True)
            for field, name in (("checkpoint", "checkpoint.json"),
                                ("config", "warmup_config.yaml")):
                source = _bound_path(shared[field], source_dir)
                digest = sha256(source)
                if digest != shared["sha256" if field == "checkpoint" else "config_sha256"]:
                    raise ValueError(
                        f"shared warmup {field} changed since freeze: {source}")
                target = warm_dir / name
                shutil.copyfile(source, target)
                shared[field] = f"warmups/{task['task_id']}/{name}"
            # The frozen warmup config is copied verbatim, so its input
            # paths still name the original data root. Re-spell them
            # bundle-relative (two levels up from warmups/<task_id>/) so
            # warmup-vs-evaluation input content is provable after
            # relocation, then bind the rewritten file by hash.
            warm_cfg_path = warm_dir / "warmup_config.yaml"
            warm_cfg = yaml.safe_load(warm_cfg_path.read_text())
            w_source = warm_cfg["closed_loop"].get("source") or {}
            if w_source.get("kind") == "hvac15min":
                w_source["path"] = "../../inputs/activity.csv"
            w_weather = warm_cfg["scenario"].get("weather") or {}
            if w_weather.get("epw_path"):
                w_weather["epw_path"] = "../../inputs/weather.epw"
            warm_cfg_path.write_text(yaml.safe_dump(warm_cfg, sort_keys=False),
                                     encoding="utf-8")
            shared["config_sha256"] = sha256(warm_cfg_path)
            checkpoint = json.loads((warm_dir / "checkpoint.json").read_text())
            weather = checkpoint.get("weather") or {}
            if weather.get("kind") == "epw":
                weather_sha = sha256(output_dir / "inputs/weather.epw")
                if weather.get("sha256") != weather_sha:
                    raise ValueError("shared warmup weather differs from bundled frozen weather")
                shared["portable_weather"] = dict(
                    path="inputs/weather.epw", sha256=weather_sha,
                    original_identity=weather)
            task["shared_warmup"] = shared
        task.pop("task_sha256")
        task["task_sha256"] = hashlib.sha256(
            json.dumps(task, sort_keys=True).encode()).hexdigest()
        tasks.append(task)

    bundle = copy.deepcopy(matrix)
    bundle["tasks"] = tasks
    if bundle.get("ventilation_profile"):
        bundle["ventilation_profile"] = vent.PROFILE_NAME
    bundle["portable"] = dict(
        exported_from=str(matrix_path),
        original_matrix_sha256=sha256(matrix_path),
        original_input_hashes=matrix["input_hashes"],
        original_profile_verification=profile_verification,
        path_convention="bundle_relative_to_matrix_dir",
        inputs="consumed_fields_only; identities/survey text excluded",
    )
    if assignment is not None:
        # The native absolute bundle is preparation-only. The selected audit
        # remains relative and follows cohort/ through evaluation rebranching.
        bundle.pop("building_assignments", None)
        bundle["building_assignment_audit"] = "cohort/building_assignment_audit.json"
    bundle["input_hashes"] = {
        f"inputs/{name}": sha256(output_dir / "inputs" / name)
        for name in ("households.csv", "activity.csv", "weather.epw")
    }
    if assignment is not None:
        audit_path = "cohort/building_assignment_audit.json"
        bundle["input_hashes"][audit_path] = sha256(output_dir / audit_path)
    for profile in sorted((output_dir / "profiles").glob("*.json")) \
            if (output_dir / "profiles").is_dir() else []:
        bundle["input_hashes"][f"profiles/{profile.name}"] = sha256(profile)
    for profile in sorted((output_dir / "thermal_profiles").glob("*.json")) \
            if (output_dir / "thermal_profiles").is_dir() else []:
        bundle["input_hashes"][f"thermal_profiles/{profile.name}"] = sha256(profile)
    for name in ("equipment_profile.json", "schedule_profile.json", vent.PROFILE_NAME):
        path = output_dir / name
        if path.exists():
            bundle["input_hashes"][name] = sha256(path)
    # Deliver the declared public reference artifacts inside the bundle
    # and bind their bundle-relative paths by content hash.
    for rel, expected in (matrix.get("reference_hashes") or {}).items():
        path = output_dir / rel
        if not path.exists() or sha256(path) != expected:
            raise ValueError(f"portable reference artifact missing: {rel}")
        bundle["input_hashes"][rel] = expected
    save_json(output_dir / "matrix.json", bundle)

    (output_dir / "requirements-cpu.txt").write_text(CPU_REQUIREMENTS, encoding="utf-8")
    (output_dir / "README.txt").write_text(
        "Offline CPU study; reference interpreter Python 3.12.3.\n"
        "Install: python3 -m pip install -r requirements-cpu.txt\n"
        "Run: bash run_study.sh [workers]\n"
        "This runner uses the NumPy CPU backend; no JAX or API packages are required.\n"
        "Analysis additionally requires matplotlib. From this directory run:\n"
        "PYTHONPATH=source_snapshot/src python3 -m urban_energy.study.analysis --matrix matrix.json\n"
        "Original input checksums and matrix checksum are retained in matrix.json portable metadata.\n",
        encoding="utf-8")
    (output_dir / "run_study.sh").write_text(
        "#!/usr/bin/env bash\n# CPU-first portable study entry. Paths are bundle-relative.\n"
        "set -euo pipefail\n"
        "cd \"$(dirname \"${BASH_SOURCE[0]}\")\"\n"
        "WORKERS=\"${1:-2}\"\n"
        "PYTHONPATH=source_snapshot/src \"${STUDY_PYTHON:-python3}\" "
        "-m urban_energy.study.experiment --matrix matrix.json --workers \"$WORKERS\"\n",
        encoding="utf-8")
    (output_dir / "run_study.sh").chmod(0o755)
    checksums = {str(path.relative_to(output_dir)): sha256(path)
                 for path in sorted(output_dir.rglob("*"))
                 # The manifest must never bind itself — exclude it by name
                 # even if a previous export artifact somehow lingers.
                 if path.is_file() and path.name != "manifest.json"}
    save_json(output_dir / "manifest.json", dict(
        bundle="urban_energy_portable_study_v1", matrix=str(matrix_path),
        selected_ids=sorted(selected, key=int), python="3.12.3",
        requirements="requirements-cpu.txt",
        entry=dict(run="bash run_study.sh [workers]",
                   analysis="PYTHONPATH=source_snapshot/src python3 -m urban_energy.study.analysis --matrix matrix.json"),
        files=checksums))
    return output_dir / "matrix.json"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--matrix", type=Path, required=True,
                   help="frozen study matrix to export")
    p.add_argument("--output-dir", type=Path, required=True,
                   help="new, empty bundle directory")
    p.add_argument("--data-root", type=Path, required=True,
                   help="authoritative raw/derived data root")
    args = p.parse_args(argv)
    print(export_portable(args.matrix, args.output_dir, data_root=args.data_root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
