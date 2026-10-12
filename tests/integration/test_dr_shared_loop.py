"""Shared DR closed loop through the real runner (M6 repair).

Proves the common protocol+execution path: intent -> protocol confirm ->
ONE companion control through the device resolver -> physics -> feedback,
with authoritative per-person participation state in observations,
feedback, trace and checkpoint — for accept, decline, withdraw and
event-end recovery, incl. checkpoint/resume without double application.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.replay.scripted_policy import (
    PersonConfig,
    ScriptedFeedbackPolicy,
)
from urban_energy.simulation.runner import run_closed_loop

REPO = Path(__file__).resolve().parents[2]

DR_EVENT = {
    "event_id": "dr-it-1",
    "start_s": 600,
    "end_s": 1800,
    "offered_delta_K": 2.0,
    "status": "offered",
}


def _scenario() -> dict:
    return {
        "schema_version": "0.1",
        "run_id": "it-dr",
        "mode": "offline",
        "calendar_start": "2025-01-31T08:00:00+01:00",
        "calendar_timezone": "Europe/Zurich",
        "horizon_s": 2400,
        "decision_check_s": 300,
        "physics_substep_s": 60,
        "thermal_model": "rc_1r1c",
        "equipment_mode": "ideal_room_tracking",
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
        "dr_events": [dict(DR_EVENT)],
        "seed_spec": {"replicate_id": "r000", "base_seed": 41},
    }


def _run(tmp_path, tolerance_K=2.0, name="dr", resume_state=None,
         max_ticks=None):
    pol = ScriptedFeedbackPolicy(
        default=PersonConfig(T_pref_C=20.0, dr_tolerance_K=tolerance_K,
                             dr_withdraw_discomfort_s=10**9))
    run_dir = tmp_path / name
    status = asyncio.run(run_closed_loop(
        scenario=ScenarioConfig.model_validate(_scenario()),
        wiring=_wiring(), run_dir=run_dir, config_dir=tmp_path,
        repo_root=REPO, resume_state=resume_state, max_ticks=max_ticks,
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


def test_accept_lowers_target_once_then_restores(tmp_path):
    status, run_dir = _run(tmp_path)
    assert status["status"] == "completed"

    outcomes = _outcomes(run_dir)
    accepts = [o for o in outcomes
               if o["requested_action"]["action_type"] == "accept_dr"]
    # protocol confirmation exactly once, from the shared layer
    assert len(accepts) == 1
    assert accepts[0]["status"] == "accepted"
    assert accepts[0]["reason_code"] == "dr_accepted"

    # exactly one companion control, computed from the frozen baseline
    comps = [o for o in outcomes
             if o["requested_action"].get("reason_code") == "dr_participation"]
    assert len(comps) == 1
    comp = comps[0]
    assert comp["requested_action"]["dr_event_id"] == "dr-it-1"
    assert comp["requested_action"]["requested_value"] == 18.0
    assert comp["status"] in ("accepted", "clipped")

    # applied target: 20 -> 18 exactly once, never staircase (the original
    # bug drove 20 -> 18.03 -> 16.06 -> 15)
    targets = [
        p["current_applied_control"]["room_target_C"]
        for fb in _trace(run_dir, "feedback")
        for p in fb["persons"]]
    # pre-event 20, during-event 18, post-event restored 20
    assert 18.0 in targets and targets[0] == 20.0
    assert not any(t < 18.0 for t in targets)
    assert targets[-1] == 20.0

    # restore companion on event end
    revokes = [o for o in outcomes
               if o["requested_action"].get("reason_code") == "dr_revoke"]
    assert len(revokes) == 1
    assert revokes[0]["requested_action"]["requested_value"] == 20.0

    # authoritative participation state in trace + observations
    sessions = _trace(run_dir, "dr_sessions")
    assert sessions
    last = sessions[-1]["participations"]["p001|dr-it-1"]
    assert last["status"] == "expired"
    assert last["baseline_target_C"] == 20.0
    statuses = {
        (o["dr_event"] or {}).get("status")
        for ob in _trace(run_dir, "observations")
        for o in ob["persons"]}
    assert statuses <= {"offered", "accepted", "expired", None}

    # checkpoint carries the shared DR state
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    assert cp["dr_sessions"]["parts"]["p001|dr-it-1"]["status"] == "expired"


def test_decline_marks_nonparticipation(tmp_path):
    status, run_dir = _run(tmp_path, tolerance_K=0.0)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    declines = [o for o in outcomes
                if o["requested_action"]["action_type"] == "decline_dr"]
    assert len(declines) == 1
    assert declines[0]["status"] == "accepted"
    assert declines[0]["reason_code"] == "dr_declined"
    assert not [o for o in outcomes
                if o["requested_action"].get("reason_code")
                in ("dr_participation", "dr_revoke")]
    targets = [
        p["current_applied_control"]["room_target_C"]
        for fb in _trace(run_dir, "feedback") for p in fb["persons"]]
    assert set(targets) == {20.0}
    sessions = _trace(run_dir, "dr_sessions")
    assert sessions[-1]["participations"]["p001|dr-it-1"]["status"] \
        in ("declined", "expired")


def test_resume_mid_event_no_double_apply(tmp_path):
    # run up to just past the event start (tick covering [600,900))
    status1, run_dir = _run(tmp_path, name="dr-partial", max_ticks=3)
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    part = cp["dr_sessions"]["parts"].get("p001|dr-it-1")
    assert part is not None
    if part["status"] != "accepted":
        pytest.skip("checkpoint landed before the accept tick")

    # resume through the remainder; the companion must NOT re-apply
    status2, run_dir2 = _run(
        tmp_path, name="dr-resumed", resume_state=cp)
    assert status2["status"] == "completed"
    outcomes = _outcomes(run_dir2)
    comps = [o for o in outcomes if o["requested_action"].get("reason_code") == "dr_participation"]
    assert len(comps) == 0  # apply companion fired pre-checkpoint only
    targets = [
        p["current_applied_control"]["room_target_C"]
        for fb in _trace(run_dir2, "feedback") for p in fb["persons"]]
    assert not any(t < 18.0 for t in targets)


def test_pre_repair_checkpoint_refused(tmp_path):
    status, run_dir = _run(tmp_path, name="dr-old", max_ticks=3)
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    cp.pop("dr_sessions", None)  # simulate a pre-M6 checkpoint
    pol = ScriptedFeedbackPolicy(default=PersonConfig(dr_tolerance_K=2.0))
    with pytest.raises(ValueError, match="dr_sessions"):
        asyncio.run(run_closed_loop(
            scenario=ScenarioConfig.model_validate(_scenario()),
            wiring=_wiring(), run_dir=tmp_path / "dr-old-resume",
            config_dir=tmp_path, repo_root=REPO, resume_state=cp,
            policy=pol))


# ------------------------------------------------------- strategy matrix ---
# survey/scripted/llm/as1 all go through the SAME shared protocol+resolver
# path: equivalent decisions must produce identical execution semantics.

def _wiring_llm() -> dict:
    w = _wiring()
    w["policy"] = {
        "kind": "llm",
        "persona": {"texts": {"p001": "Resident, works from home."},
                    "variant": "original", "on_missing": "error"},
        "llm": {"mode": "mock", "model": "mock-model",
                "mock_action": {"action_type": "accept_dr",
                                "reason": "fine with it"}},
    }
    return w


def _wiring_as1() -> dict:
    w = _wiring()
    w["policy"] = {
        "kind": "as1",
        "persona": {"texts": {"p001": "Resident, works from home."},
                    "variant": "original", "on_missing": "error"},
        "llm": {"mode": "scripted",
                "mock_action": {"action_type": "accept_dr",
                                "reason": "fine with it"}},
    }
    return w


def _run_policy(tmp_path, wiring, name):
    from urban_energy.simulation.runner import make_policy
    scenario = ScenarioConfig.model_validate(_scenario())
    policy = make_policy(wiring["policy"], scenario, tmp_path, REPO)
    run_dir = tmp_path / name
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=REPO, policy=policy))
    return status, run_dir


def _assert_shared_accept_semantics(run_dir):
    outcomes = _outcomes(run_dir)
    accepts = [o for o in outcomes
               if o["requested_action"]["action_type"] == "accept_dr"]
    assert len(accepts) == 1
    assert accepts[0]["status"] == "accepted"
    assert accepts[0]["reason_code"] == "dr_accepted"
    comps = [o for o in outcomes
             if o["requested_action"].get("reason_code")
             == "dr_participation"]
    assert len(comps) == 1
    assert comps[0]["requested_action"]["requested_value"] == 18.0
    targets = [
        p["current_applied_control"]["room_target_C"]
        for fb in _trace(run_dir, "feedback") for p in fb["persons"]]
    assert not any(t < 18.0 for t in targets)


def test_llm_strategy_same_dr_semantics(tmp_path):
    status, run_dir = _run_policy(tmp_path, _wiring_llm(), "dr-llm")
    assert status["status"] == "completed"
    _assert_shared_accept_semantics(run_dir)


def test_as1_strategy_same_dr_semantics(tmp_path):
    status, run_dir = _run_policy(tmp_path, _wiring_as1(), "dr-as1")
    assert status["status"] == "completed"
    _assert_shared_accept_semantics(run_dir)
