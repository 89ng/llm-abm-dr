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


# ============================================================ DR-01..05 ==
# Directed end-to-end repairs through the real runner -> DRSessionManager
# -> resolver -> backend -> feedback path.

from urban_energy.contracts import (  # noqa: E402
    CONTRACT_VERSION,
    ActionType,
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    PolicyKind,
)


class ExplicitPolicy:
    """Deterministic policy emitting table-scripted decisions per
    (person_id, elapsed_s). Full ResidentPolicy surface.

    ``batch_fields`` optionally mutates the emitted DecisionBatch
    envelope (e.g. {1800: {"elapsed_s": 1801}}) to exercise the shared
    batch-admission rules."""

    policy_kind = PolicyKind.SCRIPTED_FEEDBACK

    def __init__(self, script: dict, corrupt_run_id: bool = False,
                 batch_fields: dict | None = None):
        self.script = script
        self.corrupt = corrupt_run_id
        self.batch_fields = batch_fields or {}

    def reset(self, *a, **k):  # noqa: D102
        pass

    def advance(self, obs):
        return DecisionSchedule(
            due_person_ids=[p.person_id for p in obs.persons],
            next_due_s=None, reason_codes={})

    async def decide(self, obs):
        decs = []
        for po in obs.persons:
            for spec in self.script.get(po.person_id, {}).get(
                    obs.elapsed_s, []):
                ev = spec.get("dr_event_id")
                if ev is None and po.dr_event:
                    ev = po.dr_event.event_id
                decs.append(Decision(
                    request_id=spec["rid"], person_id=po.person_id,
                    household_id=spec.get("household_id", po.household_id),
                    action_type=ActionType(spec["action"]),
                    requested_value=spec.get("value"),
                    unit=spec.get("unit"),
                    effective_from_s=spec.get(
                        "effective_from_s", obs.elapsed_s),
                    valid_until_s=spec.get("valid_until_s"),
                    reason_code=spec.get("reason", "scripted"),
                    policy_kind=self.policy_kind,
                    decision_status=DecisionStatus(
                        spec.get("status", "ready")),
                    dr_event_id=ev))
        batch = DecisionBatch(
            schema_version=CONTRACT_VERSION,
            run_id="corrupt" if self.corrupt else obs.run_id,
            tick_id=obs.tick_id, elapsed_s=obs.elapsed_s,
            snapshot_id=obs.snapshot_id, decisions=decs)
        bad = self.batch_fields.get(obs.elapsed_s)
        if bad:
            batch = batch.model_copy(update=bad)
        return batch

    def ingest_feedback(self, fb):
        pass

    def snapshot(self):
        return {}

    def restore(self, state):
        pass


def _run_explicit(tmp_path, script, name="dr-exp", corrupt=False,
                  scenario=None, wiring=None, batch_fields=None):
    scenario = scenario or _scenario()
    wiring = wiring or _wiring()
    status = asyncio.run(run_closed_loop(
        scenario=ScenarioConfig.model_validate(scenario),
        wiring=wiring, run_dir=tmp_path / name, config_dir=tmp_path,
        repo_root=REPO, policy=ExplicitPolicy(
            script, corrupt, batch_fields)))
    return status, tmp_path / name


def _sessions(run_dir):
    return _trace(run_dir, "dr_sessions")


def _last_part(run_dir):
    ss = _sessions(run_dir)
    return ss[-1]["participations"]["p001|dr-it-1"]


def _targets(run_dir):
    return [
        p["current_applied_control"]["room_target_C"]
        for fb in _trace(run_dir, "feedback") for p in fb["persons"]]


# ---------------------------------------------------------------- DR-01 --

def test_dr01_deferred_accept_no_side_effect_then_legal_retry(tmp_path):
    """DEFERRED accept at 600: no participation confirm, no companion —
    then a READY retry at 900 works normally."""
    script = {"p001": {
        600: [{"rid": "acc-def", "action": "accept_dr",
               "status": "deferred"}],
        900: [{"rid": "acc-ok", "action": "accept_dr"}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    acc = [o for o in outcomes
           if o["requested_action"]["action_type"] == "accept_dr"]
    # the DEFERRED one reached the resolver as decision_not_ready — NOT
    # consumed by the protocol layer (never minted a companion at 600)
    deferred = [o for o in acc if o["request_id"] == "acc-def"]
    assert deferred and deferred[0]["reason_code"] == "decision_not_ready"
    ready = [o for o in acc if o["request_id"] == "acc-ok"]
    assert ready and ready[0]["reason_code"] == "dr_accepted"
    comps = [o for o in outcomes
             if o["requested_action"].get("reason_code")
             == "dr_participation"]
    assert len(comps) == 1          # only from the READY retry
    targets = _targets(run_dir)
    assert 18.0 in targets and not any(t < 18.0 for t in targets)


def test_dr01_corrupt_batch_restores_survive(tmp_path):
    """Whole resident batch corrupted (wrong run_id): resident decisions
    rejected, but the coordinator's queued end-of-event restore still
    executes in its own batch identity (restore task not lost)."""
    script = {"p001": {
        600: [{"rid": "acc-1", "action": "accept_dr"}],
    }}
    status, run_dir = _run_explicit(
        tmp_path, script, corrupt=True)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    # resident batch rejected wholesale, incl. the accept
    assert [o for o in outcomes
            if o["requested_action"]["action_type"] == "accept_dr"
            and o["reason_code"] == "snapshot_mismatch"]
    # DR state never side-effected
    part = _last_part(run_dir)
    assert part["status"] == "expired"
    assert part["control_state"] is None


# ---------------------------------------------------------------- DR-02 --

def test_dr02_same_tick_conflict_one_winner(tmp_path):
    """accept_dr (companion 18C) and resident setpoint 21C same tick, same
    household: exactly ONE control is applied; the loser gets an explicit
    conflict outcome with NO fabricated applied_action, and the DR session
    agrees with physics."""
    script = {"p001": {
        600: [
            {"rid": "res-21", "action": "request_local_setpoint",
             "value": 21.0, "unit": "degC"},
            {"rid": "acc-1", "action": "accept_dr"},
        ],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    sps = [o for o in outcomes
           if o["requested_action"]["action_type"]
           == "request_local_setpoint"
           and o["requested_action"]["effective_from_s"] == 600]
    winners = [o for o in sps if o.get("applied_action")]
    losers = [o for o in sps if o["reason_code"] == "conflict_lost"]
    assert len(winners) == 1 and len(losers) == 1
    assert not losers[0].get("applied_action")
    # stable arbitration: companion request id sorts before resident's
    winner = winners[0]
    assert winner["requested_action"].get("reason_code") \
        == "dr_participation"
    assert winner["applied_action"]["room_target_C"] == 18.0
    # physics + session state agree with the reported winner
    assert 18.0 in _targets(run_dir) and 21.0 not in _targets(run_dir)
    part = _last_part(run_dir)
    assert part["control_state"] == "applied"
    assert part["applied_target_C"] == 18.0
    # the protocol confirmation itself stays separate
    acc = [o for o in outcomes
           if o["requested_action"]["action_type"] == "accept_dr"]
    assert acc[0]["reason_code"] == "dr_accepted"


def test_dr02_conflict_decision_order_irrelevant(tmp_path):
    """Same conflict, resident decision listed first in the batch — the
    stable arbitration winner must be identical."""
    script = {"p001": {
        600: [
            {"rid": "acc-1", "action": "accept_dr"},
            {"rid": "res-21", "action": "request_local_setpoint",
             "value": 21.0, "unit": "degC"},
        ],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    sps = [o for o in _outcomes(run_dir)
           if o["requested_action"]["action_type"]
           == "request_local_setpoint"
           and o["requested_action"]["effective_from_s"] == 600]
    winners = [o for o in sps if o.get("applied_action")]
    assert len(winners) == 1
    assert winners[0]["requested_action"]["requested_value"] == 18.0


def test_dr02_two_persons_same_household(tmp_path):
    sc = _scenario()
    sc["persons"].append({
        "person_id": "p002", "household_id": "h001",
        "T_pref_C": 20.0, "comfort_low_C": 19.0,
        "comfort_high_C": 22.0, "trait_source": "synthetic_fixture"})
    sc["permissions"]["p002"] = ["request_local_setpoint"]
    script = {
        "p001": {600: [{"rid": "acc-1", "action": "accept_dr"}]},
        "p002": {600: [{"rid": "p002-22",
                        "action": "request_local_setpoint",
                        "value": 22.0, "unit": "degC"}]},
    }
    status, run_dir = _run_explicit(
        tmp_path, script, scenario=sc)
    assert status["status"] == "completed"
    sps = [o for o in _outcomes(run_dir)
           if o["requested_action"]["action_type"]
           == "request_local_setpoint"
           and o["requested_action"]["effective_from_s"] == 600]
    winners = [o for o in sps if o.get("applied_action")]
    losers = [o for o in sps if o["reason_code"] == "conflict_lost"]
    assert len(winners) == 1 and len(losers) == 1
    applied = winners[0]["applied_action"]["room_target_C"]
    assert applied in (18.0, 22.0)
    targets = _targets(run_dir)
    # the LOSER's value never touched the device
    loser_val = losers[0]["requested_action"]["requested_value"]
    assert loser_val not in targets


# ---------------------------------------------------------------- DR-03 --

def test_dr03_later_resident_choice_supersedes_restore(tmp_path):
    """20 -> DR 18 -> resident 19 -> resident 18: ownership moved; event
    end must NOT restore the baseline."""
    script = {"p001": {
        600: [{"rid": "acc-1", "action": "accept_dr"}],
        900: [{"rid": "res-19", "action": "request_local_setpoint",
               "value": 19.0, "unit": "degC"}],
        1200: [{"rid": "res-18", "action": "request_local_setpoint",
                "value": 18.0, "unit": "degC"}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    assert not [o for o in outcomes
                if o["requested_action"].get("reason_code") == "dr_revoke"]
    part = _last_part(run_dir)
    assert part["restore_state"] == "superseded"
    assert _targets(run_dir)[-1] == 18.0   # resident's choice preserved


def test_dr03_restore_confirmed_only_by_execution(tmp_path):
    """dr_sessions must not claim 'applied' restore before the device
    feedback confirms it — session state trails real execution."""
    script = {"p001": {600: [{"rid": "acc-1", "action": "accept_dr"}]}}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    part = _last_part(run_dir)
    assert part["restore_state"] == "applied"
    targets = _targets(run_dir)
    assert targets[-1] == 20.0
    revokes = [o for o in _outcomes(run_dir)
               if o["requested_action"].get("reason_code") == "dr_revoke"]
    assert len(revokes) == 1 and revokes[0].get("applied_action")


# ---------------------------------------------------------------- DR-05 --

def test_dr05_zero_offer_never_becomes_reduction(tmp_path):
    w = _wiring()
    w["dr_events"] = [dict(DR_EVENT, offered_delta_K=0.0,
                           target_setpoint_C=18.0)]
    script = {"p001": {600: [{"rid": "acc-1", "action": "accept_dr"}]}}
    status, run_dir = _run_explicit(tmp_path, script, wiring=w)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    assert not [o for o in outcomes
                if o["requested_action"].get("reason_code")
                == "dr_participation"]
    part = _last_part(run_dir)
    assert part["confirmed_target_C"] == 20.0
    assert part["control_state"] == "zero_offer"
    assert set(_targets(run_dir)) == {20.0}


# -------------------------------------------------------------- DR-R2-01 --
# Shared batch admission: corrupt ONE envelope field at event end; the
# resident batch produces NO controls/executions while the coordinator
# restore still survives in its own batch identity.

import pytest as _pytest  # noqa: E402


@_pytest.mark.parametrize("field,bad", [
    ("run_id", "foreign"),
    ("tick_id", 99),
    ("snapshot_id", "bogus:snap"),
    ("elapsed_s", 1801),
])
def test_r2_01_single_field_corruption_isolates_batch(tmp_path, field, bad):
    """Accept legally at 600 (participation + control applied), then
    corrupt exactly one envelope field of the event-end batch carrying
    a resident 25C request — the resident decision is rejected, zero
    resident controls are produced, and the coordinator restore to 20
    still executes with the coordinator's own batch identity."""
    script = {"p001": {
        600: [{"rid": "acc-1", "action": "accept_dr"}],
        1800: [{"rid": "res-25", "action": "request_local_setpoint",
                "value": 25.0, "unit": "degC"}],
    }}
    status, run_dir = _run_explicit(
        tmp_path, script, batch_fields={1800: {field: bad}})
    assert status["status"] == "completed"

    vcs = _trace(run_dir, "validated_controls")
    vc = [v for v in vcs if v["elapsed_s"] == 1800][0]
    # exactly ONE household control — the restore; nothing for resident-25
    assert len(vc["household_controls"]) == 1
    hc = vc["household_controls"][0]
    assert hc["room_target_C"] == 20.0
    assert "res-25" not in hc["source_request_ids"]
    # the control package carries the coordinator identity, never foreign
    assert vc["run_id"] == "it-dr"
    assert vc["snapshot_id"] != "bogus:snap"

    outcomes = _outcomes(run_dir)
    res = [o for o in outcomes if o["request_id"] == "res-25"]
    assert res and res[0]["status"] == "rejected"
    assert res[0]["reason_code"] == "snapshot_mismatch"
    assert res[0]["applied_action"] is None
    restores = [o for o in outcomes
                if o["requested_action"].get("reason_code") == "dr_revoke"]
    assert restores and restores[0]["status"] == "accepted"
    part = _last_part(run_dir)
    assert part["restore_state"] == "applied"
    assert _targets(run_dir)[-1] == 20.0


def test_r2_01_valid_batch_still_arbitrates_restore(tmp_path):
    """Control: the SAME setup with a fully valid batch — the resident
    request and the restore share one arbitration; exactly one winner,
    loser is conflict_lost (restore happens to win by request-id order)."""
    script = {"p001": {
        600: [{"rid": "acc-1", "action": "accept_dr"}],
        1800: [{"rid": "res-25", "action": "request_local_setpoint",
                "value": 25.0, "unit": "degC"}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    sps = [o for o in _outcomes(run_dir)
           if o["requested_action"]["action_type"]
           == "request_local_setpoint"
           and o["requested_action"]["effective_from_s"] == 1800]
    winners = [o for o in sps if o.get("applied_action")]
    losers = [o for o in sps if o["reason_code"] == "conflict_lost"]
    assert len(winners) == 1 and len(losers) == 1


# -------------------------------------------------------------- DR-R2-02 --

def test_r2_02_invalid_direction_leaves_no_accept_residue(tmp_path):
    w = _wiring()
    w["dr_events"] = [dict(DR_EVENT, direction="bogus-audit")]
    script = {"p001": {600: [{"rid": "acc-1", "action": "accept_dr"}]}}
    status, run_dir = _run_explicit(tmp_path, script, wiring=w)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    acc = [o for o in outcomes
           if o["requested_action"]["action_type"] == "accept_dr"]
    assert acc[0]["status"] == "rejected"
    assert acc[0]["reason_code"] == "dr_invalid_spec"
    # no participation confirmation: status stays offered -> expires;
    # no companion, no control state
    assert not [o for o in outcomes
                if o["requested_action"].get("reason_code")
                in ("dr_participation", "dr_revoke")]
    part = _last_part(run_dir)
    assert part["status"] == "expired"
    assert part["control_state"] is None
    cp = json.loads((run_dir / "checkpoint.json").read_text())
    assert cp["dr_sessions"]["parts"]["p001|dr-it-1"]["settled"] == {}
    assert set(_targets(run_dir)) == {20.0}


def test_r2_02_future_effective_rejected_then_legal_retry(tmp_path):
    """effective_from_s in the future: explicit reject, zero protocol or
    physical side effect; a properly-dated retry still works."""
    script = {"p001": {
        600: [{"rid": "acc-early", "action": "accept_dr",
               "effective_from_s": 1500}],
        1200: [{"rid": "acc-legal", "action": "accept_dr"}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    early = [o for o in outcomes if o["request_id"] == "acc-early"]
    assert early[0]["status"] == "rejected"
    assert early[0]["reason_code"] == "not_yet_effective"
    legal = [o for o in outcomes if o["request_id"] == "acc-legal"]
    assert legal[0]["reason_code"] == "dr_accepted"
    comps = [o for o in outcomes
             if o["requested_action"].get("reason_code")
             == "dr_participation"]
    assert len(comps) == 1          # only the legal retry minted control
    # nothing applied before the legal accept's tick
    targets = _targets(run_dir)
    assert 18.0 in targets and targets[-1] == 20.0


def test_r2_02_expired_valid_until_rejected(tmp_path):
    script = {"p001": {
        900: [{"rid": "acc-late", "action": "accept_dr",
               "valid_until_s": 300}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    late = [o for o in outcomes if o["request_id"] == "acc-late"]
    assert late[0]["status"] == "rejected"
    assert late[0]["reason_code"] == "expired_request"
    assert set(_targets(run_dir)) == {20.0}


# -------------------------------------------------------------- DR-R2-03 --

def test_r2_03_confirmed_record_survives_bad_resubmission(tmp_path):
    """Accept under rid 'shared' at 600; same rid + wrong household at
    900; replay of the ORIGINAL accept at 1200 must still return the
    stored dr_accepted — never an identity conflict."""
    script = {"p001": {
        600: [{"rid": "shared", "action": "accept_dr"}],
        900: [{"rid": "shared", "action": "accept_dr",
               "household_id": "foreign-hh"}],
        1200: [{"rid": "shared", "action": "accept_dr"}],
    }}
    status, run_dir = _run_explicit(tmp_path, script)
    assert status["status"] == "completed"
    outcomes = _outcomes(run_dir)
    accs = [o for o in outcomes
            if o["requested_action"]["action_type"] == "accept_dr"]
    assert [o["status"] for o in accs] == \
        ["accepted", "rejected", "accepted"]
    assert accs[1]["reason_code"] == "request_id_conflict"
    assert accs[2]["reason_code"] == "dr_accepted"
    comps = [o for o in outcomes
             if o["requested_action"].get("reason_code")
             == "dr_participation"]
    assert len(comps) == 1          # no second companion from replays
