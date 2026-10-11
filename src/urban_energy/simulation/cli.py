"""CLI glue for the M5 closed-loop runner (run / resume)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..config import resolve_repo_root
from ..contracts import CONTRACT_VERSION
from .runner import load_wiring, run_closed_loop


def _repo_root(config_path: Path) -> Path:
    return resolve_repo_root()


def _git_head(root: Path) -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip() or None
    except Exception:
        return None


def _write_manifest(run_dir: Path, config_path: Path,
                    scenario, wiring: dict) -> None:
    cfg_bytes = Path(config_path).read_bytes()
    input_hashes: dict[str, str] = {}
    src = wiring.get("source")
    if isinstance(src, dict) and src.get("path"):
        from ..config import resolve_path
        p = resolve_path(src["path"], Path(config_path).parent,
                         _repo_root(Path(config_path)))
        if Path(p).exists():
            input_hashes[str(src["path"])] = hashlib.sha256(
                Path(p).read_bytes()).hexdigest()
    manifest = {
        "schema_version": CONTRACT_VERSION,
        "run_id": scenario.run_id,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "config_path": str(Path(config_path).resolve()),
        "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
        "git_head": _git_head(_repo_root(Path(config_path))),
        "scenario": {
            "horizon_s": scenario.horizon_s,
            "decision_check_s": scenario.decision_check_s,
            "equipment_mode": scenario.equipment_mode,
            "thermal_model": scenario.thermal_model,
            "seed": scenario.seed_spec.base_seed,
            "n_households": len(scenario.households),
            "n_persons": len(scenario.persons),
        },
        "policy": wiring.get("policy", "survey_feedback_v0"),
        "source": wiring.get("source", "synthetic_constant"),
        "input_hashes": input_hashes,
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


def run_offline(config_path: str) -> int:
    cfg = Path(config_path).resolve()
    root = _repo_root(cfg)
    try:
        scenario, wiring = load_wiring(cfg)
    except Exception as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    import yaml
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    from ..config import resolve_path
    out_base = resolve_path(raw.get("outputs_dir", "@root/outputs"), cfg.parent, root)
    run_dir = out_base / scenario.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)
    _write_manifest(run_dir, cfg, scenario, wiring)

    try:
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=run_dir,
            config_dir=cfg.parent, repo_root=root))
    except Exception as e:
        log = logging.getLogger("urban_energy.simulation.cli")
        log.exception("run failed")
        (run_dir / "status.json").write_text(json.dumps({
            "run_id": scenario.run_id, "status": "failed", "error": str(e),
        }, indent=2))
        print(f"run failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1


def resume_offline(run_dir_str: str) -> int:
    run_dir = Path(run_dir_str).resolve()
    ckpt_path = run_dir / "checkpoint.json"
    manifest_path = run_dir / "manifest.json"
    if not ckpt_path.exists() or not manifest_path.exists():
        print("resume requires checkpoint.json and manifest.json in --run-dir",
              file=sys.stderr)
        return 2
    checkpoint = json.loads(ckpt_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # resume validation (review A D8): refuse to continue a checkpoint under
    # a different run id, schema version, or edited config file.
    errors: list[str] = []
    if checkpoint.get("run_id") != manifest.get("run_id"):
        errors.append(
            f"checkpoint run_id {checkpoint.get('run_id')!r} != manifest "
            f"run_id {manifest.get('run_id')!r}")
    for where, obj in (("checkpoint", checkpoint), ("manifest", manifest)):
        if obj.get("schema_version") != CONTRACT_VERSION:
            errors.append(
                f"{where} schema_version {obj.get('schema_version')!r} "
                f"!= {CONTRACT_VERSION!r}")
    cfg = Path(manifest["config_path"])
    if not cfg.exists():
        errors.append(f"config file missing: {cfg}")
    elif hashlib.sha256(cfg.read_bytes()).hexdigest() != \
            manifest.get("config_sha256"):
        errors.append(
            "config file changed since the run started "
            "(config_sha256 mismatch)")
    if errors:
        for e in errors:
            print(f"resume refused: {e}", file=sys.stderr)
        return 2

    root = _repo_root(cfg)
    scenario, wiring = load_wiring(cfg)
    if scenario.run_id != manifest["run_id"]:
        print("resume refused: scenario run_id changed in config",
              file=sys.stderr)
        return 2
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(run_dir / "run.log", mode="a"),
            logging.StreamHandler(sys.stderr),
        ], force=True)
    try:
        status = asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=run_dir,
            config_dir=cfg.parent, repo_root=root,
            resume_state=checkpoint))
    except Exception as e:
        print(f"resume failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["status"] == "completed" else 1
