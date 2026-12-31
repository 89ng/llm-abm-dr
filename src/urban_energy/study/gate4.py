"""Offline-prepared Gate 4 runs, one loopback provider and independent physical replay."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from ..behavior.llm.persona import PersonaConfig, load_personas
from ..behavior.llm.provider import LOOPBACK
from ..contracts import ScenarioConfig
from ..simulation.runner import run_closed_loop
from .gate4_metrics import END, START, Paths, measure, paired_tost, ratio, write_json
from .warmup import PhysicalWarmupArtifact

GOLD = "agentsV4_dev16_carbon_gold.json"
KIMI = "agentsV4_tier_s_64.json"
GROUPS = {"32hh_a025": (32, 0.25, "V"), "32hh_a100": (32, 1.0, "V"), "dev16_a025": (16, 0.25, "T")}
COUNTS = ("strict", "repaired", "retried", "failed")
SCHEMA = "gate4.v1"


def decision_policy(biography, *, memory=True, temperature=0.0):
    return {
        "kind": "decision_only",
        "mode": "P0_DECISION_ONLY",
        "memory_enabled": memory,
        "persona": {"path": biography},
        "llm": {
            "mode": "endpoint",
            "profile": "qwen4_caas",
            "model": LOOPBACK.model,
            "base_url": LOOPBACK.base_url,
            "max_in_flight": 32,
            "account_max_in_flight": 32,
            "temperature": temperature,
            "max_tokens": 256,
            "enable_thinking": False,
            "max_attempts": 3,
        },
    }


def experiments():
    runs = []
    for group, (size, alpha, arm) in GROUPS.items():
        for variant in ("AS1", "Mminus") if size == 32 else ("Gold", "Kimi"):
            name = f"g4_{group.split('_')[0]}_48h_{arm}_{group.split('_')[1]}_{variant}"
            runs.append(
                {
                    "run_id": name,
                    "group": group,
                    "variant": variant,
                    "households": size,
                    "room_feedback_alpha": alpha,
                    "physics": f"{group}/physics.json",
                    "warmup": f"{group}/warmup.json",
                    "intervention": {"arm": arm, "days": 2},
                    "policy": decision_policy(
                        GOLD if variant == "Gold" else KIMI, memory=variant != "Mminus"
                    ),
                }
            )
    return runs


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def describe(root: Path) -> dict:
    return {
        "schema": SCHEMA,
        "wall_cap_s": 3600,
        "evaluation_start": "2025-01-15T00:00:00+01:00",
        "evaluation_end": "2025-01-17T00:00:00+01:00",
        "warmup_days": 14,
        "daily_heating_DR": {"start": "17:00", "end": "19:00", "offered_delta_K": 2},
        "references": {group: {label: f"{group}/{label}" for label in ("B", "P1")} for group in GROUPS},
        "runs": experiments(),
        "sha256": {
            str(p.relative_to(root)): sha(p)
            for p in sorted(root.rglob("*"))
            if p.is_file() and p != root / "suite.json"
        },
    }


def load_physics(root, entry):
    config = json.loads((root / entry["physics"]).read_text())
    config["scenario"].update(run_id=entry["run_id"], resident_policy="llm")
    scenario = ScenarioConfig.model_validate(config["scenario"])
    artifact = PhysicalWarmupArtifact.read(root / entry["warmup"])
    return scenario, config["closed_loop"], artifact


def validate_suite(path: Path):
    root = path.parent
    suite = json.loads(path.read_text())
    if (
        path.name != "suite.json"
        or any(p.is_symlink() for p in root.rglob("*"))
        or suite != describe(root)
    ):
        raise ValueError("Gate 4 manifest, file inventory or hash mismatch")
    cohort = json.loads((root / "cohort.json").read_text())
    if len(cohort) != 32 or len({r["runtime_agent_id"] for r in cohort}) != 32:
        raise ValueError("Expected 32 distinct residents")
    if [r["split"] for r in cohort] != ["dev_16"] * 16 + ["val_48"] * 16:
        raise ValueError("The development panel must be the first half of the cohort")
    for entry in suite["runs"]:
        scenario, wiring, warmup = load_physics(root, entry)
        selected = cohort[: entry["households"]]
        ids = {r["runtime_agent_id"] for r in selected}
        texts = load_personas(PersonaConfig(path=str(root / entry["policy"]["persona"]["path"]))).texts
        if (
            ids != {p.person_id for p in scenario.persons}
            or not ids <= set(texts)
            or {r["household_id"] for r in selected} != set(warmup.state.households)
            or len(Counter(r["stratum"] for r in selected)) != 4
            or set(Counter(r["stratum"] for r in selected).values()) != {len(ids) // 4}
            or scenario.horizon_s != END
            or scenario.calendar_start != "2025-01-01T00:00:00+01:00"
            or scenario.equipment_mode.value != "wcc_proportional_terminal"
            or any(
                o["terminal"]["room_feedback_alpha"] != entry["room_feedback_alpha"]
                for o in wiring["household_overrides"].values()
            )
            or warmup.state.elapsed_s != START
            or warmup.calendar_time != suite["evaluation_start"]
            or scenario.thermal_model.value != "rc_2r2c"
            or wiring["source"]["kind"] != "nonhvac_fast"
            or wiring["source"]["path"] != "traces"
            or scenario.weather.epw_path != "january.epw"
            or wiring.get("dr_events")
            or "live_smoke" in wiring
            or "policy" in wiring
            or any(t.t_mass_C is None for t in warmup.state.households.values())
        ):
            raise ValueError("Invalid Gate 4 physical inputs or biography coverage")
        for label in ("P1", "B"):
            reference = root / entry["group"] / label
            info = json.loads((reference / "reference.json").read_text())
            if (
                info["warmup_sha256"] != warmup.state_sha256
                or info["status"] != "completed"
                or info["energy_balance_violations"]
                or info["completed_s"] != END
                or info["arm"] != ("B" if label == "B" else entry["intervention"]["arm"])
            ):
                raise ValueError("Unmatched CPU reference")
    return suite, cohort


def _rates(data):
    n = sum(data["decision_counts"].get(k, 0) for k in COUNTS)
    return {
        "decisions": n,
        "decisions_per_s": ratio(n, data["live_wall_s"]),
        "calls_per_hh_day": ratio(data["calls"], data["household_days"]),
        "cached_input_share": ratio(data["cached_input_tokens"], data["input_tokens"]),
        "rates": {k: ratio(data["decision_counts"].get(k, 0), n) for k in COUNTS},
        "episode_completeness": ratio(data["episodes"], data["household_days"]),
    }


def aggregate(runs):
    data = {
        k: sum(r[k] for r in runs)
        for k in (
            "calls",
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "episodes",
            "household_days",
            "live_wall_s",
            "replay_wall_s",
        )
    }
    data["decision_counts"] = {
        k: sum(r["decision_counts"].get(k, 0) for r in runs) for k in (*COUNTS, "deterministic")
    }
    data.update(_rates(data))
    return data


async def _simulate(
    root: Path, output: Path, entry: dict, *, replay: bool,
    end: int = END, wall_seconds: int = 3600, include_mass: bool = False,
):
    scenario, wiring, warm = load_physics(root, entry)
    run = output / entry["run_id"]
    directory = run / "replay" if replay else run
    wiring["intervention"] = entry["intervention"]
    if replay:
        wiring["policy"] = {"kind": "decision_replay", "path": str(run / "trace/decision_batches.jsonl")}
    else:
        wiring["policy"] = entry["policy"]
        attempts = entry["households"] * ((end - START) // scenario.decision_check_s) * 3
        wiring["live_smoke"] = {
            "stage": entry["run_id"],
            "budget": {
                "max_attempts": attempts,
                "max_input_tokens": attempts * 3840,
                "max_output_tokens": attempts * 256,
                "wall_seconds": wall_seconds,
            },
        }
    meter = Paths(scenario, include_mass=include_mass)
    started = time.monotonic()
    status = await run_closed_loop(
        scenario=scenario,
        wiring=wiring,
        config_dir=root,
        repo_root=root,
        run_dir=directory,
        physical_warmup=warm,
        live=not replay,
        trace_names={"decision_batches", "canonical_outputs"},
        checkpoint_interval_ticks=10000,
        step_observer=None if replay else meter.step,
        segment_observer=None if replay else meter.segments,
    )
    elapsed = time.monotonic() - started
    if status["completed_s"] != end or status["status"] != "completed" or status["energy_balance_violations"]:
        raise RuntimeError("Invalid simulation horizon or energy balance")
    if not replay:
        meter.save(directory / "trace/paths.npz")
    write_json(directory / "status.json", status)
    return status, elapsed


def summarize(root, output, entry, people, status, live_s, replay_s):
    run = output / entry["run_id"]
    live_file = run / "trace/canonical_outputs.jsonl"
    replay_file = run / "replay/trace/canonical_outputs.jsonl"
    identical = live_file.stat().st_size > 0 and live_file.read_bytes() == replay_file.read_bytes()
    if not identical:
        raise ValueError("Canonical replay diverged")
    rows, stats = measure(run / "trace", root / entry["group"], people)
    write_json(run / "paired.json", rows)
    budget = status["live"]["budget"]
    data = {
        "run_id": entry["run_id"],
        "variant": entry["variant"],
        "group": entry["group"],
        "decision_counts": status["decision_counts"],
        "live_wall_s": live_s,
        "replay_wall_s": replay_s,
        "household_days": len(people) * 2,
        "episodes": sum(r["episode"] for r in rows),
        "calls": budget["attempts"],
        "replay_byte_identical": identical,
        "canonical_sha256": sha(live_file),
        "provider_valid": bool(
            budget["attempts"]
            and not budget["stopped_reason"]
            and not status["decision_counts"]["failed"]
        ),
        **{k: budget[k] for k in ("cached_input_tokens", "input_tokens", "output_tokens")},
        **stats,
    }
    data.update(_rates(data))
    data["scientific_acceptance"] = bool(
        data["provider_valid"]
        and status["status"] == "completed"
        and status["energy_balance_violations"] == 0
        and data["episode_completeness"] == 1
        and data["overall"]["offers"] == len(people)
    )
    return data, rows


def comparisons(runs, paired):
    shifts = {}
    for with_memory, minus in ((runs[0], runs[1]), (runs[2], runs[3])):

        def diff(a, b):
            return a - b if a is not None and b is not None else None

        def delta(day, key, on=with_memory, off=minus):
            return diff(on["days"][day][key], off["days"][day][key])

        shifts[with_memory["group"]] = {
            "day1_acceptance_gap": delta(0, "acceptance_rate"),
            "day2_acceptance_gap": delta(1, "acceptance_rate"),
            "day2_minus_day1_acceptance_gap": diff(
                delta(1, "acceptance_rate"), delta(0, "acceptance_rate")
            ),
            "retention_gap": diff(
                with_memory["accepted_again_given_day1"], minus["accepted_again_given_day1"]
            ),
            "day2_event_kWh_gap": delta(1, "event_delta_kWh"),
            "day2_C19_Kh_gap": delta(1, "C19_Kh_mean"),
            "day2_applied_K_gap": delta(1, "applied_K_per_offer"),
        }
    return {"AS1_minus_Mminus": shifts, "gold_vs_kimi": paired_tost(paired["Gold"], paired["Kimi"])}


async def execute(path: Path, output: Path) -> bool:
    suite, cohort = validate_suite(path)
    root = path.parent
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    report: dict[str, Any] = {
        "suite_sha256": sha(path),
        "python": sys.version.split()[0],
        "runs": [],
        "references": {},
        "units": "Private meter kWh, arm minus B. Event 17-19, rebound 19-23, comfort 17-23 CET. "
        "Cold and service in K h per household-evening. Calls count provider attempts.",
        "scientific_acceptance": False,
        "provider_valid": False,
        "errors": [],
    }
    summary = output / "gate4_summary.json"
    paired = {}
    for group, (n, _, _) in GROUPS.items():
        for label in ("B", "P1"):
            folder = root / group
            rows, stats = measure(folder / label, folder, cohort[:n])
            report["references"][f"{group}/{label}"] = stats
            write_json(output / group / f"{label}_paired.json", rows)
    completed = []
    for entry in suite["runs"]:
        try:
            status, seconds = await _simulate(root, output, entry, replay=False)
            completed.append((entry, status, seconds))
            print(entry["run_id"], "finished", round(seconds, 2), flush=True)
        except (ValueError, OSError, RuntimeError) as exc:
            report["errors"].append(
                {"run_id": entry["run_id"], "stage": "live", "error": type(exc).__name__}
            )
            write_json(summary, report)
            # Stop sending requests, but audit every already completed run.
            break
    for entry, status, seconds in completed:
        try:
            _, replay_s = await _simulate(root, output, entry, replay=True)
            stats, rows = summarize(
                root, output, entry, cohort[: entry["households"]], status, seconds, replay_s
            )
            report["runs"].append(stats)
            if entry["variant"] in ("Gold", "Kimi"):
                paired[entry["variant"]] = rows
        except (ValueError, OSError, RuntimeError) as exc:
            report["errors"].append(
                {"run_id": entry["run_id"], "stage": "replay", "error": type(exc).__name__}
            )
        write_json(summary, report)
    runs = report["runs"]
    complete = len(runs) == len(suite["runs"]) and not report["errors"]
    if complete:
        report.update(comparisons(runs, paired))
    report.update(
        aggregate=aggregate(runs),
        suite_wall_s=time.monotonic() - started,
        replay_byte_identical=complete and all(r["replay_byte_identical"] for r in runs),
        provider_valid=complete and all(r["provider_valid"] for r in runs),
        scientific_acceptance=complete and all(r["scientific_acceptance"] for r in runs),
    )
    write_json(summary, report)
    if report["errors"]:
        raise RuntimeError(f"Gate 4 run failures: {report['errors']}")
    return report["scientific_acceptance"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--live-loopback", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 10) or sys.prefix == sys.base_prefix:
        parser.error("Expected an isolated Python 3.10+ simulation venv")
    path = args.suite.resolve()
    if args.preflight:
        validate_suite(path)
        return 0
    if not args.output or args.output.resolve().is_relative_to(path.parent):
        parser.error("Use a fresh output path outside the immutable suite")
    return 0 if asyncio.run(execute(path, args.output.resolve())) else 1


if __name__ == "__main__":
    raise SystemExit(main())
