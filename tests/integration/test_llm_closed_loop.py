"""M5 LLM-resident closed loop (D15): real call path over a mock endpoint.

Verifies, through run_closed_loop itself — not a unit harness:

1. persona load -> strict ID match -> actual outbound request bodies each
   carry the correct resident's ORIGINAL background_story (verbatim);
2. mock-LLM decisions -> resolver -> M2 physics -> comfort -> feedback;
3. strict persona mode fails loudly on a missing biography.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import (
    load_wiring, make_policy, run_closed_loop,
)

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "configs" / "llm_mock_closed_loop.yaml"
PERSONAS = json.loads(
    (REPO / "data/fixtures/synthetic/personas/two_residents.json")
    .read_text(encoding="utf-8"))
BIO = {str(r["id"]): r["background_story"] for r in PERSONAS}


def _wiring() -> dict:
    return {
        "policy": {
            "kind": "llm",
            "persona": {
                "texts": BIO,
                "variant": "original",
                "on_missing": "error",
            },
            "llm": {
                "mode": "mock",
                "model": "mock-model",
                "mock_action": {
                    "action_type": "request_local_setpoint",
                    "setpoint_C": 20.5,
                    "reason": "mock",
                },
            },
        },
        "source": {"kind": "synthetic_constant", "occupants_present": 1,
                   "activity_code": "at_home_leisure"},
    }


def _scenario() -> ScenarioConfig:
    return ScenarioConfig.model_validate({
        "schema_version": "0.1", "run_id": "it-llm", "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "horizon_s": 7200, "decision_check_s": 300,
        "physics_substep_s": 60, "thermal_model": "rc_1r1c",
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture", "resident_policy": "llm",
        "permissions": {
            "1": ["request_local_setpoint"],
            "2": ["request_local_setpoint"],
        },
        "households": [
            {"household_id": "h001", "building_id": "b001",
             "C_J_K": 1e7, "UA_W_K": 100.0, "initial_temperature_C": 18.4,
             "initial_target_C": 18.4, "heating_capacity_W": 3500.0,
             "heating_source": "heat_pump", "cop": 3.5,
             "parameter_source": "entirely_synthetic"},
            {"household_id": "h002", "building_id": "b001",
             "C_J_K": 1.2e7, "UA_W_K": 120.0, "initial_temperature_C": 18.1,
             "initial_target_C": 18.1, "heating_capacity_W": 3500.0,
             "heating_source": "heat_pump", "cop": 3.5,
             "parameter_source": "entirely_synthetic"},
        ],
        "persons": [
            {"person_id": "1", "household_id": "h001", "T_pref_C": 20.0,
             "comfort_low_C": 19.0, "comfort_high_C": 22.0},
            {"person_id": "2", "household_id": "h002", "T_pref_C": 21.0,
             "comfort_low_C": 19.5, "comfort_high_C": 23.0},
        ],
        "weather": {"outdoor_temperature_C": 0.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 1},
    })


def test_llm_resident_full_chain(tmp_path):
    scenario = _scenario()
    wiring = _wiring()
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    assert status["status"] == "completed"

    # 1. real outbound prompts carry the right ORIGINAL biography
    requests = policy.mock_endpoint.requests
    assert requests, "LLM must have been called for due residents"
    seen: dict[str, str] = {}
    for body in requests:
        content = body["messages"][0]["content"]
        pid = content.split("resident ")[1].split(" ")[0]
        seen[pid] = content
    assert seen, "no decisions captured"
    for pid, content in seen.items():
        assert BIO[pid] in content, (
            f"resident {pid} prompt lacks its original background_story")
        other = "2" if pid == "1" else "1"
        if other in seen:
            assert BIO[other] not in content
    assert len(seen) == 2  # both residents actually drove real requests

    # 2. decisions -> resolver -> physics -> comfort
    run_dir = tmp_path / "r"
    actions = [json.loads(l) for l in
               (run_dir / "trace" / "actions.jsonl").read_text().splitlines()]
    assert all(a["action_type"] == "request_local_setpoint" for a in actions)
    steps = [json.loads(l) for l in
             (run_dir / "trace" / "step_results.jsonl").read_text()
             .splitlines()]
    t1 = steps[-1]["next_state"]["households"]["h001"]["T_air_C"]
    assert t1 > 18.5, "applied 20.5C target must move room temperature"
    fb = [json.loads(l) for l in
          (run_dir / "trace" / "feedback.jsonl").read_text().splitlines()][-1]
    assert fb["persons"][0]["comfort_state"]["occupied_cold_degree_hours"] > 0


def test_strict_persona_mode_rejects_missing_biography(tmp_path):
    scenario = _scenario()
    wiring = _wiring()
    wiring["policy"]["persona"]["texts"] = {"1": BIO["1"]}  # no bio for "2"
    with pytest.raises(Exception, match="(?i)persona"):
        asyncio.run(run_closed_loop(
            scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
            config_dir=tmp_path, repo_root=REPO))


def test_llm_mock_config_file_runs(tmp_path):
    scenario, wiring = load_wiring(CONFIG)
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=CONFIG.parent, repo_root=REPO))
    assert status["status"] == "completed"
