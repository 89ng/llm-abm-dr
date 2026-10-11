"""Core policy mechanics: B01, B04, B05, pending lifecycle, rejections."""
from __future__ import annotations

import asyncio

import pytest

from helpers import (
    accept_outcome,
    make_feedback,
    make_obs,
    make_person_obs,
    make_traits,
    set_prop,
)
from urban_energy.behavior.survey_feedback import SurveyFeedbackPolicy
from urban_energy.contracts import ActionType, OutcomeStatus
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)


def make_policy(**over) -> SurveyFeedbackPolicy:
    base = dict(
        reaction_delay_s=0,
        cooldown_s=0,
        step_K=0.5,
        lambda0_default_per_h=2.0,  # fast enough to trigger within a few ticks
        lambda0_by_activity={"at_home": 2.0, "sleeping": 0.5},
        g_k_cold_per_K=0.0,
        g_k_hot_per_K=0.0,
        g_k_discomfort_per_h=0.0,
    )
    base.update(over)
    return SurveyFeedbackPolicy(SurveyFeedbackV0Params(**base))


def drive(policy, obs_seq):
    """advance+decide over a scripted observation sequence; collect decisions."""
    out = []
    for obs in obs_seq:
        policy.advance(obs)
        out.append(asyncio.run(policy.decide(obs)))
    return out


def cold_seq(n, dt=300, temperature=18.0, requested=20.0, person_kwargs=None):
    kw = dict(temperature=temperature, requested=requested)
    kw.update(person_kwargs or {})
    return [
        make_obs([make_person_obs(**kw)], elapsed_s=i * dt,
                 delta_s=0 if i == 0 else dt, tick=i)
        for i in range(n)
    ]


class TestB01ColdRoomAboveTPref:
    def test_request_at_T_pref_still_increases(self) -> None:
        """B01: no DR; request already == T_pref; cold room still raises it."""
        pol = make_policy()
        pol.reset([make_traits(T_pref_C=20.0)], {"replicate_id": "r0",
                                                "base_seed": 3})
        batches = drive(pol, cold_seq(40))
        reqs = [d for b in batches for d in b.decisions
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert reqs, "no setpoint request emitted"
        assert all(d.requested_value > 20.0 for d in reqs)
        assert reqs[0].policy_kind.value == "survey_feedback_v0"

    def test_cold_and_hot_directions(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        cold = drive(pol, cold_seq(40, temperature=17.5))
        up = [d for b in cold for d in b.decisions
              if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert up and up[0].requested_value > 20.0

        pol2 = make_policy()
        pol2.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        hot = drive(pol2, cold_seq(40, temperature=23.0))
        down = [d for b in hot for d in b.decisions
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert down and down[0].requested_value < 20.0


class TestExplainableDifferences:
    def test_narrow_band_triggers_wide_band_does_not(self) -> None:
        """Different comfort priors -> interpretable difference in decisions."""
        pol = make_policy()
        pol.reset(
            [make_traits(person_id="sensitive", comfort_low_C=19.0),
             make_traits(person_id="tolerant", comfort_low_C=12.0)],
            {"replicate_id": "r0", "base_seed": 3},
        )
        persons = [
            make_person_obs(person_id="sensitive", temperature=18.0, low=19.0),
            make_person_obs(person_id="tolerant", temperature=18.0, low=12.0),
        ]
        decisions = []
        for i in range(30):
            obs = make_obs(persons, elapsed_s=i * 300,
                           delta_s=0 if i == 0 else 300, tick=i)
            pol.advance(obs)
            decisions.extend(asyncio.run(pol.decide(obs)).decisions)
        reqs = [d for d in decisions
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert any(d.person_id == "sensitive" for d in reqs)
        assert not any(d.person_id == "tolerant" for d in reqs)


class TestPendingLifecycle:
    def test_reversed_discomfort_cancels_pending(self) -> None:
        """Discomfort disappearing during reaction_delay cancels the action."""
        pol = make_policy(reaction_delay_s=1200)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        # cold ticks until a pending is scheduled
        pending_seen = False
        for i in range(40):
            obs = make_obs([make_person_obs(temperature=18.0)],
                           elapsed_s=i * 300, delta_s=0 if i == 0 else 300,
                           tick=i)
            pol.advance(obs)
            if pol._states["p1"].pending is not None:
                pending_seen = True
                break
        assert pending_seen, "hazard never scheduled a pending action"
        pend = pol._states["p1"].pending
        assert pend.due_s > i * 300  # still waiting out the reaction delay

        # room warms into the band before the reaction is due -> cancel
        warm_obs = make_obs(
            [make_person_obs(temperature=20.5, cold=0.0, hot=0.0)],
            elapsed_s=(i + 1) * 300, delta_s=300, tick=i + 1)
        pol.advance(warm_obs)
        st = pol._states["p1"]
        assert st.pending is None
        assert any(e.get("event") == "pending_cancelled"
                   for e in st.outcome_log)
        decisions = asyncio.run(pol.decide(warm_obs)).decisions
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in decisions)

    def test_cooldown_blocks_reschedule(self) -> None:
        pol = make_policy(cooldown_s=1800)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        emitted = None
        for i in range(40):
            obs = make_obs([make_person_obs(temperature=18.0)],
                           elapsed_s=i * 300, delta_s=0 if i == 0 else 300,
                           tick=i)
            pol.advance(obs)
            dec = asyncio.run(pol.decide(obs)).decisions
            if any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                   for d in dec):
                emitted = (i, dec[0])
                break
        assert emitted is not None
        i, dec = emitted
        pol.ingest_feedback(make_feedback(
            [accept_outcome(dec, applied_C=dec.requested_value)],
            elapsed_s=(i + 1) * 300, tick=i + 1))
        st = pol._states["p1"]
        assert st.cooldown_until_s == (i + 1) * 300 + 1800
        # during cooldown: no new pending despite continued discomfort
        for j in range(i + 1, i + 4):
            obs = make_obs([make_person_obs(temperature=18.0, requested=20.5)],
                           elapsed_s=j * 300, delta_s=300, tick=j)
            sched = pol.advance(obs)
            assert pol._states["p1"].pending is None
            assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                           for d in asyncio.run(pol.decide(obs)).decisions)

    def test_advance_idempotent_on_repeat_snapshot(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        obs = make_obs([make_person_obs(temperature=18.0)],
                       elapsed_s=300, delta_s=300, tick=1)
        pol.advance(make_obs([make_person_obs(temperature=18.0)],
                             elapsed_s=0, delta_s=0, tick=0))
        s1 = pol.advance(obs)
        H1 = pol._states["p1"].hazard_H
        s2 = pol.advance(obs)
        H2 = pol._states["p1"].hazard_H
        assert H1 == H2  # no double integration on a repeated snapshot
        assert s1.due_person_ids == s2.due_person_ids


class TestRejectedOutcome:
    def test_rejection_enters_state_and_next_request_unaffected(self) -> None:
        """B07: rejected outcome recorded; request not assumed applied."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        rejected = None
        for i in range(40):
            obs = make_obs([make_person_obs(temperature=18.0)],
                           elapsed_s=i * 300, delta_s=0 if i == 0 else 300,
                           tick=i)
            pol.advance(obs)
            dec = [d for d in asyncio.run(pol.decide(obs)).decisions
                   if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
            if dec:
                rejected = (i, dec[0])
                break
        assert rejected is not None
        i, dec = rejected
        pol.ingest_feedback(make_feedback(
            [accept_outcome(dec, status=OutcomeStatus.REJECTED,
                            reason="no_permission")],
            elapsed_s=(i + 1) * 300, tick=i + 1))
        st = pol._states["p1"]
        assert st.last_outcome_status == "rejected"
        assert st.last_outcome_reason == "no_permission"
        assert st.current_request_C == 20.0  # unchanged, not assumed
        assert any(e.get("status") == "rejected" for e in st.outcome_log)


class TestParameterSemantics:
    def test_zero_dr_tolerance_still_daily_adjusts(self) -> None:
        """B04: DR tolerance class 0C does not disable daily comfort control."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        set_prop(pol, "p1", dr_delta_interval_K=(0.0, 0.0))
        batches = drive(pol, cold_seq(40))
        reqs = [d for b in batches for d in b.decisions
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert reqs, "daily comfort adjustment wrongly suppressed"

    def test_request_does_not_move_comfort_band(self) -> None:
        """Lowering the target never shifts the fixed comfort reference."""
        pol = make_policy()
        traits = make_traits(comfort_low_C=19.0, comfort_high_C=22.0)
        pol.reset([traits], {"replicate_id": "r0", "base_seed": 3})
        drive(pol, cold_seq(40, temperature=23.5))  # hot -> requests down
        t = pol._traits["p1"]
        assert t.comfort_low_C == 19.0 and t.comfort_high_C == 22.0

    def test_requests_do_not_write_temperature(self) -> None:
        """Decisions carry setpoint requests only, never room temperature."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        batches = drive(pol, cold_seq(20))
        for b in batches:
            for d in b.decisions:
                assert d.action_type in (
                    ActionType.REQUEST_LOCAL_SETPOINT, ActionType.HOLD,
                    ActionType.ACCEPT_DR, ActionType.DECLINE_DR,
                    ActionType.WITHDRAW_DR)
                assert d.unit in ("degC", "K", None)


class TestLongActivity:
    def test_discomfort_triggers_before_activity_ends(self) -> None:
        """B05: during a long uninterrupted activity the resident still acts."""
        pol = make_policy(lambda0_by_activity={"at_home": 2.0,
                                               "sleeping": 2.0})
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        # 8h of sleeping; discomfort crossing must trigger mid-activity
        seq = cold_seq(96, temperature=17.0,
                       person_kwargs={"activity": "sleeping"})
        first_req_tick = None
        for i, obs in enumerate(seq):
            pol.advance(obs)
            dec = asyncio.run(pol.decide(obs)).decisions
            if any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                   for d in dec):
                first_req_tick = i
                break
        assert first_req_tick is not None and first_req_tick < 95


class TestAbsentResident:
    def test_absent_resident_does_not_adjust(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        seq = cold_seq(20, person_kwargs={"presence": False})
        decisions = drive(pol, seq)
        assert not any(
            d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
            for b in decisions for d in b.decisions)
