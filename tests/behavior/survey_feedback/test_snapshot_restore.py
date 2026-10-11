"""B07: snapshot/restore equivalence — RNG, cooldown, DR state, cursors."""
from __future__ import annotations

import asyncio

import pytest

from helpers import (
    accept_outcome,
    make_feedback,
    make_obs,
    make_person_obs,
    make_traits,
)
from urban_energy.behavior.survey_feedback import SurveyFeedbackPolicy
from urban_energy.contracts import ActionType, DRSpec
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)

EVENT = DRSpec(event_id="dr-evt-1", start_s=0, end_s=7200,
               offered_delta_K=2.0, status="offered")


def make_policy(**over) -> SurveyFeedbackPolicy:
    base = dict(reaction_delay_s=0, cooldown_s=600, step_K=0.5,
                lambda0_default_per_h=0.8,
                lambda0_by_activity={"at_home": 0.8},
                g_k_cold_per_K=0.0, g_k_hot_per_K=0.0,
                g_k_discomfort_per_h=0.0,
                propensity_lambda_min_factor=1.0)
    base.update(over)
    return SurveyFeedbackPolicy(SurveyFeedbackV0Params(**base))


def _obs(tick, dr=None, temperature=18.0, requested=20.0):
    return make_obs(
        [make_person_obs(temperature=temperature, requested=requested,
                         dr_event=dr)],
        elapsed_s=tick * 300, delta_s=0 if tick == 0 else 300, tick=tick)


def _step(pol, obs):
    pol.advance(obs)
    return asyncio.run(pol.decide(obs)).decisions


class TestSnapshotRestore:
    def test_rng_state_roundtrip(self) -> None:
        """Restored RNG reproduces the same remaining draw sequence."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r2", "base_seed": 42})
        _step(pol, _obs(0))  # draws threshold E on the hazard stream
        snap = pol.snapshot()

        fresh = make_policy()
        fresh.reset([make_traits()], {"replicate_id": "r2", "base_seed": 42})
        fresh.restore(snap)
        # next draw must continue the same stream, not restart it
        e_a = pol._rng.draw_uniform("p1", "comfort_hazard")
        e_b = fresh._rng.draw_uniform("p1", "comfort_hazard")
        assert e_a == e_b

    def test_mid_run_restore_matches_uninterrupted(self) -> None:
        """Checkpoint at k -> continue to N: identical decisions vs a single
        uninterrupted run (recovery equivalent to no interruption)."""
        seed = {"replicate_id": "r7", "base_seed": 5}
        N, K = 30, 12

        ref = make_policy()
        ref.reset([make_traits()], seed)
        ref_decisions = [_step(ref, _obs(i)) for i in range(N)]

        pol = make_policy()
        pol.reset([make_traits()], seed)
        for i in range(K):
            _step(pol, _obs(i))
        snap = pol.snapshot()

        restored = make_policy()
        restored.reset([make_traits()], seed)
        restored.restore(snap)
        rest_decisions = [_step(restored, _obs(i)) for i in range(K, N)]

        ref_ser = [[d.model_dump(mode="json") for d in b] for b in ref_decisions]
        rest_ser = [[d.model_dump(mode="json") for d in b]
                    for b in ([[None]] * K + rest_decisions)[K:]]
        got = ref_ser[K:]
        assert got == rest_ser

    def test_internal_state_restored(self) -> None:
        """Cooldown, hazard cursor, pending, DR state survive a snapshot."""
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r7", "base_seed": 5})
        # run until a comfort request is emitted, then feed back the outcome
        emitted = None
        for i in range(40):
            dec = _step(pol, _obs(i))
            reqs = [d for d in dec
                    if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
            if reqs:
                emitted = (i, reqs[0])
                break
        assert emitted is not None
        i, req = emitted
        pol.ingest_feedback(make_feedback(
            [accept_outcome(req, applied_C=req.requested_value)],
            elapsed_s=(i + 1) * 300, tick=i + 1))
        # inject DR offer state
        _step(pol, make_obs(
            [make_person_obs(temperature=18.0, dr_event=EVENT)],
            elapsed_s=(i + 1) * 300, delta_s=300, tick=i + 1))
        snap = pol.snapshot()

        fresh = make_policy()
        fresh.reset([make_traits()], {"replicate_id": "r7", "base_seed": 5})
        fresh.restore(snap)
        a, b = pol._states["p1"], fresh._states["p1"]
        assert a.cooldown_until_s == b.cooldown_until_s
        assert a.hazard_H == b.hazard_H
        assert a.hazard_threshold_E == b.hazard_threshold_E
        assert a.current_request_C == b.current_request_C
        assert a.dr.event_id == b.dr.event_id
        assert a.dr.decision_drawn == b.dr.decision_drawn
        assert a.dr.delta_K == b.dr.delta_K
        assert a.decision_seq == b.decision_seq

    def test_snapshot_rejects_wrong_policy_name(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r7", "base_seed": 5})
        _step(pol, _obs(0))
        snap = pol.snapshot()
        snap["policy_name"] = "something_else"
        fresh = make_policy()
        fresh.reset([make_traits()], {"replicate_id": "r7", "base_seed": 5})
        with pytest.raises(ValueError):
            fresh.restore(snap)

    def test_seed_order_independence(self) -> None:
        """Traits derive from (replicate, entity, purpose) — not from the
        order entities happen to be processed in."""
        profiles = [make_traits(person_id="a"), make_traits(person_id="b")]
        # predicted profiles exercise the traits RNG stream at reset
        from urban_energy.behavior.survey_feedback.profiles import (
            PredictedHouseholdProfile, derive_traits,
        )
        from urban_energy.behavior.survey_feedback.rng import RngRegistry
        params = SurveyFeedbackV0Params()
        p = PredictedHouseholdProfile(
            household_id="h9", person_id="p9",
            heating_dr_willingness={"always": 0.5, "sometimes": 0.5})
        first = derive_traits(p, params, RngRegistry(0, "r0"))
        # simulate a second entity processed "first" — p9's draw unchanged
        other = PredictedHouseholdProfile(
            household_id="h8", person_id="p8",
            heating_dr_willingness={"always": 0.5, "sometimes": 0.5})
        reg = RngRegistry(0, "r0")
        derive_traits(other, params, reg)
        second = derive_traits(p, params, reg)
        assert first.dr_willingness_category == second.dr_willingness_category
