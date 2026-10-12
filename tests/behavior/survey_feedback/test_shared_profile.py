"""D11-D14 compliance tests.

* D11: ResidentTraits is a SHARED profile record (categories/facts only);
  policy-private propensity numerics live in PolicyTraits, derived via
  derive_propensities. derive_traits runs on SharedProfileConfig alone, so
  the LLM fixture consumes the identical record.
* D12: seasonal structure (active_season / seasonal_overrides) and explicit
  DR direction semantics (heating lowers, cooling raises); only winter is
  implemented but the channel is open.
* D13: programmatic guarantee that only the five allowed ActionTypes are
  emitted, verified across every decision path.
"""
from __future__ import annotations

import asyncio

import pytest

from helpers import (
    accept_outcome,
    companion_outcome,
    make_feedback,
    make_obs,
    make_person_obs,
    make_traits,
    run_loop,
    set_prop,
)
from urban_energy.behavior.survey_feedback import (
    ALLOWED_ACTIONS,
    DeterministicThresholdPolicy,
    SurveyFeedbackPolicy,
)
from urban_energy.behavior.survey_feedback.profiles import (
    PolicyTraits,
    RawSurveyProfile,
    ResidentTraits,
    derive_propensities,
    derive_traits,
)
from urban_energy.behavior.survey_feedback.rng import RngRegistry
from urban_energy.contracts import ActionType, DRSpec, OutcomeStatus
from urban_energy.parameters.behavior.survey_feedback import (
    SharedProfileConfig,
    SurveyFeedbackV0Params,
)

EVENT = DRSpec(event_id="dr-evt-1", start_s=0, end_s=7200,
               offered_delta_K=2.0, status="offered")


def make_policy(**over) -> SurveyFeedbackPolicy:
    base = dict(reaction_delay_s=0, cooldown_s=0, step_K=0.5)
    base.update(over)
    return SurveyFeedbackPolicy(SurveyFeedbackV0Params(**base))


def _obs(tick, dr=None, **kw):
    return make_obs(
        [make_person_obs(dr_event=dr, **kw)],
        elapsed_s=tick * 300, delta_s=0 if tick == 0 else 300, tick=tick)


def _decide(pol, obs):
    pol.advance(obs)
    return asyncio.run(pol.decide(obs)).decisions


class TestSharedProfileLayer:
    """D11: shared record vs policy-private numerics."""

    def test_shared_traits_carry_no_policy_private_numerics(self) -> None:
        private = {
            "adjust_propensity", "dr_accept_propensity",
            "dr_delta_interval_K", "period_propensities",
            "habit_multiplier", "label_lambda_multiplier",
        }
        assert private.isdisjoint(ResidentTraits.model_fields)
        assert private <= set(PolicyTraits.model_fields)

    def test_computed_environment_not_in_shared_record(self) -> None:
        """Comfort/exposure/permission/outcome are program-computed state,
        not profile facts."""
        shared = set(ResidentTraits.model_fields)
        for f in ("cold_excess_K", "hot_excess_K", "continuous_discomfort_s",
                  "occupied_degree_hours", "control_permissions",
                  "last_outcome_status", "current_request_C"):
            assert f not in shared, f

    def test_derive_traits_consumes_shared_config_only(self) -> None:
        """SharedProfileConfig alone builds the identical record — an LLM
        fixture that never sees SurveyFeedbackV0Params gets the same facts."""
        raw = RawSurveyProfile(
            person_id="p1", household_id="h1",
            willingness_DR="Very likely",
            temperature_range_set_point_change="1-2°C",
            heating_system_set_point="Always",
            willingness_change_set_point_evening="Mostly",
            comfort_winter="Comfortable", comfort_summer="Uncomfortable",
        )
        params = SurveyFeedbackV0Params()
        via_params = derive_traits(raw, params, RngRegistry(5, "r0"))
        via_cfg = derive_traits(raw, SharedProfileConfig(),
                                RngRegistry(5, "r0"))
        assert via_params == via_cfg
        # compact persona-level expression the LLM side consumes
        persona = {
            "person_id": via_cfg.person_id,
            "T_pref_C": via_cfg.T_pref_C,
            "band": (via_cfg.comfort_low_C, via_cfg.comfort_high_C),
            "adjust_category": via_cfg.adjust_category,
            "dr_willingness": via_cfg.dr_willingness_category,
            "dr_tolerance_class": via_cfg.dr_delta_class,
            "periods": via_cfg.period_classes,
            "comfort_winter": via_cfg.comfort_winter_label,
            "comfort_summer": via_cfg.comfort_summer_label,
        }
        assert persona["dr_willingness"] == "very_likely"
        assert persona["periods"]["evening"] == "mostly"
        assert persona["comfort_winter"] != persona["comfort_summer"]

    def test_policy_private_params_live_outside_shared_config(self) -> None:
        cfg_fields = set(SharedProfileConfig.model_fields) | \
            set(type(SharedProfileConfig().priors).model_fields) | \
            set(type(SharedProfileConfig().comfort_defaults).model_fields)
        for f in ("response_model", "lambda0_default_per_h", "cooldown_s",
                  "reaction_delay_s", "step_K", "adjust_frequency_map",
                  "dr_acceptance_map", "dr_combine_rule",
                  "seasonal_overrides", "dr_direction"):
            assert f in SurveyFeedbackV0Params.model_fields
            assert f not in cfg_fields, f

    def test_traits_passthrough_and_prop_derived_deterministically(self) -> None:
        pol = make_policy()
        traits = make_traits(dr_willingness_category="always",
                             dr_delta_class="3_4")
        pol.reset([traits], {"replicate_id": "r0", "base_seed": 1})
        assert pol._traits["p1"] is traits
        prop = pol._prop["p1"]
        assert prop.dr_accept_propensity == \
            pol.params.dr_acceptance_map["always"]
        assert prop.dr_delta_interval_K == pol.params.dr_interval("3_4")


class TestSeasonalStructure:
    """D12: winter/summer kept separate; cooling channel not blocked."""

    def test_defaults_are_winter_heating(self) -> None:
        p = SurveyFeedbackV0Params()
        assert p.active_season == "winter"
        assert p.dr_direction == "heating"
        assert p.dr_direction_sign() == -1.0
        assert p.dr_direction_sign("heating") == -1.0
        assert p.dr_direction_sign("cooling") == 1.0
        with pytest.raises(ValueError):
            p.dr_direction_sign("sideways")

    def test_seasonal_overrides_validated(self) -> None:
        with pytest.raises(Exception):
            SurveyFeedbackV0Params(active_season="spring")
        with pytest.raises(Exception):
            SurveyFeedbackV0Params(dr_direction="ventilation")
        with pytest.raises(Exception):
            SurveyFeedbackV0Params(seasonal_overrides={"spring": {}})
        with pytest.raises(Exception):
            SurveyFeedbackV0Params(
                seasonal_overrides={"summer": {"step_K": 9.0}})

    def test_seasonal_value_uses_override_then_flat(self) -> None:
        p = SurveyFeedbackV0Params(
            active_season="summer",
            seasonal_overrides={"summer": {"lambda0_default_per_h": 9.0,
                                           "g_k_hot_per_K": 2.0}},
        )
        assert p.seasonal_value("lambda0_default_per_h") == 9.0
        assert p.seasonal_value("g_k_hot_per_K") == 2.0
        # keys without a summer override fall back to flat (winter) defaults
        assert p.seasonal_value("absent_lambda_multiplier") == \
            p.absent_lambda_multiplier
        # winter flat values unchanged — both seasons' data coexist (D12)
        assert p.lambda0_default_per_h != 9.0

    def test_winter_summer_labels_kept_separate(self) -> None:
        raw = RawSurveyProfile(
            person_id="p1", household_id="h1",
            comfort_winter="Comfortable", comfort_summer="Uncomfortable")
        t = derive_traits(raw, SharedProfileConfig(), RngRegistry(0, "r0"))
        assert t.comfort_winter_label == "Comfortable"
        assert t.comfort_summer_label == "Uncomfortable"


class TestDRDirectionSemantics:
    """D13: heating DR lowers the heating target; cooling DR raises it.
    offered_delta_K is a non-negative magnitude; direction comes from the
    event/param, never from a signed delta. The policy records the event
    direction and emits only the bound protocol decision — the shared DR
    layer applies the signed companion setpoint."""

    def _accepted(self, pol, requested: float = 20.0) -> list:
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        return _decide(pol, _obs(0, EVENT, requested=requested,
                                 temperature=requested + 0.5))

    def test_heating_accept_records_direction(self) -> None:
        pol = make_policy()
        dec = self._accepted(pol, requested=20.0)
        accept = next(d for d in dec
                      if d.action_type == ActionType.ACCEPT_DR)
        assert accept.dr_event_id == EVENT.event_id
        assert accept.requested_value == pytest.approx(2.0)  # magnitude
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)
        assert pol._states["p1"].dr.direction == "heating"

    def test_cooling_accept_records_direction(self) -> None:
        pol = make_policy(dr_direction="cooling")
        dec = self._accepted(pol, requested=24.0)
        accept = next(d for d in dec
                      if d.action_type == ActionType.ACCEPT_DR)
        assert accept.dr_event_id == EVENT.event_id
        assert not any(d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                       for d in dec)
        assert pol._states["p1"].dr.direction == "cooling"

    def test_per_event_direction_overrides_params(self) -> None:
        pol = make_policy()  # default heating
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        ev = DRSpec(event_id="dr-cool-1", start_s=0, end_s=7200,
                    offered_delta_K=2.0, status="offered",
                    direction="cooling")
        dec = _decide(pol, _obs(0, ev, requested=24.0, temperature=24.5))
        accept = next(d for d in dec
                      if d.action_type == ActionType.ACCEPT_DR)
        assert accept.dr_event_id == "dr-cool-1"
        assert pol._states["p1"].dr.direction == "cooling"

    def test_cooling_reduce_moves_back_toward_baseline(self) -> None:
        """Partial reduction in cooling mode lowers the raised target."""
        pol = make_policy(dr_direction="cooling",
                          dr_reduce_min_discomfort_s=900,
                          dr_withdraw_min_discomfort_s=3600,
                          dr_withdraw_min_excess_K=4.0)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        dec = _decide(pol, _obs(0, EVENT, requested=24.0, temperature=24.5))
        for d in dec:
            pol.ingest_feedback(make_feedback(
                [accept_outcome(d)], elapsed_s=300, tick=1))
        # shared-layer companion applies the confirmed (raised) reduction
        pol.ingest_feedback(make_feedback(
            [companion_outcome(EVENT.event_id, applied_C=26.0)],
            elapsed_s=300, tick=1))
        st = pol._states["p1"]
        assert st.current_request_C == pytest.approx(26.0)
        # moderate discomfort: reduce step (not yet withdraw)
        dec = _decide(pol, _obs(1, EVENT, temperature=28.0, cold=0.0,
                                hot=1.5, discomfort_s=1200,
                                requested=26.0))
        reduce = [d for d in dec
                  if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT]
        assert reduce and reduce[0].requested_value < 26.0


class TestActionScope:
    """D13: every emitted decision uses one of the five allowed actions."""

    def _collect(self, pol, seq) -> list:
        out = []
        for obs in seq:
            pol.advance(obs)
            out.extend(asyncio.run(pol.decide(obs)).decisions)
        return out

    def test_decision_factory_rejects_disallowed_action(self) -> None:
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 1})
        obs = _obs(0)
        pol.advance(obs)
        st = pol._states["p1"]
        for bad in (ActionType.OPEN_WINDOW, ActionType.CHANGE_CLOTHING,
                    ActionType.REQUEST_TERMINAL_OPENING,
                    ActionType.REQUEST_WCC_OFFSET,
                    ActionType.DEFER_APPLIANCE):
            with pytest.raises(ValueError):
                pol._mk_decision(st, obs, bad, None, None, "x", None)

    def test_emitted_actions_subset_of_allowed_all_paths(self) -> None:
        all_decisions: list = []

        # (a) cold + hot hazard responses
        for temp in (17.0, 23.5):
            pol = make_policy(lambda0_default_per_h=2.0,
                              lambda0_by_activity={"at_home": 2.0},
                              g_k_cold_per_K=0.0, g_k_hot_per_K=0.0,
                              g_k_discomfort_per_h=0.0)
            pol.reset([make_traits()], {"replicate_id": "r0",
                                        "base_seed": 3})
            all_decisions += self._collect(
                pol, [_obs(i, temperature=temp) for i in range(40)])

        # (b) deterministic threshold mode, both directions
        det = DeterministicThresholdPolicy(
            SurveyFeedbackV0Params(reaction_delay_s=0, cooldown_s=0))
        det.reset([make_traits()], {"replicate_id": "r0", "base_seed": 1})
        all_decisions += self._collect(
            det, [_obs(i, temperature=t) for i, t in
                  enumerate([18.0, 23.5] * 10)])

        # (c) DR accept -> sustained discomfort -> withdraw -> recover
        pol = make_policy(dr_withdraw_min_discomfort_s=1500,
                          dr_reduce_before_withdraw=False)
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 3})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(2.0, 2.0))
        event = DRSpec(event_id="dr-1", start_s=600, end_s=16500,
                       offered_delta_K=2.0, status="offered")
        res = run_loop(pol, T0=20.5, target0=20.0, ticks=60, dt=300,
                       C=5e5, capacity_W=5000.0,
                       dr_plan={k: event for k in range(2, 55)})
        all_decisions += res.decisions

        # (d) DR decline path
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=0.0)
        all_decisions += self._collect(
            pol, [_obs(i, EVENT, temperature=20.5) for i in range(3)])

        # (e) rejected/deferred retry path
        pol = make_policy()
        pol.reset([make_traits()], {"replicate_id": "r0", "base_seed": 9})
        set_prop(pol, "p1", dr_accept_propensity=1.0,
                 dr_delta_interval_K=(1.5, 1.5))
        dec = _decide(pol, _obs(0, EVENT))
        all_decisions += dec
        accept = next(d for d in dec if d.action_type == ActionType.ACCEPT_DR)
        pol.ingest_feedback(make_feedback(
            [accept_outcome(accept, status=OutcomeStatus.DEFERRED,
                            reason="transport_retry")],
            elapsed_s=300, tick=1))
        all_decisions += _decide(pol, _obs(1, EVENT))

        assert all_decisions, "no decisions collected"
        emitted = {d.action_type for d in all_decisions}
        assert emitted <= set(ALLOWED_ACTIONS), emitted - set(ALLOWED_ACTIONS)
        # coverage: each of the DR/setpoint actions was actually exercised
        for required in (ActionType.REQUEST_LOCAL_SETPOINT,
                         ActionType.ACCEPT_DR, ActionType.DECLINE_DR,
                         ActionType.WITHDRAW_DR):
            assert required in emitted, required
