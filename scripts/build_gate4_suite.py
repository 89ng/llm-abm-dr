"""Prepare the fixed Gate 4 workloads locally from the verified Tier S inputs.

Run from the repository root with PYTHONPATH=src. Only the explicitly exported
inputs and references under outputs/gate4_suite are intended for transfer.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import tempfile
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import numpy as np

from urban_energy.behavior.llm.persona import PersonaConfig, load_personas
from urban_energy.behavior.llm.persona_v4 import (
    EVENING,
    load_persona_evidence,
    validate_biography_v4,
)
from urban_energy.building_assignment import load_verified_bundle
from urban_energy.contracts import ScenarioConfig
from urban_energy.nonhvac_fast import load_bundle, simulate
from urban_energy.nonhvac_fast.compiler import ACTIVITIES
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.study.cohort import WEATHER_FILE, EngineeringPriors, build_run_config
from urban_energy.study.comfort_metrics import stated_tolerance
from urban_energy.study.equipment import (
    freeze_equipment_profile,
    load_survey_rows,
    survey_by_household,
)
from urban_energy.study.gate4 import GOLD, GROUPS, KIMI, describe
from urban_energy.study.gate4_metrics import END, START, Paths, write_json
from urban_energy.study.normalization import freeze_profile, load_inputs
from urban_energy.study.warmup import run_physical_warmup

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/local"
TIER = ROOT / "outputs/wave2a/tier_s"
ASSIGNMENTS = ROOT / "outputs/postal_matching_2026-11-25/assignments_final"


def select(rows):
    dev = [r for r in rows if r["split"] == "dev_16"]
    val = [r for r in rows if r["split"] == "val_48"]
    strata = ("HP_Individual", "HP_Collective", "No-HP_Individual", "No-HP_Collective")
    chosen = dev + [r for s in strata for r in [v for v in val if v["stratum"] == s][:4]]
    for subset, n in ((dev, 4), (chosen, 8)):
        if Counter(r["stratum"] for r in subset) != dict.fromkeys(strata, n):
            raise ValueError("Tier S stratum mismatch")
    if len({r["runtime_agent_id"] for r in chosen}) != 32:
        raise ValueError("Duplicate household")
    return chosen


def export_residents(out: Path, rows):
    evidence = load_persona_evidence(DATA)
    dev = {r["runtime_agent_id"] for r in rows[:16]}
    for name in (KIMI, GOLD):
        lib = load_personas(PersonaConfig(path=str(TIER / name))).texts
        expected = dev if name == GOLD else {r["runtime_agent_id"] for r in rows}
        if not expected <= set(lib) or (name == GOLD and set(lib) != dev):
            raise ValueError("Biography crosswalk mismatch")
        selected = []
        for r in rows:
            pid = r["runtime_agent_id"]
            if pid in expected:
                errors = validate_biography_v4(lib[pid], evidence[pid])
                if errors:
                    raise ValueError((pid, errors))
                selected.append({"id": pid, "background_story": lib[pid]})
        write_json(out / name, selected)
    cohort = []
    for r in rows:
        e = evidence[r["runtime_agent_id"]]
        tol = stated_tolerance(e.observed("temperature_range_set_point_change"), e.observed(EVENING))
        cohort.append(
            {
                **{k: r[k] for k in ("runtime_agent_id", "household_id", "stratum", "split")},
                "tolerance": asdict(tol) if tol else None,
            }
        )
    write_json(out / "cohort.json", cohort)


def export_weather(out: Path, filename: str, days: int):
    # No station coordinates or source paths.
    lines = (
        (DATA / "raw/weather" / WEATHER_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    )
    cells = [
        line
        for line in lines
        if line.split(",", 1)[0].isdigit()
        and int(line.split(",")[1]) == 1
        and int(line.split(",")[2]) <= days
    ]
    if len(cells) != days * 24:
        raise ValueError("Incomplete weather")
    (out / filename).write_text("\n".join(cells) + "\n")


def export_bundle(out: Path, rows):
    # The complete fitted model tables are shared, only row-indexed arrays are sampled.
    b = load_bundle(TIER / "nonhvac_bundle")
    ids = list(map(str, b["ids"]))
    indices = [ids.index(r["household_id"]) for r in rows]
    sampled = {k: v[indices] if v.ndim and len(v) == len(ids) else v for k, v in b.items()}
    sampled["building"] = np.array([""] * len(rows))
    folder = out / "nonhvac_bundle"
    folder.mkdir(exist_ok=True)
    np.savez(folder / "population.npz", **sampled)
    write_json(
        folder / "manifest.json",
        {
            "version": 1,
            "activities": ACTIVITIES,
            "households": len(rows),
            "seed": 42,
            "population_sha256": hashlib.sha256((folder / "population.npz").read_bytes()).hexdigest(),
        },
    )
    return folder


def inputs(out: Path, rows):
    export_residents(out, rows)
    export_weather(out, "january.epw", 16)
    folder = export_bundle(out, rows)
    traces = simulate(folder, start_date="2025-01-01", n_days=16, seed=42)
    traces.write(out / "traces")
    return traces.appliance_sha256


def configuration(
    out, group, rows, normalized, equipment, appliance_sha, *, alpha, seed=20261013,
    evaluation_days=2, weather="january.epw", traces="traces",
):
    ids = [r["household_id"] for r in rows]
    profiles = [freeze_profile(normalized.raw[h], "r000") for h in ids]
    cfg = build_run_config(
        ids,
        profiles,
        "wcc_proportional_terminal",
        "r000",
        out,
        data_root=DATA,
        priors=EngineeringPriors(room_feedback_alpha=alpha),
        warmup_days=14,
        evaluation_days=evaluation_days,
        base_seed=seed,
        r2c2_iso={},
        decision_check_s=900,
        physics_substep_s=300,
        dr_enabled=False,
        building_assignments=ASSIGNMENTS,
        equipment_profile=equipment,
        run_id=group,
    )
    sc, wiring = cfg["scenario"], cfg["closed_loop"]
    sc["weather"]["epw_path"] = weather
    sc["note"] = "Fixed CET winter. Independent building prototypes. Solar disabled."
    wiring["weather"].update(portable=True, std_utc_offset_h=1.0)
    wiring["source"] = {"kind": "nonhvac_fast", "path": traces, "appliance_sha256": appliance_sha}
    wiring["heating_control"] = {r["household_id"]: r["heating_control"] for r in rows}
    for record in [*sc["households"], *sc["persons"], *wiring["policy"]["profiles"]]:
        if "building_id" in record:
            record["building_id"] = "prototype_" + record["household_id"]
    scenario = ScenarioConfig.model_validate(sc)
    if scenario.horizon_s != (14 + evaluation_days) * 86400:
        raise ValueError("Unexpected physical horizon")
    folder = out / group
    folder.mkdir(exist_ok=True)
    # Only the physical inputs and control authority are needed by the live workers.
    write_json(
        folder / "physics.json",
        {"scenario": sc, "closed_loop": {k: v for k, v in wiring.items() if k != "policy"}},
    )
    return scenario, wiring


async def prepare(out, group, rows, normalized, equipment, appliance_sha):
    count, alpha, arm = GROUPS[group]
    scenario, wiring = configuration(
        out, group, rows[:count], normalized, equipment, appliance_sha, alpha=alpha
    )
    folder = out / group
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        artifact = await run_physical_warmup(
            scenario=scenario,
            wiring=wiring,
            run_dir=work / "prefix",
            config_dir=out,
            repo_root=out,
            warmup_s=START,
            survey_feedback=True,
        )
        shutil.copyfile(work / "prefix/physical_warmup.json", folder / "warmup.json")
        print(group, artifact.calendar_time, "warm", flush=True)
        for label, intervention in (("B", "B"), ("P1", arm)):
            paths = Paths(scenario)
            rd = work / label
            status = await run_closed_loop(
                scenario=scenario,
                wiring=dict(wiring, intervention={"arm": intervention, "days": 2}),
                run_dir=rd,
                config_dir=out,
                repo_root=out,
                physical_warmup=artifact,
                trace_names={"canonical_outputs", "decision_batches"},
                checkpoint_interval_ticks=10000,
                step_observer=paths.step,
                segment_observer=paths.segments,
            )
            if (
                status["status"] != "completed"
                or status["completed_s"] != END
                or status["energy_balance_violations"]
            ):
                raise ValueError("Failed reference " + group + label)
            ref = folder / label
            paths.save(ref / "paths.npz")
            for filename in ("canonical_outputs.jsonl", "decision_batches.jsonl", "episodes.jsonl"):
                shutil.copyfile(rd / "trace" / filename, ref / filename)
            write_json(
                ref / "reference.json",
                {
                    "arm": intervention,
                    "policy": "survey_feedback_v0",
                    "warmup_sha256": artifact.state_sha256,
                    **{
                        k: status[k]
                        for k in ("status", "steps", "energy_balance_violations", "completed_s")
                    },
                },
            )
            print(group, label, status["steps"], flush=True)


async def build(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    rows = select(json.loads((TIER / "tier_s.json").read_text())["rows"])
    appliance_sha = inputs(out, rows)
    normalized, equipment = equipment_inputs(rows)
    for group in GROUPS:
        await prepare(out, group, rows, normalized, equipment, appliance_sha)
    write_json(out / "suite.json", describe(out))


def equipment_inputs(rows):
    normalized = load_inputs(DATA)
    matched, unresolved, _ = load_verified_bundle(ASSIGNMENTS, DATA)
    equipment = freeze_equipment_profile(
        recipe="survey_primary_v1",
        household_ids=[r["household_id"] for r in rows],
        matched_by_hid=matched,
        survey_by_hid=survey_by_household(normalized.crosswalk, load_survey_rows(DATA)),
        priors=EngineeringPriors(),
        unresolved_match_ids=unresolved,
    )
    return normalized, equipment


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "outputs/gate4_suite")
    asyncio.run(build(parser.parse_args().out.resolve()))
