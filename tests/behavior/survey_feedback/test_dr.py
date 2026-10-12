"""DR lifecycle tests: one-shot acceptance draw, withdraw, recovery (B02)."""
from __future__ import annotations

import asyncio

import pytest

from helpers import (
    CAL,
    accept_outcome,
    companion_outcome,
    make_feedback,
    make_obs,
    make_person_obs,
    make_traits,
    set_prop,
)
from urban_energy.behavior.survey_feedback import SurveyFeedbackPolicy
from urban_energy.contracts import ActionType, DRSpec, OutcomeStatus
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)

EVENT = DRSpec(event_id="dr-evt-1", start_s=0, end_s=7200,
               offered_delta_K=2.0, status="offered")


def make_policy(**over) -> SurveyFeedbackPolicy:
    base = dict(reaction_delay_s=0, cooldown_s=0, step_K=0.5,
                lambda0_default_per_h=0.5,
                dr_reduce_min_discomfort_s=900,
                dr_withdraw_min_discomfort_s=3600,
                dr_withdraw_min_excess_K=2.0)
    base.update(over)
    return SurveyFeedbackPolicy(SurveyFeedbackV0Params(**base))


def _obs(tick, dr, temperature=20.5, discomfort_s=0, cold=0.0, requested=20.0):
    return make_obs(
        [make_person_obs(temperature=temperature, cold=cold,
                         discomfort_s=discomfort_s, requested=requested,
                         dr_event=dr)],
        elapsed_s=tick * 300, delta_s=0 if tick == 0 else 300, tick=tick)


def _decide(pol, obs):
    pol.advance(obs)
    return asyncio.run(pol.decide(obs)).decisions


class TestAcceptanceDrawnOnce:
    def test_single_drawn_decision_across_repeated_offers(self) -> None:
        """B02: an offered event is evaluated once; re-observing it does not
        re-sample acceptance or change the held magnitude."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(1.0, 2.0))
        obs = _obs(0, EVENT)
        dec1 = _decide(pol, obs)
        accepts = [d for d in dec1 if d.action_type == ActionType.ACCEPT_DR]
        assert len(accepts) == 1
        held_delta = accepts[0].requested_value
        assert 1.0 <= held_delta <= 2.0

        # repeat the same offer several times: no new draws, no duplicates
        for k in range(1, 5):
            dec = _decide(pol, _obs(k, EVENT))
            assert not any(d.action_type == ActionType.ACCEPT_DR
                           for d in dec)
        st = pol._states["p1"]
        assert st.dr.delta_K == held_delta  # magnitude held

    def test_decline_also_drawn_once(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=0.0)
        dec = _decide(pol, _obs(0, EVENT))
        declines = [d for d in dec if d.action_type == ActionType.DECLINE_DR]
        assert len(declines) == 1
        for k in range(1, 4):
            dec = _decide(pol, _obs(k, EVENT))
            assert not any(d.action_type in (ActionType.ACCEPT_DR,
                                             ActionType.DECLINE_DR)
                           for d in dec)

    def test_acceptance_outcome_marks_event_accepted(self) -> None:
        """Accept emits ONLY the protocol decision bound to the event —
        the shared DR layer applies the reduction via its own companion
        setpoint outcome (dr_participation + dr_event_id)."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0)
        dec = _decide(pol, _obs(0, EVENT))
        accept = next(d for d in dec if d.action_type == ActionType.ACCEPT_DR)
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)
        # machine binding + drawn magnitude as intent (shared layer clamps)
        assert accept.dr_event_id == EVENT.event_id
        st = pol._states["p1"]
        assert accept.requested_value == pytest.approx(st.dr.delta_K)
        assert accept.unit == "K"
        assert EVENT.event_id in (accept.note or "")
        pol.ingest_feedback(make_feedback(
            [accept_outcome(accept)], elapsed_s=300, tick=1))
        assert st.dr.status == "accepted"
        assert st.dr.applied_delta_K == 0.0  # intent is not applied
        # the shared-layer companion arrives as an ordinary setpoint
        # outcome and settles the applied magnitude honestly
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id,
                               applied_C=20.0 - st.dr.delta_K)],
            elapsed_s=600, tick=2))
        assert st.current_request_C == pytest.approx(20.0 - st.dr.delta_K)
        assert st.dr.applied_delta_K == pytest.approx(st.dr.delta_K)

    def test_zero_tolerance_accepts_without_setpoint_change(self) -> None:
        """A 0C tolerance trait can still accept; either way the policy
        emits only the protocol decision — companions belong to the
        shared DR layer."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(0.0, 0.0))
        dec = _decide(pol, _obs(0, EVENT))
        assert any(d.action_type == ActionType.ACCEPT_DR for d in dec)
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)


class TestWithdrawAndRecovery:
    def _accepted_policy(self) -> SurveyFeedbackPolicy:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        dec = _decide(pol, _obs(0, EVENT))
        for d in dec:
            pol.ingest_feedback(make_feedback(
                [accept_outcome(d)], elapsed_s=300, tick=1))
        # the shared DR layer applies the confirmed 2K reduction through
        # its own companion setpoint outcome
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id, applied_C=18.0)],
            elapsed_s=300, tick=1))
        return pol

    def test_sustained_discomfort_withdraws_and_restores(self) -> None:
        """Withdraw emits ONLY the bound protocol decision; the protocol
        confirmation is terminal — the shared layer owns the restore."""
        pol = self._accepted_policy()
        st = pol._states["p1"]
        assert st.dr.status == "accepted"
        # sustained severe discomfort inside the event
        dec = _decide(pol, _obs(1, EVENT, temperature=15.0, cold=4.0,
                              discomfort_s=3700, requested=18.0))
        wd = next(d for d in dec if d.action_type == ActionType.WITHDRAW_DR)
        assert wd.dr_event_id == EVENT.event_id
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(wd)], elapsed_s=600, tick=2))
        assert pol._states["p1"].dr.status == "withdrawn"

    def test_moderate_discomfort_reduces_delta_first(self) -> None:
        pol = self._accepted_policy()
        st = pol._states["p1"]
        # below the withdraw threshold but past the reduce threshold
        dec = _decide(pol, _obs(1, EVENT, temperature=18.5, cold=0.5,
                              discomfort_s=1200, requested=18.0))
        assert not any(d.action_type == ActionType.WITHDRAW_DR for d in dec)
        reduce = [d for d in dec
                  if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert reduce and reduce[0].requested_value > 18.0  # partial restore

    def test_no_auto_rejoin_after_withdraw(self) -> None:
        pol = self._accepted_policy()
        st = pol._states["p1"]
        dec = _decide(pol, _obs(1, EVENT, temperature=15.0, cold=4.0,
                              discomfort_s=3700, requested=18.0))
        wd = next(d for d in dec if d.action_type == ActionType.WITHDRAW_DR)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(wd)], elapsed_s=600, tick=2))
        assert pol._states["p1"].dr.status in ("withdrawn", "recovering")
        # same event re-offered: no new acceptance draw
        for k in range(2, 5):
            dec = _decide(pol, _obs(k, EVENT, requested=18.0))
            assert not any(d.action_type == ActionType.ACCEPT_DR for d in dec)

    def test_event_end_recovers_baseline_immediate(self) -> None:
        pol = self._accepted_policy()
        st = pol._states["p1"]
        # event disappears from the observation
        dec = _decide(pol, _obs(1, None, temperature=19.5, requested=18.0))
        restore = [d for d in dec
                   if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert restore and restore[0].requested_value == pytest.approx(20.0)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(restore[0], applied_C=20.0)],
            elapsed_s=600, tick=2))
        # next advance marks the event fully expired
        pol.advance(_obs(2, None, temperature=20.5, requested=20.0))
        assert pol._states["p1"].dr.status == "expired"

    def test_rate_limited_recovery_steps(self) -> None:
        pol = make_policy(dr_recovery="rate_limited", rate_limit_K_per_h=4.0,
                          step_K=0.5, max_single_adjust_K=1.0)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        dec = _decide(pol, _obs(0, EVENT))
        for d in dec:
            pol.ingest_feedback(make_feedback(
                [accept_outcome(d)], elapsed_s=300, tick=1))
        # shared-DR companion applies the confirmed reduction
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id, applied_C=18.0)],
            elapsed_s=300, tick=1))
        st = pol._states["p1"]
        assert st.current_request_C == 18.0
        # event ends; rate-limited recovery emits bounded steps
        seen = []
        for k in range(1, 8):
            obs = _obs(k, None, temperature=19.0,
                       requested=st.current_request_C)
            dec = _decide(pol, obs)
            req = [d for d in dec
                   if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
            if req:
                seen.append(req[0].requested_value)
                pol.ingest_feedback(make_feedback(
                    [accept_outcome(req[0], applied_C=req[0].requested_value)],
                    elapsed_s=k * 300 + 300, tick=k + 1))
            if pol._states["p1"].dr.status == "expired":
                break
        assert seen and seen[-1] == pytest.approx(20.0)
        # each step bounded by the configured rate/step envelope
        assert all(0 < b - a <= 0.5 + 1e-9
                   for a, b in zip(seen, seen[1:])), seen
        assert pol._states["p1"].dr.status == "expired"

    def test_dr_decision_not_redrawn_on_retry(self) -> None:
        """A rejected/deferred emit retries with the SAME drawn decision —
        the acceptance itself is never re-sampled (B02 transport retry)."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(1.5, 1.5))
        dec = _decide(pol, _obs(0, EVENT))
        accept = next(d for d in dec if d.action_type == ActionType.ACCEPT_DR)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(accept, status=OutcomeStatus.DEFERRED,
                            reason="transport_retry")],
            elapsed_s=300, tick=1))
        dec2 = _decide(pol, _obs(1, EVENT))
        accept2 = next(d for d in dec2 if d.action_type == ActionType.ACCEPT_DR)
        assert accept2.requested_value == accept.requested_value  # held delta
        assert accept2.request_id == accept.request_id  # same logical decision


class TestSharedDRContract:
    """Shared-DR semantics: authoritative DRSpec.status mapping, event-bound
    protocol decisions and shared-layer companion outcomes."""

    def _accepted(self) -> SurveyFeedbackPolicy:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        dec = _decide(pol, _obs(0, EVENT))
        accept = next(d for d in dec
                      if d.action_type == ActionType.ACCEPT_DR)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(accept),
             companion_outcome(EVENT.event_id, applied_C=18.0)],
            elapsed_s=300, tick=1))
        return pol

    @staticmethod
    def _with_status(status: str) -> DRSpec:
        return DRSpec(event_id=EVENT.event_id, start_s=0, end_s=7200,
                      offered_delta_K=2.0, status=status)

    def test_authoritative_accepted_applies_before_emit_confirm(self) -> None:
        """After checkpoint restore the emit flags may be unconfirmed —
        an authoritative 'accepted' still lands on local bookkeeping."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0)
        pol.advance(_obs(0, EVENT))
        assert pol._states["p1"].dr.status == "offered"
        pol.advance(_obs(1, self._with_status("accepted")))
        assert pol._states["p1"].dr.status == "accepted"

    def test_authoritative_expired_skips_recovery(self) -> None:
        """'expired' goes straight to the terminal state — the shared
        layer owns the restore, so DR_RECOVERING is never entered."""
        pol = self._accepted()
        assert pol._states["p1"].dr.status == "accepted"
        dec = _decide(pol, _obs(1, self._with_status("expired"),
                                requested=18.0))
        st = pol._states["p1"]
        assert st.dr.status == "expired"
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)

    def test_authoritative_withdrawn_is_terminal(self) -> None:
        pol = self._accepted()
        pol.advance(_obs(1, self._with_status("withdrawn")))
        assert pol._states["p1"].dr.status == "withdrawn"

    def test_authoritative_declined_is_terminal(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0)
        pol.advance(_obs(0, EVENT))
        pol.advance(_obs(1, self._with_status("declined")))
        assert pol._states["p1"].dr.status == "declined"

    def test_offered_status_does_not_downgrade_confirmed(self) -> None:
        """The static 'offered' wiring only publishes the event — it must
        not revert a protocol-confirmed acceptance."""
        pol = self._accepted()
        dec = _decide(pol, _obs(1, EVENT))  # status still 'offered'
        assert pol._states["p1"].dr.status == "accepted"
        assert not any(d.action_type == ActionType.ACCEPT_DR for d in dec)

    def test_companion_revoke_clears_applied_delta(self) -> None:
        """The shared restore companion (dr_revoke + dr_event_id) settles
        applied_delta_K back to 0 like any executed setpoint outcome."""
        pol = self._accepted()
        st = pol._states["p1"]
        assert st.dr.applied_delta_K == pytest.approx(2.0)
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id, applied_C=20.0,
                               reason_code="dr_revoke")],
            elapsed_s=600, tick=2))
        assert st.current_request_C == pytest.approx(20.0)
        assert st.dr.applied_delta_K == pytest.approx(0.0)

    def test_rejected_companion_keeps_current_request(self) -> None:
        """A rejected shared-layer companion never moves the tracked
        request target (no assumed execution)."""
        pol = self._accepted()
        st = pol._states["p1"]
        assert st.current_request_C == pytest.approx(18.0)
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id, applied_C=17.0,
                               status=OutcomeStatus.REJECTED)],
            elapsed_s=600, tick=2))
        assert st.current_request_C == pytest.approx(18.0)
        assert st.dr.applied_delta_K == pytest.approx(2.0)

    def test_decline_carries_event_binding(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=0.0)
        dec = _decide(pol, _obs(0, EVENT))
        decline = next(d for d in dec
                       if d.action_type == ActionType.DECLINE_DR)
        assert decline.dr_event_id == EVENT.event_id
