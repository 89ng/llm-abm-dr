"""Deterministic threshold policy (step-1 debug reference)."""
from __future__ import annotations

import asyncio

from helpers import (
    accept_outcome,
    make_feedback,
    make_obs,
    make_person_obs,
    make_traits,
)
from urban_energy.behavior.survey_feedback import DeterministicThresholdPolicy
from urban_energy.contracts import ActionType, OutcomeStatus
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)


def _policy(**over) -> DeterministicThresholdPolicy:
    base = dict(reaction_delay_s=0, cooldown_s=0, step_K=0.5)
    base.update(over)
    return DeterministicThresholdPolicy(SurveyFeedbackV0Params(**base))


def _reset(policy) -> None:
    policy.reset([make_traits()], {"replicate_id": "r0", "base_seed": 1})


def _decisions(policy, obs):
    policy.advance(obs)
    return asyncio.run(policy.decide(obs))


class TestDeterministicThreshold:
    def test_cold_room_requests_bounded_increase(self) -> None:
        pol = _policy()
        _reset(pol)
        obs = make_obs([make_person_obs(temperature=18.0, requested=20.0)],
                       elapsed_s=0, delta_s=0)
        decisions = _decisions(pol, obs).decisions
        req = [d for d in decisions
               if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert len(req) == 1
        assert req[0].requested_value == 20.5  # + step_K, bounded

    def test_reaction_delay_defers_request(self) -> None:
        pol = _policy(reaction_delay_s=600)
        _reset(pol)
        obs0 = make_obs([make_person_obs(temperature=18.0)], elapsed_s=0)
        sched = pol.advance(obs0)
        assert sched.due_person_ids == []  # not due yet
        obs1 = make_obs([make_person_obs(temperature=18.0)],
                        elapsed_s=600, delta_s=600, tick=1)
        decisions = _decisions(pol, obs1).decisions
        assert any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                   for d in decisions)

    def test_hot_room_requests_decrease(self) -> None:
        pol = _policy()
        _reset(pol)
        obs = make_obs([make_person_obs(temperature=23.5, hot=1.5, cold=0.0)],
                       elapsed_s=0)
        decisions = _decisions(pol, obs).decisions
        req = [d for d in decisions
               if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert len(req) == 1 and req[0].requested_value == 19.5

    def test_comfortable_room_holds(self) -> None:
        pol = _policy()
        _reset(pol)
        obs = make_obs([make_person_obs(temperature=20.5)], elapsed_s=0)
        sched = pol.advance(obs)
        assert sched.due_person_ids == []
        assert asyncio.run(pol.decide(obs)).decisions == []

    def test_request_clamped_to_allowed_range(self) -> None:
        pol = _policy(step_K=0.5)
        _reset(pol)
        # request already at max: clamps, no step
        obs = make_obs([make_person_obs(temperature=18.0, requested=26.0)],
                       elapsed_s=0)
        decisions = _decisions(pol, obs).decisions
        req = [d for d in decisions
               if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert len(req) == 1 and req[0].requested_value <= 26.0

    def test_repeated_snapshot_idempotent(self) -> None:
        pol = _policy()
        _reset(pol)
        obs = make_obs([make_person_obs(temperature=18.0)], elapsed_s=0)
        s1 = pol.advance(obs)
        s2 = pol.advance(obs)
        assert s1.due_person_ids == s2.due_person_ids
        d1 = _decisions(pol, obs)
        assert len(d1.decisions) == 1
        # second decide on the same snapshot must not duplicate the request
        d2 = asyncio.run(pol.decide(obs))
        pending = pol._states["p1"].pending
        assert pending is None or pending.emitted

    def test_feedback_rejection_recorded(self) -> None:
        pol = _policy()
        _reset(pol)
        obs = make_obs([make_person_obs(temperature=18.0)], elapsed_s=0)
        dec = _decisions(pol, obs).decisions[0]
        fb = make_feedback(
            [accept_outcome(dec, status=OutcomeStatus.REJECTED,
                            reason="no_permission")],
            elapsed_s=300)
        pol.ingest_feedback(fb)
        st = pol._states["p1"]
        assert st.last_outcome_status == "rejected"
        assert st.current_request_C == 20.0  # request NOT assumed applied
