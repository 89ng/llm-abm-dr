"""Closed-loop integration: causal chain + policy-interchangeability (B06).

The MiniLoop harness drives the SAME observe -> advance -> decide -> resolve
-> physics -> evaluate -> feedback path for every policy kind, proving the
backend/resolver/timing/metrics are policy-agnostic. The scripted policy is a
placeholder for the LLM fixture: same interface, different decision source.
"""
from __future__ import annotations

import asyncio
import math

import pytest

from helpers import (
    ALL_PERMS,
    MiniResolver,
    make_obs,
    make_person_obs,
    make_traits,
    run_loop,
    set_prop,
)
from urban_energy.contracts import DRSpec
from urban_energy.behavior.survey_feedback import (
    DeterministicThresholdPolicy,
    SurveyFeedbackPolicy,
)
from urban_energy.contracts import (
    CONTRACT_VERSION,
    ActionType,
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    PolicyKind,
)
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)


def _survey_policy(**over) -> SurveyFeedbackPolicy:
    base = dict(reaction_delay_s=0, cooldown_s=300, step_K=0.5,
                lambda0_default_per_h=1.5,
                lambda0_by_activity={"at_home": 1.5},
                g_k_cold_per_K=0.0, g_k_hot_per_K=0.0,
                g_k_discomfort_per_h=0.0,
                propensity_lambda_min_factor=1.0)
    base.update(over)
    return SurveyFeedbackPolicy(SurveyFeedbackV0Params(**base))


class ScriptedResidentPolicy:
    """LLM-fixture placeholder: same ResidentPolicy interface, trivial rule —
    one bounded +0.5K request when the room is cold. Proves that the
    observe/decide/resolve/feedback path is policy-kind agnostic (B06)."""

    policy_kind = PolicyKind.LLM  # stands in for the M1 LLM fixture

    def __init__(self) -> None:
        self._done = False

    def reset(self, profiles, seed_spec) -> None:
        self._done = False

    def advance(self, observations) -> DecisionSchedule:
        due = [
            p.person_id for p in observations.persons
            if p.comfort_state.cold_excess_K > 0
        ]
        return DecisionSchedule(
            due_person_ids=due,
            next_due_s=observations.elapsed_s if due else None,
            reason_codes={pid: ["scripted_cold"] for pid in due},
        )

    async def decide(self, observations) -> DecisionBatch:
        decisions = []
        if not self._done:
            for p in observations.persons:
                if p.comfort_state.cold_excess_K > 0:
                    decisions.append(Decision(
                        request_id=f"{observations.run_id}:script:{p.person_id}:0",
                        person_id=p.person_id, household_id=p.household_id,
                        action_type=ActionType.REQUEST_LOCAL_SETPOINT,
                        requested_value=(p.requested_setpoint_C or 20.0) + 0.5,
                        unit="degC",
                        effective_from_s=observations.elapsed_s,
                        valid_until_s=observations.elapsed_s + 1800,
                        reason_code="scripted_cold",
                        policy_kind=self.policy_kind,
                        decision_status=DecisionStatus.READY,
                    ))
                    self._done = True
        return DecisionBatch(
            schema_version=CONTRACT_VERSION, run_id=observations.run_id,
            tick_id=observations.tick_id, elapsed_s=observations.elapsed_s,
            snapshot_id=observations.snapshot_id, decisions=decisions)

    def ingest_feedback(self, feedback) -> None:
        pass

    def snapshot(self) -> dict:
        return {"done": self._done}

    def restore(self, state: dict) -> None:
        self._done = state["done"]


class TestCausalChain:
    def test_request_precedes_physical_response(self) -> None:
        """Decisions never write temperature: T only moves after a validated
        control reaches the physics step. Capacity-limited plant keeps the
        room cold so the hazard trigger actually fires."""
        pol = _survey_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        res = run_loop(pol, T0=17.5, target0=20.0, ticks=48, dt=300,
                       low=19.0, high=22.0, capacity_W=1450.0)
        # find first setpoint request
        first = next(
            (row for row in res.trace
             if any(d["action_type"] == "request_local_setpoint"
                    for d in row["decisions"])),
            None)
        assert first is not None, "policy never requested a setpoint"
        req_val = first["decisions"][0]["requested_value"]
        assert req_val > 20.0  # B01: above the T_pref baseline
        # resolver applied the request; the room did NOT jump to the new
        # target inside the same interval (physics is causal)
        assert first["applied_target_C"] == pytest.approx(req_val)
        assert first["T_end_C"] < req_val
        later = res.trace[first["tick"] + 1]
        assert later["T_start_C"] == pytest.approx(first["T_end_C"])

    def test_comfort_improves_after_adjustment(self) -> None:
        pol = _survey_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        res = run_loop(pol, T0=17.5, target0=18.5, ticks=96, dt=300,
                       low=19.0, high=22.0)
        final = res.trace[-1]
        assert final["cold_excess_K"] == pytest.approx(0.0, abs=0.05)
        # causal trace fields present for the report
        for key in ("elapsed_s", "decisions", "applied_target_C",
                    "T_start_C", "T_end_C", "cold_excess_K"):
            assert key in res.trace[0]


class TestPolicyInterchangeability:
    """B06: scripted (LLM-fixture placeholder) and survey policies traverse
    the identical resolver/physics/evaluator path with identical time grid."""

    @pytest.mark.parametrize("policy_factory", [
        lambda: _survey_policy(),
        lambda: ScriptedResidentPolicy(),
        lambda: DeterministicThresholdPolicy(
            SurveyFeedbackV0Params(reaction_delay_s=0, cooldown_s=300)),
    ])
    def test_same_harness_same_timeline(self, policy_factory) -> None:
        pol = policy_factory()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        res = run_loop(pol, T0=17.5, ticks=48, dt=300, capacity_W=1450.0)
        assert len(res.trace) == 48
        assert [r["elapsed_s"] for r in res.trace] == [i * 300
                                                     for i in range(48)]
        # every decision passed through the resolver and got an outcome
        assert len(res.outcomes) == len(res.decisions)
        for d in res.decisions:
            assert d.policy_kind in (
                PolicyKind.SURVEY_FEEDBACK_V0, PolicyKind.LLM)
            assert d.requested_value is None or isinstance(
                d.requested_value, float)

    def test_policies_may_decide_differently_same_interfaces(self) -> None:
        """Same scenario, two policy kinds: identical tick cadence and
        outcome schema; the decisions themselves may differ."""
        p1 = _survey_policy()
        p1.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        p2 = ScriptedResidentPolicy()
        p2.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        r1 = run_loop(p1, T0=17.5, ticks=96, dt=300, capacity_W=1450.0)
        r2 = run_loop(p2, T0=17.5, ticks=96, dt=300, capacity_W=1450.0)
        assert [r["elapsed_s"] for r in r1.trace] == \
            [r["elapsed_s"] for r in r2.trace]
        for oc in r1.outcomes + r2.outcomes:
            assert oc.status.value in (
                "accepted", "rejected", "clipped", "deferred", "duplicate")
        kinds = {d.policy_kind for d in r1.decisions} | \
            {d.policy_kind for d in r2.decisions}
        assert PolicyKind.SURVEY_FEEDBACK_V0 in kinds
        assert PolicyKind.LLM in kinds


class TestDRClosedLoopScenario:
    """Replay-spec closed-loop scenario 1: resident accepts evening DR, the
    target drops, temperature follows through thermal inertia, sustained
    out-of-band discomfort triggers withdrawal and recovery."""

    def test_accept_lower_withdraw_recover(self) -> None:
        event = DRSpec(event_id="dr-evening-1", start_s=600, end_s=16500,
                       offered_delta_K=2.0, status="offered")
        dr_plan = {k: event for k in range(2, 55)}  # offered 600s..16200s
        pol = _survey_policy(dr_withdraw_min_discomfort_s=1500,
                             dr_reduce_before_withdraw=False)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        res = run_loop(pol, T0=20.5, target0=20.0, ticks=60, dt=300, C=5e5,
                       low=19.0, high=22.0, capacity_W=5000.0,
                       dr_plan=dr_plan)
        kinds = [d.action_type for d in res.decisions]
        assert ActionType.ACCEPT_DR in kinds
        assert ActionType.WITHDRAW_DR in kinds
        i_acc = kinds.index(ActionType.ACCEPT_DR)
        i_wd = kinds.index(ActionType.WITHDRAW_DR)
        assert i_acc < i_wd
        # the shared DR layer lowered the target on accept and restored
        # the frozen baseline on withdraw — through its own companion
        # outcomes (dr_participation / dr_revoke), not policy decisions
        comp = [oc for oc in res.outcomes
                if oc.requested_action.reason_code
                in ("dr_participation", "dr_revoke")]
        assert comp[0].requested_action.reason_code == "dr_participation"
        assert comp[0].requested_action.dr_event_id == "dr-evening-1"
        assert comp[0].applied_action.room_target_C == pytest.approx(18.0)
        assert comp[-1].requested_action.reason_code == "dr_revoke"
        assert comp[-1].applied_action.room_target_C == pytest.approx(20.0)
        assert not any(d.reason_code in ("dr_participation", "dr_revoke",
                                         "dr_restore_after_withdraw")
                       for d in res.decisions)
        # comfort degradation preceding the withdraw is visible in trace
        wd_tick = next(r["tick"] for r in res.trace
                       if any(d["action_type"] == "withdraw_dr"
                              for d in r["decisions"]))
        pre = [r for r in res.trace if r["tick"] < wd_tick]
        assert any(r["cold_excess_K"] > 0 or r["discomfort_s"] > 0
                   for r in pre), "no discomfort visible before withdraw"
