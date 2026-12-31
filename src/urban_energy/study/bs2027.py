"""Building Simulation 2027. Fixed-CET Tier S production matrix and paired replay."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from ..behavior.llm.persona import PersonaConfig, load_personas
from ..nonhvac_fast.params import ApplianceParameters
from . import bs2027_audit as audit
from . import bs2027_metrics as metrics
from .gate4 import GOLD, KIMI, aggregate, load_physics, sha
from .gate4_metrics import DAY, START
from .warmup import digest

SCHEMA = "bs2027.v1"
SEEDS = (202701, 202702, 202703)
ALPHAS = (0.25, 1.0)
STRATA = ("HP_Individual", "HP_Collective", "No-HP_Individual", "No-HP_Collective")
END = START + 9 * DAY
CAP = 7200
WEATHER = "january_24d.epw"
PROMPTS = "frozen_prompts_200.json"
CPU = ("B", "P1", "P1plus")
PENALTIES = {"prior_discomfort_beta": 0.5, "prior_withdrawal_gamma": 0.75}


def ordered(rows):
    selected = []
    for split, count in (("dev_16", 4), ("val_48", 12)):
        subset = [r for r in rows if r["split"] == split]
        if Counter(r["stratum"] for r in subset) != dict.fromkeys(STRATA, count):
            raise ValueError("Tier S stratum mismatch")
        selected.extend(subset)
    if len(rows) != 64 or any(
        len({r[k] for r in rows}) != 64 for k in ("household_id", "runtime_agent_id")
    ):
        raise ValueError("Expected 64 distinct Tier S dwellings")
    return selected


def group_id(seed, alpha, count=64):
    return f"s{seed}_a{round(100 * alpha):03d}_{count}hh"


def groups():
    for seed in SEEDS:
        for alpha in ALPHAS:
            for count in (64, 16):
                yield seed, alpha, count


def intervention(arm):
    return {"arm": arm, "days": 7 if arm == "V" else 0}


def experiments():
    """Order B before each V comparison. M− uses the same AS1 B trajectory."""
    from .gate4 import decision_policy

    runs = []
    for variant in ("AS1", "AS1_Mminus", "AS1_T03", "AS1_Gold"):
        for seed, alpha, count in groups():
            if (count == 64) != (variant in {"AS1", "AS1_Mminus"}):
                continue
            if variant == "AS1_Gold" and (seed, alpha) != (SEEDS[0], ALPHAS[0]):
                continue
            group = group_id(seed, alpha, count)
            base = "AS1" if variant == "AS1_Mminus" else variant
            for arm in ("V",) if variant == "AS1_Mminus" else ("B", "V"):
                runs.append(
                    {
                        "run_id": f"{group}_{variant}_{arm}",
                        "group": group,
                        "variant": variant,
                        "households": count,
                        "seed": seed,
                        "room_feedback_alpha": alpha,
                        "intervention": intervention(arm),
                        "physics": f"{group}/physics.json",
                        "warmup": f"{group}/warmup.json",
                        "matched_llm_B": f"{group}_{base}_B",
                        "matched_cpu_B": f"{group_id(seed, alpha)}/B",
                        "policy": decision_policy(
                            GOLD if variant == "AS1_Gold" else KIMI,
                            memory=variant != "AS1_Mminus",
                            temperature=0.3 if variant == "AS1_T03" else 0.0,
                        ),
                    }
                )
    return runs


async def simulate_pair(root, output, entry):
    """Run from the immutable artifact twice, feeding only the decision log to replay."""
    from .gate4 import _rates, _simulate, sha

    status, live_s = await _simulate(
        root, output, entry, replay=False, end=END, wall_seconds=CAP, include_mass=True
    )
    _, replay_s = await _simulate(
        root, output, entry, replay=True, end=END, wall_seconds=CAP, include_mass=True
    )
    folder = output / entry["run_id"]
    canon = "trace/canonical_outputs.jsonl"
    path = folder / canon
    if path.stat().st_size == 0 or path.read_bytes() != (folder / "replay" / canon).read_bytes():
        raise ValueError("Independent physical replay diverged")
    if (folder / "replay/llm_calls.jsonl").exists():
        raise ValueError("Replay attempted an LLM call")
    budget = status["live"]["budget"]
    counts = status["decision_counts"]
    with (folder / "trace/episodes.jsonl").open() as stream:
        episodes = sum(1 for _ in stream)
    result = {
        **{
            key: entry[key]
            for key in (
                "run_id",
                "group",
                "variant",
                "seed",
                "households",
                "room_feedback_alpha",
                "matched_llm_B",
                "matched_cpu_B",
            )
        },
        "arm": entry["intervention"]["arm"],
        "temperature": entry["policy"]["llm"]["temperature"],
        "memory_enabled": entry["policy"]["memory_enabled"],
        "replay_byte_identical": True,
        "canonical_sha256": sha(path),
        "decision_counts": counts,
        "live_wall_s": live_s,
        "replay_wall_s": replay_s,
        "household_days": entry["households"] * 9,
        "episodes": episodes,
        "calls": budget["attempts"],
        "energy_balance_violations": status["energy_balance_violations"],
        "provider_valid": not budget["stopped_reason"] and not counts["failed"],
        **{k: budget[k] for k in ("cached_input_tokens", "input_tokens", "output_tokens")},
    }
    result.update(_rates(result))
    return result


def expected_files():
    files = {
        KIMI,
        GOLD,
        PROMPTS,
        WEATHER,
        "cohort.json",
        "model-files.json",
        "scripts/run_caas_qwen4_closed_loop.py",
        "wheelhouse/json_repair-0.64.0-py3-none-any.whl",
        "wheelhouse/urban_energy-0.1.0-py3-none-any.whl",
    }
    for seed, alpha, count in groups():
        files.update(f"traces_{seed}/{f}" for f in ("household_metadata.json", "traces.npz"))
        group = group_id(seed, alpha, count)
        files.update(f"{group}/{f}" for f in ("physics.json", "warmup.json"))
        if count == 16:
            files.add(f"{group}/subset_check.json")
        else:
            for label in CPU:
                files.update(
                    f"{group}/{label}/{f}"
                    for f in (
                        "canonical_outputs.jsonl",
                        "decision_batches.jsonl",
                        "episodes.jsonl",
                        "paths.npz",
                        "reference.json",
                    )
                )
    return files


def describe(root):
    return {
        "schema": SCHEMA,
        "wall_cap_s": CAP,
        "seeds": list(SEEDS),
        "evaluation_start": "2025-01-15T00:00:00+01:00",
        "evaluation_end": "2025-01-24T00:00:00+01:00",
        "warmup_days": 14,
        "recovery_days": 2,
        "weather": WEATHER,
        "daily_heating_DR": {
            "start": "17:00",
            "end": "19:00",
            "days": 7,
            "offered_delta_K": 2.0,
            "direction": "heating",
        },
        "appliance_sha256": ApplianceParameters.default().sha256(),
        "references": {
            group_id(s, a): {label: f"{group_id(s, a)}/{label}" for label in CPU}
            for s, a, n in groups()
            if n == 64
        },
        "P1plus": PENALTIES,
        "runs": experiments(),
        "frozen_prompt_audit": {"path": PROMPTS, **audit.audit_spec()},
        "sha256": {
            str(p.relative_to(root)): sha(p)
            for p in sorted(root.rglob("*"))
            if p.is_file() and p != root / "suite.json"
        },
    }


def validate_suite(path):
    root = path.parent
    suite = json.loads(path.read_text())
    if (
        path.name != "suite.json"
        or any(p.is_symlink() for p in root.rglob("*"))
        or set(suite["sha256"]) != expected_files()
        or suite != describe(root)
    ):
        raise ValueError("BS 2027 manifest, hash or inventory mismatch")
    cohort = json.loads((root / "cohort.json").read_text())
    if ordered(cohort) != cohort:
        raise ValueError("Expected dev_16 followed by val_48")
    for name, n in ((KIMI, 64), (GOLD, 16)):
        texts = load_personas(PersonaConfig(path=str(root / name))).texts
        if set(texts) != {p["runtime_agent_id"] for p in cohort[:n]}:
            raise ValueError("Incorrect biography roster")
    if len((root / WEATHER).read_text().splitlines()) != 576:
        raise ValueError("Expected 24 hourly weather days")
    if len({suite["sha256"][f"traces_{s}/traces.npz"] for s in SEEDS}) != len(SEEDS):
        raise ValueError("Non-HVAC trajectories must vary across seeds")
    for seed in SEEDS:
        with np.load(root / f"traces_{seed}/traces.npz", allow_pickle=False) as z:
            if (
                str(z["appliance_sha256"]) != suite["appliance_sha256"]
                or str(z["start_date"]) != "2025-01-01"
                or list(map(str, z["ids"])) != [p["household_id"] for p in cohort]
                or z["occupancy"].shape != (64, 23 * 96)
            ):
                raise ValueError("Unmatched frozen non-HVAC trajectories")
    for seed, alpha, count in groups():
        group = group_id(seed, alpha, count)
        entry = next(r for r in suite["runs"] if r["group"] == group)
        scenario, wiring, warm = load_physics(root, entry)
        rows = cohort[:count]
        ids = {r["household_id"] for r in rows}
        if (
            scenario.seed_spec.base_seed != seed
            or scenario.horizon_s != END
            or scenario.calendar_start != "2025-01-01T00:00:00+01:00"
            or scenario.thermal_model.value != "rc_2r2c"
            or scenario.equipment_mode.value != "wcc_proportional_terminal"
            or scenario.weather.epw_path != WEATHER
            or scenario.decision_check_s != 900
            or scenario.physics_substep_s != 300
            or wiring["source"]
            != {
                "kind": "nonhvac_fast",
                "path": f"traces_{seed}",
                "appliance_sha256": suite["appliance_sha256"],
            }
            or wiring["heating_control"]
            != {r["household_id"]: r["stratum"].split("_")[1] for r in rows}
            or "policy" in wiring
            or "live_smoke" in wiring
            or wiring.get("dr_events")
            or set(wiring["household_overrides"]) != ids
            or any(
                o["terminal"]["room_feedback_alpha"] != alpha
                for o in wiring["household_overrides"].values()
            )
            or {p.person_id: p.household_id for p in scenario.persons}
            != {r["runtime_agent_id"]: r["household_id"] for r in rows}
            or set(warm.state.households) != ids
            or warm.state.elapsed_s != START
            or warm.calendar_time != suite["evaluation_start"]
            or digest(warm.state.model_dump()) != warm.state_sha256
            or any(h.t_mass_C is None for h in warm.state.households.values())
        ):
            raise ValueError(f"Invalid physical fork {group}")
        if count == 16:
            check = json.loads((root / group / "subset_check.json").read_text())
            if check != {
                "parent": group_id(seed, alpha),
                "warmup": True,
                "B": True,
                "P1": True,
                "evaluated_household_days": 144,
            }:
                raise ValueError("Development parity check failed")
            continue
        for label in CPU:
            info = json.loads((root / group / label / "reference.json").read_text())
            penalties = PENALTIES if label == "P1plus" else dict.fromkeys(PENALTIES, 0.0)
            if (
                info["warmup_sha256"] != warm.state_sha256
                or info["status"] != "completed"
                or info["completed_s"] != END
                or info["energy_balance_violations"] != 0
                or info["steps"] != 864
                or info["penalties"] != penalties
                or info["policy"] != label
                or info["intervention"] != intervention("B" if label == "B" else "V")
            ):
                raise ValueError(f"Invalid CPU reference {group}/{label}")
    prompts = json.loads((root / PROMPTS).read_text())
    if not {r["group"] for r in prompts} <= suite["references"].keys():
        raise ValueError("Unknown frozen prompt group")
    audit.validate_prompts(prompts, cohort, root)
    return suite, cohort


def references(suite, root, output, cohort):
    summaries = {}
    for group, paths in suite["references"].items():
        for label, name in paths.items():
            _, summaries[name] = metrics.measure(
                root / name,
                root / paths["B"],
                cohort,
                "B" if label == "B" else "V",
                output / "references" / group / f"{label}_paired.json",
            )
    return summaries


def report_pair(run, cohort, root, output, author):
    folder = output / run["run_id"]
    subset = cohort[: run["households"]]
    run["dev_16"] = {}
    for comparison, baseline in (
        ("within_policy", output / run["matched_llm_B"] / "trace"),
        ("common_cpu_B", root / run["matched_cpu_B"]),
    ):
        rows, run[comparison] = metrics.measure(
            folder / "trace", baseline, subset, run["arm"], folder / f"{comparison}.json"
        )
        if run["variant"] == "AS1" and run["arm"] == "V":
            dev = [r for r in rows if r["split"] == "dev_16"]
            run["dev_16"][comparison] = metrics.describe_rows(dev)
            if comparison == "within_policy" and run["group"] == group_id(SEEDS[0], ALPHAS[0]):
                author["Kimi"] = dev
        if run["variant"] == "AS1_Gold" and run["arm"] == "V" and comparison == "within_policy":
            author["Gold"] = rows
    run["scientific_acceptance"] = bool(
        run["provider_valid"]
        and run["replay_byte_identical"]
        and run["episode_completeness"] == 1
        and (run["arm"] == "B" or run["calls"] > 0)
    )


def save_report(path, report):
    # A complete, readable snapshot survives cancellation during the next simulation.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, allow_nan=False, separators=(",", ":")) + "\n")
    tmp.replace(path)


async def execute(path: Path, output: Path, *, authorized: bool = False):
    if not authorized or output.resolve().is_relative_to(path.resolve().parent):
        raise ValueError("Use explicit loopback authorization and a fresh external output path")
    suite, cohort = validate_suite(path)
    root = path.parent
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    summary = output / "bs2027_summary.json"
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "suite_sha256": sha(path),
        "python": sys.version.split()[0],
        "units": metrics.UNITS,
        "runs": [],
        "errors": [],
        "provider_valid": False,
        "scientific_acceptance": False,
        "replay_byte_identical": False,
    }
    runs = report["runs"]
    author: dict[str, list] = {}
    stage = "references"
    try:
        report["references"] = references(suite, root, output, cohort)
        save_report(summary, report)
        for entry in suite["runs"]:
            stage = entry["run_id"]
            run = await simulate_pair(root, output, entry)
            report_pair(run, cohort, root, output, author)
            runs.append(run)
            report["aggregate"] = aggregate(runs)
            report["suite_wall_s"] = time.monotonic() - started
            save_report(summary, report)
            print(stage, "replay matched", len(runs), "of", len(suite["runs"]), flush=True)
        stage = "contrasts"
        report["replay_byte_identical"] = len(runs) == 32 and all(
            r["replay_byte_identical"] for r in runs
        )
        report.update(metrics.contrasts(runs, report["references"], author["Gold"], author["Kimi"]))
        save_report(summary, report)
        stage = "frozen_prompt_audit"
        result = await audit.run_audit(
            json.loads((root / PROMPTS).read_text()), output / stage, authorized=authorized
        )
        report[stage] = result
        report["provider_valid"] = result["completed"] and all(r["provider_valid"] for r in runs)
        report["scientific_acceptance"] = bool(
            report["provider_valid"]
            and report["replay_byte_identical"]
            and all(r["scientific_acceptance"] for r in runs)
        )
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        report["errors"].append({"stage": stage, "error": type(exc).__name__})
        raise
    finally:
        report["suite_wall_s"] = time.monotonic() - started
        save_report(summary, report)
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
    if not args.output:
        parser.error("Choose a fresh output directory outside the suite")
    ok = asyncio.run(execute(path, args.output.resolve(), authorized=args.live_loopback))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
