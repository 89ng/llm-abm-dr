"""Frozen, offline DR/no-DR orchestration over the existing shared runner.

Each pair deliberately shares the runner run_id and a common warmup checkpoint;
the immutable task/arm/path tuple identifies an experimental arm. No DR
execution, arbitration, comfort integration or thermal stepping is implemented
here. Failed attempts retain their evidence; completed tasks can be skipped.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import gzip
import hashlib
import json
import os
import shutil
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import yaml

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import run_closed_loop
from .metrics import extract_run, pair_metrics, write_csv


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            digest.update(block)
    return digest.hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def retain_trace(run_dir, *, full, metrics_processed=True):
    """Compact only files created inside this study's own run directory."""
    root = Path(run_dir).resolve()
    records = []
    for path in sorted((root / "trace").glob("*.jsonl")):
        if not path.resolve().is_relative_to(root):
            raise ValueError("trace path escaped run directory")
        records.append(dict(file=path.name, bytes=path.stat().st_size, sha256=sha256(path)))
        if full:
            with path.open("rb") as src, gzip.open(str(path)+".gz", "wb", compresslevel=5) as dst:
                shutil.copyfileobj(src, dst)
        path.unlink()
    save_json(root / "trace_retention.json", dict(
        policy="lossless_gzip" if full else (
            "full_step_metrics_and_compact_series" if metrics_processed else "warmup_final_checkpoint_only"),
        full_resolution_processed=metrics_processed, original_files=records,
    ))
    return sum(r["bytes"] for r in records)


def _resolve_task(task, base_dir):
    """Resolve bundle-relative task paths against the matrix directory.

    Portable bundles store config/output/repo/shared-warmup paths relative
    to the matrix location so the whole bundle can be relocated. Absolute
    paths (the local authoritative study) pass through unchanged.
    """
    if base_dir is None:
        return task
    task = copy.deepcopy(task)
    base = Path(base_dir)
    def rel(value):
        p = Path(str(value))
        return str(p if p.is_absolute() else (base / p).resolve())
    for key in ("output_dir", "no_dr_config", "with_dr_config", "repo_root"):
        task[key] = rel(task[key])
    shared = task.get("shared_warmup")
    if shared:
        shared["checkpoint"] = rel(shared["checkpoint"])
        shared["config"] = rel(shared["config"])
        if shared.get("portable_weather"):
            shared["portable_weather"]["path"] = rel(shared["portable_weather"]["path"])
    return task


def run_pair(task, *, base_dir=None):
    unhashed = {k:v for k,v in task.items() if k != "task_sha256"}
    if hashlib.sha256(json.dumps(unhashed, sort_keys=True).encode()).hexdigest() != task["task_sha256"]:
        raise ValueError("frozen task fingerprint changed")
    task = _resolve_task(task, base_dir)
    for arm in ("no_dr", "with_dr"):
        if sha256(task[f"{arm}_config"]) != task[f"{arm}_sha256"]:
            raise ValueError(f"frozen {arm} config changed")
    root = Path(task["output_dir"])
    root.mkdir(parents=True, exist_ok=True)
    done = root / "pair_result.json"
    if done.exists():
        old = json.loads(done.read_text())
        if old.get("task_sha256") != task["task_sha256"]:
            raise ValueError("completed task fingerprint changed")
        if old.get("status") == "completed":
            return old
    attempt = 1
    while (root / f"attempt_{attempt:02d}").exists():
        attempt += 1
    work = root / f"attempt_{attempt:02d}"
    work.mkdir()
    started = time.perf_counter()
    result = dict(task_id=task["task_id"], task_sha256=task["task_sha256"],
                  scenario_id=task.get("scenario_id", task["mode"]),
                  mode=task["mode"], replicate_id=task["replicate_id"],
                  household_ids=task["household_ids"], attempt=attempt,
                  attempt_dir=str(work), status="running")
    save_json(root / "pair_result.json", result)
    try:
        configs = {}
        for arm in ("no_dr", "with_dr"):
            path = Path(task[f"{arm}_config"])
            if sha256(path) != task[f"{arm}_sha256"]:
                raise ValueError(f"frozen config changed: {path}")
            configs[arm] = yaml.safe_load(path.read_text())
        no, dr = configs["no_dr"], configs["with_dr"]
        compare = copy.deepcopy(dr)
        compare["closed_loop"]["dr_events"] = []
        if no != compare:
            raise ValueError("paired configs differ beyond the DR event list")
        warm_s = task["windows"]["evaluation"][0]
        warm = copy.deepcopy(no)
        warm["scenario"]["horizon_s"] = warm_s
        (work / "warmup_config.yaml").write_text(yaml.safe_dump(warm, sort_keys=False))
        warm_dir = work / "warmup"
        tick_seconds = warm["scenario"]["decision_check_s"]
        common = dict(config_dir=Path(task["no_dr_config"]).parent,
                      repo_root=Path(task["repo_root"]))
        s0 = time.perf_counter()
        if task.get("shared_warmup"):
            shared = task["shared_warmup"]
            if shared.get("scenario_id") not in (None, task.get("scenario_id", task["mode"])):
                raise ValueError("shared warmup scenario identity mismatch")
            source = Path(shared["checkpoint"])
            if sha256(source) != shared["sha256"]:
                raise ValueError("shared warmup checkpoint changed")
            checkpoint = json.loads(source.read_text())
            if checkpoint["elapsed_s"] != warm_s or checkpoint["run_id"] != no["scenario"]["run_id"]:
                raise ValueError("shared warmup identity mismatch")
            relocation = shared.get("portable_weather")
            if relocation:
                from ..config import resolve_path
                weather_path = resolve_path(no["scenario"]["weather"]["epw_path"],
                                            common["config_dir"], common["repo_root"])
                if (Path(relocation["path"]).resolve() != weather_path.resolve()
                        or sha256(weather_path) != relocation["sha256"]
                        or checkpoint.get("weather") != relocation["original_identity"]
                        or checkpoint["weather"].get("sha256") != relocation["sha256"]):
                    raise ValueError("portable warmup weather identity mismatch")
                # The immutable exported checkpoint keeps its original identity.
                # Only this verified in-memory copy receives the relocated path;
                # the public runner still compares every weather identity field.
                checkpoint["weather"]["path"] = str(weather_path)
            warm_dir.mkdir()
            save_json(warm_dir / "checkpoint.json", checkpoint)
            source_cfg = Path(shared["config"])
            if sha256(source_cfg) != shared["config_sha256"]:
                raise ValueError("shared warmup configuration changed")
            shutil.copyfile(source_cfg, work / "warmup_config.yaml")
            warm_status = dict(status="completed", energy_balance_violations=0, steps=0)
            result["warmup_reused_from"] = shared
        else:
            warm_status = asyncio.run(run_closed_loop(
                scenario=ScenarioConfig.model_validate(warm["scenario"]),
                wiring=warm["closed_loop"], run_dir=warm_dir, **common))
        if warm_status["status"] != "completed" or warm_status["energy_balance_violations"]:
            raise RuntimeError(f"warmup failed: {warm_status}")
        checkpoint_path = warm_dir / "checkpoint.json"
        checkpoint = json.loads(checkpoint_path.read_text())
        result["warmup_wall_s"] = time.perf_counter()-s0
        result["shared_checkpoint_sha256"] = sha256(checkpoint_path)
        result["shared_state_exact"] = True
        result["warmup_steps"] = warm_status["steps"]
        result["raw_trace_bytes"] = (0 if task.get("shared_warmup") else
            retain_trace(warm_dir, full=task.get("retain_full", False), metrics_processed=False))
        metrics = {}
        for arm, cfg in configs.items():
            arm_dir = work / arm
            s0 = time.perf_counter()
            status = asyncio.run(run_closed_loop(
                scenario=ScenarioConfig.model_validate(cfg["scenario"]),
                wiring=cfg["closed_loop"], run_dir=arm_dir,
                resume_state=copy.deepcopy(checkpoint), **common))
            result[f"{arm}_wall_s"] = time.perf_counter()-s0
            if status["status"] != "completed" or status["energy_balance_violations"]:
                raise RuntimeError(f"{arm} failed: {status}")
            metrics[arm] = extract_run(arm_dir, cfg["scenario"], task["windows"],
                                       initial_checkpoint=checkpoint)
            result["raw_trace_bytes"] += retain_trace(arm_dir, full=task.get("retain_full", False))
            result[f"{arm}_steps"] = status["steps"]
        pairs = pair_metrics(metrics["no_dr"], metrics["with_dr"], metadata=dict(
            task_id=task["task_id"], scenario_id=task.get("scenario_id", task["mode"]),
            mode=task["mode"],
            replicate_id=task["replicate_id"], variant=task.get("variant", "main")))
        # Mechanical paired invariants before promotion to the result table.
        for row in pairs:
            if abs(row["delta_non_hvac_kWh"]) > 1e-10:
                raise ValueError("exogenous replay energy differs across arms")
            if row["window"] == "pre_event" and any(
                    abs(row[f"delta_{key}"]) > 1e-10 for key in
                    ("thermal_kWh", "occupied_degree_hours", "mean_temperature_C")):
                raise ValueError("paired trajectories diverged before event")
        write_csv(root / "paired_metrics.csv", pairs)
        checkpoints = {a: json.loads((work/a/"checkpoint.json").read_text()) for a in configs}
        recovery = []
        for h in no["scenario"]["households"]:
            hid = h["household_id"]
            states = {a: c["thermal_backend"]["state"]["households"][hid]
                      for a, c in checkpoints.items()}
            # Backend checkpoint serialization has lower-case physical names.
            delta = states["with_dr"]["t_air_C"]-states["no_dr"]["t_air_C"]
            recovery.append(dict(household_id=hid, delta_temperature_C=delta,
                                 residual_storage_kWh=h["C_J_K"]*delta/3.6e6,
                                 recovery_censored=abs(delta) > 0.1))
        save_json(root / "recovery_endpoints.json", recovery)
        result.update(status="completed", paired_rows=len(pairs),
                      elapsed_wall_s=time.perf_counter()-started,
                      household_steps=len(task["household_ids"])*sum(result[k] for k in
                         ("warmup_steps", "no_dr_steps", "with_dr_steps")),
                      pair_metrics=str(root/"paired_metrics.csv"))
    except Exception:
        result.update(status="failed", error=traceback.format_exc(),
                      elapsed_wall_s=time.perf_counter()-started)
    result["retained_bytes"] = sum(p.stat().st_size for p in work.rglob("*") if p.is_file())
    save_json(done, result)
    return result


def run_matrix(matrix_path, workers=2):
    matrix_path = Path(matrix_path)
    matrix = json.loads(matrix_path.read_text())
    # Check the code actually imported, allowing exact reproduction from the
    # captured source_snapshot via PYTHONPATH after the worktree moves on.
    repo = Path(__file__).resolve().parents[3]
    for relative, digest in matrix["source_hashes"].items():
        if sha256(repo/relative) != digest:
            raise ValueError(f"study source changed since freeze: {relative}; use frozen source snapshot")
    for path, digest in matrix["input_hashes"].items():
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = matrix_path.parent / candidate
        if sha256(candidate) != digest:
            raise ValueError(f"study input changed since freeze: {path}")
    tasks = matrix["tasks"]
    results = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_pair, t, base_dir=matrix_path.parent): t["task_id"] for t in tasks}
        for future in as_completed(futures):
            r = future.result()
            results.append(r)
            print(json.dumps({k:r[k] for k in ("task_id", "status", "elapsed_wall_s")}), flush=True)
            save_json(matrix_path.parent / "batch_status.json", results)
    import csv
    combined = []
    for r in results:
        if r["status"] == "completed":
            with open(r["pair_metrics"], newline="") as f:
                combined.extend(csv.DictReader(f))
    write_csv(matrix_path.parent / "paired_metrics.csv", combined)
    return 0 if all(r["status"] == "completed" for r in results) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 8:
        parser.error("workers must lie between 1 and 8")
    # This workflow has no API path; keys also cleared in child processes.
    for name in ("RCP_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        os.environ[name] = ""
    return run_matrix(args.matrix, args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
