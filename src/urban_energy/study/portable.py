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
import sys
from pathlib import Path

import yaml

from ..behavior.adapters.hvac15min import APPLIANCE_COLS
from .cohort import HOUSEHOLD_FILE, TRACE_FILE, WEATHER_FILE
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
    output_dir.mkdir(parents=True)
    (output_dir / "inputs").mkdir()
    (output_dir / "configs").mkdir()

    # consumed-field-only inputs -------------------------------------------
    n_hh = _filtered_csv(
        data_root / "raw/households" / HOUSEHOLD_FILE,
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
    for name in ("profiles", "cohort"):
        src = source_dir / name
        if src.is_dir():
            shutil.copytree(src, output_dir / name)
    for name in ("category_audit.json", "policy_parameters.json"):
        src = source_dir / name
        if src.exists():
            shutil.copyfile(src, output_dir / name)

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
            cfg = yaml.safe_load(Path(old[f"{arm}_config"]).read_text())
            cfg = _rewrite_config(cfg, config_dir=output_dir / "configs",
                                  bundle_root=output_dir,
                                  task_dir_rel=task["output_dir"])
            target = output_dir / "configs" / f"{task['task_id']}-{arm}.yaml"
            target.write_text(yaml.safe_dump(cfg, sort_keys=False),
                              encoding="utf-8")
            task[f"{arm}_config"] = f"configs/{target.name}"
            task[f"{arm}_sha256"] = sha256(target)
        if task.get("shared_warmup"):
            shared = dict(task["shared_warmup"])
            warm_dir = output_dir / "warmups" / task["task_id"]
            warm_dir.mkdir(parents=True, exist_ok=True)
            for field, name in (("checkpoint", "checkpoint.json"),
                                ("config", "warmup_config.yaml")):
                source = Path(shared[field])
                digest = sha256(source)
                if digest != shared["sha256" if field == "checkpoint" else "config_sha256"]:
                    raise ValueError(
                        f"shared warmup {field} changed since freeze: {source}")
                target = warm_dir / name
                shutil.copyfile(source, target)
                shared[field] = f"warmups/{task['task_id']}/{name}"
            task["shared_warmup"] = shared
        task.pop("task_sha256")
        task["task_sha256"] = hashlib.sha256(
            json.dumps(task, sort_keys=True).encode()).hexdigest()
        tasks.append(task)

    bundle = copy.deepcopy(matrix)
    bundle["tasks"] = tasks
    bundle["portable"] = dict(
        exported_from=str(matrix_path),
        path_convention="bundle_relative_to_matrix_dir",
        inputs="consumed_fields_only; identities/survey text excluded",
    )
    bundle["input_hashes"] = {
        f"inputs/{name}": sha256(output_dir / "inputs" / name)
        for name in ("households.csv", "activity.csv", "weather.epw")
    }
    for profile in sorted((output_dir / "profiles").glob("*.json")) \
            if (output_dir / "profiles").is_dir() else []:
        bundle["input_hashes"][f"profiles/{profile.name}"] = sha256(profile)
    save_json(output_dir / "matrix.json", bundle)

    checksums = {}
    for path in sorted(output_dir.rglob("*")):
        if path.is_file():
            checksums[str(path.relative_to(output_dir))] = sha256(path)
    manifest = dict(
        bundle="urban_energy_portable_study_v1",
        matrix=str(matrix_path), selected_ids=sorted(selected, key=int),
        python=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        entry=dict(
            run="PYTHONPATH=source_snapshot/src python -m urban_energy.study.experiment --matrix matrix.json --workers N",
            analysis="PYTHONPATH=source_snapshot/src python -m urban_energy.study.analysis --matrix matrix.json",
        ),
        files=checksums,
    )
    save_json(output_dir / "manifest.json", manifest)
    (output_dir / "run_study.sh").write_text(
        "#!/usr/bin/env bash\n# CPU-first portable study entry. Paths are bundle-relative.\n"
        "set -euo pipefail\n"
        "cd \"$(dirname \"${BASH_SOURCE[0]}\")\"\n"
        "WORKERS=\"${1:-2}\"\n"
        "PYTHONPATH=source_snapshot/src \"${STUDY_PYTHON:-python3}\" "
        "-m urban_energy.study.experiment --matrix matrix.json --workers \"$WORKERS\"\n",
        encoding="utf-8")
    (output_dir / "run_study.sh").chmod(0o755)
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
