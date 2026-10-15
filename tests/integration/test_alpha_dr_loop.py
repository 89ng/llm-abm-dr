"""Alpha=0 proportional terminal through the real shared DR loop.

runner -> DRSessionManager -> resolver -> backend -> feedback. The resident
keeps a working local setpoint at alpha = 0: comfort adjustments apply,
DR accept executes through the same companion path, event-end restore and
later resident overrides keep their existing ownership semantics.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from urban_energy.contracts import ScenarioConfig
from urban_energy.replay.scripted_policy import (
    PersonConfig,
    ScriptedFeedbackPolicy,
)
from urban_energy.simulation.runner import run_closed_loop

REPO = Path(__file__).resolve().parents[2]

DR_EVENT = {
    "event_id": "dr-alpha-1",
    "start_s": 600,
    "end_s": 1800,
    "offered_delta_K": 2.0,
    "status": "offered",
}


def _scenario() -> dict:
    return {
        "schema_version": "0.1",
        "run_id": "it-alpha-dr",
        "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "calendar_timezone": "Europe/Zurich",
        "horizon_s": 2400,
        "decision_check_s": 300,
        "physics_substep_s": 60,
        "thermal_model": "rc_1r1c",
        "equipment_mode": "wcc_proportional_terminal",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "scripted_feedback",
        "permissions": {
            "p001": ["request_local_setpoint", "accept_dr",
                     "decline_dr", "withdraw_dr"],
        },
        "households": [{
            "household_id": "h001", "building_id": "b001",
            "C_J_K": 10000000.0, "UA_W_K": 100.0,
            "initial_temperature_C": 20.0, "initial_target_C": 20.0,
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


def _wiring() -> dict:
    return {
        "policy": {"kind": "scripted_feedback"},
        "source": {"kind": "synthetic_constant", "occupants_present": 1,
                   "activity_code": "at_home_leisure",
                   "non_hvac_electric_power_W": 150.0},
        "household_overrides": {
            "h001": {
                "emitter": {"ua_emitter_W_K": 200.0, "max_flow_kg_s": 0.02,
                            "fixed_opening": 1.0, "provenance": "synthetic_fixture"},
                "terminal": {"proportional_band_K": 2.5,
                             "close_offset_K": 1.25,
                             "room_feedback_alpha": 0.0,
                             "feedback_reference_C": 20.0,
                             "provenance": "synthetic_fixture"},
            },
        },
        "buildings": {
            "b001": {"building_id": "b001",
                     "wcc": {"t_supply_ref_C": 45.0, "t_out_ref_C": 0.0,
                             "slope": 1.0, "t_supply_min_C": 25.0,
                             "t_supply_max_C": 60.0,
                             "provenance": "synthetic_fixture"}},
        },
        "dr_events": [dict(DR_EVENT)],
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _run(tmp_path, tolerance_K=2.0, name="dr", resume_state=None):
    pol = ScriptedFeedbackPolicy(
        default=PersonConfig(T_pref_C=20.0, dr_tolerance_K=tolerance_K,
                             dr_withdraw_discomfort_s=10**9))
    run_dir = tmp_path / name
    status = asyncio.run(run_closed_loop(
        scenario=ScenarioConfig.model_validate(_scenario()),
        wiring=_wiring(), run_dir=run_dir, config_dir=tmp_path,
        repo_root=REPO, resume_state=resume_state,
        policy=pol))
    return status, run_dir


def _trace(run_dir, name):
    f = run_dir / "trace" / f"{name}.jsonl"
    if not f.exists():
        return []
    return [json.loads(l) for l in f.read_text().splitlines() if l.strip()]


def _outcomes(run_dir):
    seen = []
    for fb in _trace(run_dir, "feedback"):
        seen += fb.get("action_outcomes") or []
    return seen


def test_alpha0_accepts_executes_and_restores_through_shared_loop(tmp_path):
    status, run_dir = _run(tmp_path)
    assert status["status"] == "completed"
    assert status["energy_balance_violations"] == 0

    outcomes = _outcomes(run_dir)
    accepts = [o for o in outcomes
               if o["requested_action"]["action_type"] == "accept_dr"]
    assert len(accepts) == 1
    assert accepts[0]["status"] == "accepted"

    companions = [o for o in outcomes
                  if o["requested_action"].get("policy_kind") == "dr_session"]
    applied = [o for o in companions
               if o["requested_action"].get("reason_code") == "dr_participation"
               and o.get("applied_action")]
    assert applied, "DR companion setpoint must reach the device"
    assert applied[0]["applied_action"]["room_target_C"] == 18.0

    restores = [o for o in companions
                if o["requested_action"].get("reason_code") == "dr_revoke"
                and o.get("applied_action")]
    assert restores, "event-end restore must execute under alpha=0"
    assert restores[0]["applied_action"]["room_target_C"] == 20.0

    # the terminal keeps manual setpoint capability at alpha=0: the applied
    # targets actually moved through the device, not around it
    steps = _trace(run_dir, "step_results")
    targets = {s["next_state"]["households"]["h001"]["room_target_C"]
               for s in steps}
    assert {18.0, 20.0} <= targets
    openings = [s["households"][0]["terminal_opening_end"] for s in steps
                if s["households"][0].get("terminal_opening_end") is not None]
    assert openings and all(0.0 <= u <= 1.0 for u in openings)


def test_alpha0_resident_adjustment_applies_before_event(tmp_path):
    """A resident comfort setpoint request executes physically —
    alpha=0 is not a fixed-terminal mode."""
    scenario = _scenario()
    scenario["households"][0]["initial_temperature_C"] = 17.0
    pol = ScriptedFeedbackPolicy(
        default=PersonConfig(T_pref_C=20.0, dr_tolerance_K=2.0,
                             dr_withdraw_discomfort_s=10**9,
                             response_delay_s=300))
    run_dir = tmp_path / "resident"
    status = asyncio.run(run_closed_loop(
        scenario=ScenarioConfig.model_validate(scenario),
        wiring=_wiring(), run_dir=run_dir, config_dir=tmp_path,
        repo_root=REPO, policy=pol))
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    ordinary = [o for o in outcomes
                if o["requested_action"]["action_type"] == "request_local_setpoint"
                and o["requested_action"].get("policy_kind") != "dr_session"]
    applied = [o for o in ordinary if o.get("applied_action")]
    assert applied, "resident comfort adjustment must reach the device at alpha=0"
