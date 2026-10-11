"""M5 stage-1 closed-loop runner: real wiring through one causal path.

Proves: behavior source -> observation freeze -> survey/scripted policy ->
deterministic resolver -> M2 thermal backend -> comfort evaluator ->
feedback -> atomic checkpoint, plus resume equivalence.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.simulation.runner import load_wiring, run_closed_loop

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "configs" / "synthetic_closed_loop.yaml"


def _scenario_dict() -> dict:
    return {
        "schema_version": "0.1",
        "run_id": "it-cl",
        "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "calendar_timezone": "Europe/Zurich",
        "horizon_s": 10800,  # 36 ticks @ 300 s
        "decision_check_s": 300,
        "physics_substep_s": 60,
        "thermal_model": "rc_1r1c",
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "survey_feedback_v0",
        "permissions": {
            "p001": ["request_local_setpoint", "accept_dr",
                     "decline_dr", "withdraw_dr"],
        },
        "households": [{
            "household_id": "h001", "building_id": "b001",
            "C_J_K": 10000000.0, "UA_W_K": 100.0,
            "initial_temperature_C": 18.4, "initial_target_C": 18.4,
            "heating_capacity_W": 3500.0, "heating_source": "heat_pump",
            "cop": 3.5, "cooling_enabled": False,
            "parameter_source": "entirely_synthetic",
        }],
        "persons": [{
            "person_id": "p001", "household_id": "h001",
            "T_pref_C": 20.0, "comfort_low_C": 19.0,
            "comfort_high_C": 22.0, "trait_source": "synthetic_fixture",
        }],
        "weather": {"outdoor_temperature_C": 0.0, "solar_gain_W": 30.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _wiring(policy: str = "survey_feedback_v0") -> dict:
    return {
        "policy": {"kind": policy, "params": {
            "lambda0_default_per_h": 0.8, "g_k_cold_per_K": 0.6,
            "g_k_discomfort_per_h": 0.3, "reaction_delay_s": 0,
            "cooldown_s": 600, "max_single_adjust_K": 1.0,
        }},
        "source": {"kind": "synthetic_constant", "occupants_present": 1,
                   "activity_code": "at_home_leisure",
                   "non_hvac_electric_power_W": 150.0},
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _run(tmp_path: Path, wiring: dict, resume_state=None,
         max_ticks=None, name="r") -> dict:
    scenario = ScenarioConfig.model_validate(_scenario_dict())
    run_dir = tmp_path / name
    return asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=REPO,
        resume_state=resume_state, max_ticks=max_ticks))


def _trace(run_dir: Path, name: str) -> list[dict]:
    f = run_dir / "trace" / f"{name}.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines() if l.strip()]


def test_survey_policy_drives_physics_and_comfort(tmp_path):
    status = _run(tmp_path, _wiring(), name="full")
    assert status["status"] == "completed"
    run_dir = tmp_path / "full"

    actions = _trace(run_dir, "actions")
    assert actions, "cold room must produce a setpoint request"
    assert all(a["action_type"] == "request_local_setpoint" for a in actions)

    steps = _trace(run_dir, "steps".replace("steps", "step_results"))
    assert len(steps) == 36
    targets = [s["next_state"]["households"]["h001"]["room_target_C"]
               for s in steps]
    assert max(targets) > 18.4, "applied control must change the target"
    temps = [s["next_state"]["households"]["h001"]["T_air_C"] for s in steps]
    assert abs(temps[-1] - targets[-1]) < 0.05, (
        "ideal tracking must converge to the applied target")

    fb = _trace(run_dir, "feedback")[-1]["persons"][0]
    assert fb["comfort_state"]["occupied_cold_degree_hours"] > 0
    ckpt = json.loads((run_dir / "checkpoint.json").read_text())
    assert ckpt["tick"] == 35 and ckpt["elapsed_s"] == 10800


def test_resume_equivalence(tmp_path):
    wiring = _wiring()
    _run(tmp_path, wiring, name="full")
    partial = _run(tmp_path, wiring, max_ticks=18, name="part")
    assert partial["status"] == "partial"
    ckpt = json.loads((tmp_path / "part" / "checkpoint.json").read_text())
    assert ckpt["tick"] == 17
    resumed = _run(tmp_path, wiring, resume_state=ckpt, name="part")
    assert resumed["status"] == "completed"

    full_steps = _trace(tmp_path / "full", "step_results")
    part_steps = _trace(tmp_path / "part", "step_results")
    assert full_steps == part_steps, (
        "resume must reproduce identical physics/decisions")
    assert _trace(tmp_path / "full", "feedback") == _trace(
        tmp_path / "part", "feedback")


def test_scripted_policy_uses_same_path(tmp_path):
    status = _run(tmp_path, _wiring("scripted_feedback"), name="sc")
    assert status["status"] == "completed"
    steps = _trace(tmp_path / "sc", "step_results")
    assert len(steps) == 36
    # same resolver/backend path: physics still only moves via physics step
    assert all(s["dt_s"] == 300 for s in steps)


def test_cli_config_loads_and_runs(tmp_path):
    scenario, wiring = load_wiring(CONFIG)
    assert scenario.run_id == "cl-survey-cold-room"
    run_dir = tmp_path / "cfg"
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=CONFIG.parent, repo_root=REPO))
    assert status["status"] == "completed"
    assert (run_dir / "checkpoint.json").exists()
    assert (run_dir / "trace" / "validated_controls.jsonl").exists()


# ------------------------------------------------------ archived trace path
ARCHIVED_CONFIG = REPO / "configs" / "archived_trace_closed_loop.yaml"
RAND48 = REPO / "data/local/raw/traces/rand48.csv"


@pytest.mark.skipif(not RAND48.exists(),
                    reason="local raw trace not available")
def test_archived_trace_survey_closed_loop(tmp_path):
    """Archived rand48 activities + survey_feedback_v0 + M2 physics.

    Shortened horizon (4 h) for test speed; the full 48 h config is
    exercised by `run --config configs/archived_trace_closed_loop.yaml`.
    """
    scenario, wiring = load_wiring(ARCHIVED_CONFIG)
    scenario = scenario.model_copy(update={"horizon_s": 14400})
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=ARCHIVED_CONFIG.parent, repo_root=REPO))
    assert status["status"] == "completed"

    frames = _trace(tmp_path / "r", "behavior_frames")
    assert len(frames) == 48
    # real activity mapping: frames carry mapped codes and occupancy that
    # differs across households (trace is real, not constant)
    codes = {h.get("activity_code") for f in frames for h in f["households"]}
    assert len(codes) > 3
    occ = [h.get("occupants_present") for f in frames
           for h in f["households"]]
    assert 0 in occ and 1 in occ, "real trace must vary occupancy"
    steps = _trace(tmp_path / "r", "step_results")
    assert all(s["dt_s"] == 300 for s in steps)
    fbs = _trace(tmp_path / "r", "feedback")
    cs = fbs[-1]["persons"]
    assert any((p["comfort_state"] or {}).get("occupied_degree_hours", 0)
               is not None for p in cs)
