"""Real postal matches, survey traits, fitted appliances and CPU physics. No network."""

import asyncio
import csv
import json
from pathlib import Path

import numpy as np
import pytest

from urban_energy.behavior.llm.persona_v4 import (
    load_persona_evidence,
    validate_biography_v4,
)
from urban_energy.building_assignment import load_verified_bundle
from urban_energy.contracts import ScenarioConfig
from urban_energy.nonhvac_fast import simulate
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.simulation.sources import NonHVACFastBehaviorSource
from urban_energy.study.cohort import EngineeringPriors, build_run_config
from urban_energy.study.compiler_roster import compile_cohort, prepare_roster
from urban_energy.study.equipment import (
    freeze_equipment_profile,
    load_survey_rows,
    survey_by_household,
)
from urban_energy.study.normalization import freeze_profile, load_inputs
from urban_energy.study.tier_s_cohort import AUDIT, select_tier_s

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data/local"


@pytest.fixture(scope="module")
def population(tmp_path_factory):
    folder = tmp_path_factory.mktemp("resident_population")
    profiles = load_persona_evidence(DATA)
    audit = json.loads((ROOT / AUDIT).read_text())
    rows = select_tier_s(profiles, audit)["rows"]
    selected = [profiles[r["runtime_agent_id"]] for r in rows]
    bundle = compile_cohort(selected, folder)
    traces = simulate(bundle, start_date="2025-01-15", n_days=9)
    assert traces.private_meter_w.shape == (64, 864)
    return profiles, audit, rows, traces, folder


def test_compiler_inputs_are_private_and_auditable(population):
    profiles, audit, rows, traces, folder = population
    eligible = set(map(str, audit["summary"]["eligible_ids"]))
    records = prepare_roster(p for p in profiles.values() if p.household_id in eligible)
    assert len(records) == 829
    with (DATA / "raw/households/hvac_flexibility_household_dataset.csv").open() as stream:
        target = {r["household_id"]: r["Occupation_category"] for r in csv.DictReader(stream)}
    assert all(r["Occupation_category"] == target[r["household_id"]] for r in records)
    assert [
        sum(r[k] for r in records)
        for k in ("income_imputed", "housing_type_imputed", "ownership_imputed", "employed_clamped")
    ] == [101, 17, 1, 1]
    assert all(r["Number_of_person_employed"] <= r["Total_number_members"] for r in records)
    assert all(not {"Home", "Address", "Percentage_employed"} & r.keys() for r in records)
    flags = json.loads((folder / "manifest.json").read_text())["roster_flags"]
    assert sum(f["income_imputed"] for f in flags.values()) == 8
    assert flags["181"]["income_imputed"] and profiles["hh_0181"].observed("income") is None
    assert tuple(r["household_id"] for r in rows) == traces.ids
    for phrase in ("owns no smart-home hub", "own no smart-home devices"):
        assert "tenure" not in validate_biography_v4(phrase, profiles["hh_0181"])
    for phrase in ("own dryer", "in-unit dryer"):
        assert not {"laundry_access", "ownership:dryer"} & set(
            validate_biography_v4(phrase, profiles["hh_0547"])
        )
    errors = validate_biography_v4(
        "there is no shared laundry room or fixed booking slot", profiles["hh_0233"]
    )
    assert not {"laundry_booking", "laundry_access"} & set(errors)
    assert "age_band" in validate_biography_v4(
        "45-54", next(p for p in profiles.values() if p.age_band != "45–54")
    )


@pytest.fixture(scope="module")
def frozen(population):
    _, _, _, traces, folder = population
    inputs = load_inputs(DATA)
    ids = list(traces.ids)
    assignments = ROOT / "outputs/postal_matching_2026-11-25/assignments_final"
    matched, unresolved, _ = load_verified_bundle(assignments, DATA)
    equipment = freeze_equipment_profile(
        recipe="survey_primary_v1",
        household_ids=ids,
        matched_by_hid=matched,
        survey_by_hid=survey_by_household(inputs.crosswalk, load_survey_rows(DATA)),
        priors=EngineeringPriors(),
        unresolved_match_ids=unresolved,
    )
    profiles = [freeze_profile(inputs.raw[h], "r000") for h in ids]
    return ids, profiles, assignments, equipment, traces, folder


@pytest.mark.parametrize("alpha", [0.25, 1.0])
def test_tier_s_paired_closed_loop(frozen, alpha, tmp_path):
    asyncio.run(_paired_loop(frozen, alpha, tmp_path))


async def _paired_loop(frozen, alpha, tmp_path):
    ids, profiles, assignments, equipment, traces, folder = frozen
    cfg = build_run_config(
        ids,
        profiles,
        "wcc_proportional_terminal",
        "r000",
        folder,
        data_root=DATA,
        priors=EngineeringPriors(room_feedback_alpha=alpha),
        warmup_days=0,
        evaluation_days=9,
        r2c2_iso={},
        decision_check_s=900,
        physics_substep_s=300,
        dr_enabled=False,
        building_assignments=assignments,
        equipment_profile=equipment,
    )
    scenario = ScenarioConfig.model_validate(cfg["scenario"])
    source = NonHVACFastBehaviorSource(traces)
    source.reset(scenario)
    last = await source.frame(9 * 86400 - 900, 900)
    np.testing.assert_allclose(
        np.asarray([h.non_hvac_electric_power_W for h in last.households], dtype=float),
        traces.private_meter_w[:, -1],
    )
    # Run an entire intervention evening and capture all 64 households.
    scenario = scenario.model_copy(
        update={"calendar_start": "2025-01-15T16:45:00+01:00", "horizon_s": 22500}
    )
    wiring = cfg["closed_loop"]
    survey = wiring["policy"]
    prior = dict(
        survey, params={**survey["params"], "prior_discomfort_beta": 0.4, "prior_withdrawal_gamma": 0.5}
    )
    decision = {
        "kind": "decision_only",
        "llm": {"mode": "mock", "max_in_flight": 8},
        "persona": {"path": str(ROOT / "outputs/wave2a/tier_s/agentsV4_tier_s_64.json")},
    }
    source_dir = tmp_path / "AS1" / "trace"
    replay = {"kind": "decision_replay", "path": str(source_dir / "decision_batches.jsonl")}
    names = {"decision_batches", "canonical_outputs"}
    for label, policy in [
        ("P1", survey),
        ("P1+", prior),
        ("AS1", decision),
        ("M-", dict(decision, memory_enabled=False)),
        ("replay", replay),
    ]:
        status = await run_closed_loop(
            scenario=scenario,
            wiring=dict(wiring, policy=policy, profiles=survey["profiles"], intervention="T"),
            run_dir=tmp_path / label,
            behavior_source=NonHVACFastBehaviorSource(traces),
            config_dir=ROOT,
            repo_root=ROOT,
            trace_names=names,
        )
        assert status["status"] == "completed" and status["thermal_model"] == "rc_2r2c"
        assert len((tmp_path / label / "trace/episodes.jsonl").read_text().splitlines()) == 64
        if label == "AS1":
            assert status["decision_counts"]["strict"] >= 32
    for name in names:

        def result(label, name=name):
            return (tmp_path / label / "trace" / f"{name}.jsonl").read_bytes()

        assert result("P1") == result("P1+")
        assert result("AS1") == result("M-") == result("replay")
