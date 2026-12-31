"""Build all physical references locally. Run with python -m scripts.build_bs2027_suite."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_gate4_suite import (
    ROOT,
    TIER,
    configuration,
    equipment_inputs,
    export_bundle,
    export_residents,
    export_weather,
)
from urban_energy.behavior.llm.decision_schema import decision_response_format
from urban_energy.contracts import OutcomeStatus
from urban_energy.contracts.feasibility import feasible_actions
from urban_energy.nonhvac_fast import simulate
from urban_energy.nonhvac_fast.params import ApplianceParameters
from urban_energy.simulation.resident_runtime import make_decision_policy
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.study.bs2027 import (
    CPU,
    END,
    KIMI,
    PENALTIES,
    PROMPTS,
    SEEDS,
    STRATA,
    WEATHER,
    group_id,
    groups,
    intervention,
    ordered,
)
from urban_energy.study.gate4_metrics import DAY, START, Paths, write_json
from urban_energy.study.warmup import PhysicalWarmupArtifact, run_physical_warmup


class PromptCapture:
    """Select real P1 observations at the pre-decision boundary without changing the policy."""

    def __init__(self, out, scenario, rows, warm, group):
        self.group = group
        self.strata = {r["runtime_agent_id"]: r["stratum"] for r in rows}
        self.policy = make_decision_policy(
            {"persona": {"path": KIMI}, "llm": {"mode": "mock"}},
            scenario,
            out,
            out,
            None,
        )
        self.policy.usual = warm.usual_evening_temp_C
        self.samples: dict[tuple, dict] = {}

    def __call__(self, obs, episodes):
        day, local = divmod(obs.elapsed_s - START, DAY)
        if day >= 7:
            return
        self.policy.memory = episodes
        for p in obs.persons:
            event = p.dr_event
            outcomes = p.previous_action_outcomes
            if event and event.status == "offered" and local == 17 * 3600:
                kind = "offer"
            elif any(o.status in (OutcomeStatus.REJECTED, OutcomeStatus.CLIPPED) for o in outcomes):
                kind = "control"
            elif p.presence and p.comfort_state.continuous_discomfort_s >= 1800:
                kind = "discomfort"
            elif local == 18 * 3600:
                kind = "control_state"
            else:
                continue
            pid = p.person_id
            key = (pid, day, kind)
            if key in self.samples:
                continue
            allowed = feasible_actions(p)
            prior = episodes.latest.get(pid)
            self.samples[key] = {
                "group": self.group,
                "person_id": pid,
                "household_id": p.household_id,
                "stratum": self.strata[pid],
                "day": day + 1,
                "situation": kind,
                "elapsed_s": obs.elapsed_s,
                "messages": self.policy.messages(obs, p, allowed),
                "response_format": decision_response_format(p, allowed),
                "allowed": sorted(a.value for a in allowed),
                "dr_event": event.model_dump(mode="json", exclude_none=True) if event else None,
                "previous_episode": prior.model_dump(mode="json") if prior else None,
            }


def freeze_prompts(out, candidates):
    """Equal strata and first/later days. Prefer actual outcome and discomfort triggers."""
    pool = [p for f in sorted(candidates.glob("*.json")) for p in json.loads(f.read_text())]
    selected: list[dict] = []
    for stratum in STRATA:
        for first in (True, False):
            # At 23:00 the current evening replaces yesterday in the online store.
            # Freeze only pre-close observations with exactly the preceding day's memory.
            rows = {
                hashlib.sha256(json.dumps(p["messages"], sort_keys=True).encode()).hexdigest(): p
                for p in pool
                if p["stratum"] == stratum
                and (p["day"] == 1) == first
                and p["elapsed_s"] % DAY < 23 * 3600
            }
            # Rotate among residents before drawing a second prompt in each cell.
            used: set[str] = set()
            for i in range(25):
                kinds = ("offer", "discomfort", "control")
                priority = kinds[i % 3 :] + kinds[: i % 3] + ("control_state",)
                key = min(
                    rows,
                    key=lambda k: (
                        rows[k]["person_id"] in used,
                        priority.index(rows[k]["situation"]),
                        k,
                    ),
                )
                p = rows.pop(key)
                used.add(p["person_id"])
                selected.append(dict(p, prompt_id=f"frozen-{len(selected):03d}"))
    write_json(out / PROMPTS, selected)


async def prepare(out, work, rows, sc, wiring, group):
    folder = out / group
    target = work / group
    warm = await run_physical_warmup(
        scenario=sc,
        wiring=wiring,
        run_dir=target / "prefix",
        config_dir=out,
        repo_root=out,
        warmup_s=START,
        survey_feedback=True,
    )
    shutil.copyfile(target / "prefix/physical_warmup.json", folder / "warmup.json")
    print(group, "warm", flush=True)
    for label in CPU if len(rows) == 64 else CPU[:2]:
        arm = "B" if label == "B" else "V"
        params = dict(wiring["policy"]["params"])
        if label == "P1plus":
            params.update(PENALTIES)
        policy = dict(wiring["policy"], params=params)
        capture = (
            PromptCapture(out, sc, rows, warm, group) if label == "P1" and len(rows) == 64 else None
        )
        paths = Paths(sc, include_mass=True)
        run_dir = target / label
        status = await run_closed_loop(
            scenario=sc,
            wiring=dict(wiring, policy=policy, intervention=intervention(arm)),
            run_dir=run_dir,
            config_dir=out,
            repo_root=out,
            physical_warmup=warm,
            trace_names={"canonical_outputs", "decision_batches"},
            checkpoint_interval_ticks=10000,
            step_observer=paths.step,
            segment_observer=paths.segments,
            observation_observer=capture,
        )
        if (
            status["status"] != "completed"
            or status["completed_s"] != END
            or status["energy_balance_violations"]
        ):
            raise RuntimeError(f"Incomplete CPU reference {group}/{label}")
        if capture:
            await capture.policy.mock_http_client.aclose()
            write_json(work / "candidates" / f"{group}.json", list(capture.samples.values()))
        ref = (folder if len(rows) == 64 else target / "check") / label
        paths.save(ref / "paths.npz")
        for name in ("canonical_outputs.jsonl", "decision_batches.jsonl", "episodes.jsonl"):
            shutil.copyfile(run_dir / "trace" / name, ref / name)
        write_json(
            ref / "reference.json",
            {
                "arm": arm,
                "policy": label,
                "warmup_sha256": warm.state_sha256,
                "intervention": intervention(arm),
                "penalties": {k: params.get(k, 0.0) for k in PENALTIES},
                **{
                    k: status[k]
                    for k in ("status", "steps", "energy_balance_violations", "completed_s")
                },
            },
        )
        print(group, label, status["steps"], flush=True)


def prepare_group(*args):
    asyncio.run(prepare(*args))


def check_dev(out, work, seed, alpha):
    full = out / group_id(seed, alpha)
    dev = group_id(seed, alpha, 16)
    base = PhysicalWarmupArtifact.read(full / "warmup.json")
    warm = PhysicalWarmupArtifact.read(out / dev / "warmup.json")
    for hid, state in warm.state.households.items():
        if (
            state != base.state.households[hid]
            or warm.usual_evening_temp_C[hid] != base.usual_evening_temp_C[hid]
        ):
            raise ValueError(f"Warmup mismatch {dev}/{hid}")
    for label in ("B", "P1"):
        small = work / dev / "check" / label
        with np.load(full / label / "paths.npz") as large, np.load(small / "paths.npz") as subset:
            if len(subset.files) != 32 or any(
                not np.array_equal(large[k], subset[k]) for k in subset.files
            ):
                raise ValueError(f"Development paths mismatch {dev}/{label}")
        records = set((full / label / "episodes.jsonl").read_text().splitlines())
        subset_records = set((small / "episodes.jsonl").read_text().splitlines())
        if len(subset_records) != 16 * 9 or not subset_records <= records:
            raise ValueError(f"Development episodes mismatch {dev}/{label}")
    write_json(
        out / dev / "subset_check.json",
        {
            "parent": full.name,
            "warmup": True,
            "B": True,
            "P1": True,
            "evaluated_household_days": 16 * 9,
        },
    )


def build(out, workers):
    out.mkdir(parents=True, exist_ok=False)
    rows = ordered(json.loads((TIER / "tier_s.json").read_text())["rows"])
    export_residents(out, rows)
    export_weather(out, WEATHER, 24)
    normalized, equipment = equipment_inputs(rows)
    appliance_sha = ApplianceParameters.default().sha256()
    with tempfile.TemporaryDirectory(prefix="bs2027-") as tmp, ProcessPoolExecutor(workers) as executor:
        work = Path(tmp)
        bundle = export_bundle(work, rows)
        pending = []
        for seed in SEEDS:
            traces = simulate(bundle, start_date="2025-01-01", n_days=23, seed=seed)
            if traces.appliance_sha256 != appliance_sha:
                raise ValueError("Appliance parameter drift")
            trace_path = f"traces_{seed}"
            traces.write(out / trace_path)
            print(seed, "traces", traces.private_meter_w.shape, flush=True)
            for s, alpha, count in groups():
                if s != seed:
                    continue
                group = group_id(seed, alpha, count)
                sc, wiring = configuration(
                    out,
                    group,
                    rows[:count],
                    normalized,
                    equipment,
                    appliance_sha,
                    alpha=alpha,
                    seed=seed,
                    evaluation_days=9,
                    weather=WEATHER,
                    traces=trace_path,
                )
                pending.append(
                    executor.submit(prepare_group, out, work, rows[:count], sc, wiring, group)
                )
        for job in pending:
            job.result()
        for seed, alpha, count in groups():
            if count == 16:
                check_dev(out, work, seed, alpha)
        freeze_prompts(out, work / "candidates")
    print("Verified all references and dev subsets", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "outputs/bs2027_suite")
    parser.add_argument("--workers", type=int, default=8)
    opts = parser.parse_args()
    build(opts.out.resolve(), opts.workers)
