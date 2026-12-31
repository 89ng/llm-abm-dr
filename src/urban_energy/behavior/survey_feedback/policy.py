"""survey_feedback_v0 — survey-parameterized comfort feedback ResidentPolicy.

Implements contracts.ResidentPolicy (reset/advance/decide/ingest_feedback/
snapshot/restore) over contract v0.1 message types.

Mechanics (docs/handoff/09):
* advance() is cheap, idempotent and LLM-free. It integrates the cumulative
  hazard H += lambda*dt_h over *completed* intervals using the piecewise-
  constant lambda fixed at the previous checkpoint. One threshold draw
  E = -log(U) per episode; when H >= E a response is scheduled at the crossing
  time + reaction_delay, aligned to the next checkpoint — never written back
  as an already-executed past action.
* Responses request a bounded setpoint step (cold -> up, hot -> down). T_pref
  is a baseline/recovery reference, NOT a cap: a cold room whose request
  already equals T_pref still gets a higher request (B01).
* DR proposals draw acceptance exactly once per event (seeded by event_id);
  magnitude is chosen once from the persistent tolerance trait and held.
  Sustained discomfort reduces the applied delta or withdraws; after leaving
  an event the resident does not auto-rejoin. Event end restores the normal
  target via the configured immediate / rate-limited strategy.
* The ComfortEvaluator remains the sole integrator of exposure; this policy
  keeps read-only copies only.
"""
from __future__ import annotations

from ...contracts.feasibility import feasible_actions

import math
from datetime import datetime
from typing import Any, Iterable

from ...contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    Decision,
    DecisionBatch,
    DecisionSchedule,
    DecisionStatus,
    DRSpec,
    FeedbackBatch,
    ObservationBatch,
    ObservationMode,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
    SeedSpec,
)
from ...parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
    time_window_for_local_hour,
)
from .profiles import (
    PolicyTraits,
    ResidentTraits,
    derive_propensities,
    derive_traits,
)
from .rng import (
    PURPOSE_COMFORT_HAZARD,
    PURPOSE_DR_EVENT,
    RngRegistry,
)
from .state import (
    DR_ACCEPTED,
    DR_DECLINED,
    DR_EXPIRED,
    DR_NONE,
    DR_OFFERED,
    DR_RECOVERING,
    DR_WITHDRAWN,
    DRState,
    PENDING_COMFORT_SETPOINT,
    PENDING_DR_REDUCE,
    PENDING_DR_RESTORE,
    PendingAction,
    PersonState,
    PolicyState,
)

_ACTIVE_DR_STATUSES = {DR_OFFERED, DR_ACCEPTED}
# DRSpec.status is owned by the shared DR layer: these values are mapped
# verbatim onto local bookkeeping (terminal statuses included — the shared
# layer owns the companion setpoint that restores the baseline).
_AUTHORITATIVE_DR_STATUS = {
    "accepted": DR_ACCEPTED,
    "declined": DR_DECLINED,
    "withdrawn": DR_WITHDRAWN,
    "expired": DR_EXPIRED,
}
_EPS = 1e-9
_OUTCOME_LOG_MAX = 50

# D13: the only ActionTypes this policy may ever emit. Enforced by
# _mk_decision(); the contract's other optional actions (terminal opening,
# wcc offset, clothing, window, appliance deferral) are never produced.
ALLOWED_ACTIONS = frozenset({
    ActionType.HOLD,
    ActionType.REQUEST_LOCAL_SETPOINT,
    ActionType.ACCEPT_DR,
    ActionType.DECLINE_DR,
    ActionType.WITHDRAW_DR,
})


def _period_from_calendar(calendar_time: str | None) -> str | None:
    """Local-time survey window for an ISO calendar_time, or None."""
    if not calendar_time:
        return None
    try:
        return time_window_for_local_hour(datetime.fromisoformat(calendar_time).hour)
    except ValueError:
        return None


class SurveyFeedbackPolicy:
    """Contract ResidentPolicy implementation for survey_feedback_v0."""

    policy_kind = PolicyKind.SURVEY_FEEDBACK_V0

    def __init__(
        self,
        params: SurveyFeedbackV0Params | dict | None = None,
    ) -> None:
        if params is None:
            self.params = SurveyFeedbackV0Params()
        elif isinstance(params, SurveyFeedbackV0Params):
            self.params = params
        else:
            self.params = SurveyFeedbackV0Params.model_validate(params)
        self._traits: dict[str, ResidentTraits] = {}  # shared profile record
        self._prop: dict[str, PolicyTraits] = {}  # policy-private numerics
        self._states: dict[str, PersonState] = {}
        self._rng: RngRegistry | None = None
        self._replicate_id = "r000"
        self._base_seed = 0
        self._due: dict[str, list[str]] = {}
        self.prior_penalties: dict[str, float] = {}

    def set_previous_evening(self, pid: str, occupied_cold_degree_hours: float, withdrew: bool) -> None:
        self.prior_penalties[pid] = (self.params.prior_discomfort_beta * occupied_cold_degree_hours
                                     + self.params.prior_withdrawal_gamma * int(withdrew))

    # ------------------------------------------------------------------ reset

    def reset(self, profiles: Any, seed_spec: Any) -> None:
        """``profiles`` is a list of RawSurveyProfile /
        PredictedHouseholdProfile / ResidentTraits (or dicts with a ``kind``
        field), or a dict {"profiles": [...], "params": {...}}."""
        if isinstance(profiles, dict) and "profiles" in profiles:
            if "params" in profiles and profiles["params"] is not None:
                raw_params = profiles["params"]
                self.params = (
                    raw_params
                    if isinstance(raw_params, SurveyFeedbackV0Params)
                    else SurveyFeedbackV0Params.model_validate(raw_params)
                )
            profile_list = profiles["profiles"]
        else:
            profile_list = profiles
        if isinstance(profile_list, dict):
            # a single profile dict was passed instead of a list
            profile_list = [profile_list]
        if not isinstance(profile_list, Iterable):
            raise TypeError("profiles must be an iterable of profile records")

        if isinstance(seed_spec, SeedSpec):
            replicate_id, base_seed = seed_spec.replicate_id, seed_spec.base_seed
        elif isinstance(seed_spec, dict):
            replicate_id = seed_spec.get("replicate_id", "r000")
            base_seed = int(seed_spec.get("base_seed", 0))
        else:
            replicate_id = getattr(seed_spec, "replicate_id", "r000")
            base_seed = int(getattr(seed_spec, "base_seed", 0))
        self._replicate_id = str(replicate_id)
        self._base_seed = base_seed
        self.prior_penalties.clear()
        self._rng = RngRegistry(base_seed=self._base_seed,
                                replicate_id=self._replicate_id)

        self._traits = {}
        self._prop = {}
        self._states = {}
        self._due = {}
        for raw in profile_list:
            # shared layer: derive_traits only reads params.profile (the
            # SharedProfileConfig block every policy family consumes, D11)
            traits = derive_traits(raw, self.params, self._rng)
            self._traits[traits.person_id] = traits
            # private layer: propensity numerics for survey_feedback_v0
            self._prop[traits.person_id] = derive_propensities(
                traits, self.params)
            self._states[traits.person_id] = PersonState(
                person_id=traits.person_id, household_id=traits.household_id
            )

    # ---------------------------------------------------------------- helpers

    def _draw_threshold(self, person_id: str) -> float:
        assert self._rng is not None
        u = self._rng.draw_uniform(person_id, PURPOSE_COMFORT_HAZARD)
        u = min(max(u, 1e-12), 1.0 - 1e-12)
        return -math.log(u)

    def _new_request_id(self, run_id: str, state: PersonState) -> str:
        state.decision_seq += 1
        return f"{run_id}:sfv0:{state.person_id}:{state.decision_seq:05d}"

    @staticmethod
    def _discomfort_direction(state: PersonState) -> str | None:
        if state.observation_mode == ObservationMode.SENSATION_ONLY.value:
            s = (state.sensation or "").lower()
            if "cold" in s or "cool" in s:
                return "cold"
            if "hot" in s or "warm" in s:
                return "hot"
            return None
        if state.cold_excess_K > _EPS:
            return "cold"
        if state.hot_excess_K > _EPS:
            return "hot"
        return None

    def _lambda(
        self, state: PersonState, prop: PolicyTraits
    ) -> float:
        """Piecewise-constant hazard rate (per hour) for the next interval.

        Hazard-group params are read through ``seasonal_value`` so the active
        season's overrides apply (D12); propensity numerics come from the
        policy-private PolicyTraits, not the shared trait record.
        """
        p = self.params
        direction = self._discomfort_direction(state)
        if direction is None:
            return 0.0
        lam = p.seasonal_value("lambda0_by_activity").get(
            state.activity or "unknown",
            p.seasonal_value("lambda0_default_per_h"))
        if state.presence is False:
            lam *= p.seasonal_value("absent_lambda_multiplier")
        if state.activity and "sleep" in state.activity:
            lam *= p.seasonal_value("sleeping_lambda_multiplier")
        min_factor = p.seasonal_value("propensity_lambda_min_factor")
        propensity_factor = (
            min_factor + (1.0 - min_factor) * prop.adjust_propensity
        )
        g = (
            1.0
            + p.seasonal_value("g_k_cold_per_K") * state.cold_excess_K
            + p.seasonal_value("g_k_hot_per_K") * state.hot_excess_K
            + p.seasonal_value("g_k_discomfort_per_h")
            * (state.continuous_discomfort_s / 3600.0)
        )
        return lam * propensity_factor * g * prop.habit_multiplier \
            * prop.label_lambda_multiplier

    # ---------------------------------------------------------------- advance

    def advance(self, observations: ObservationBatch) -> DecisionSchedule:
        self._due = {}
        next_due: int | None = None
        for p_obs in observations.persons:
            state = self._states.get(p_obs.person_id)
            traits = self._traits.get(p_obs.person_id)
            prop = self._prop.get(p_obs.person_id)
            if state is None or traits is None or prop is None:
                continue
            person_next = self._advance_person(
                state, traits, prop, p_obs, observations)
            if person_next is not None:
                next_due = person_next if next_due is None else min(next_due, person_next)
        return DecisionSchedule(
            due_person_ids=[pid for pid, r in self._due.items() if r],
            next_due_s=next_due,
            reason_codes={pid: r for pid, r in self._due.items() if r},
        )

    def _advance_person(
        self,
        state: PersonState,
        traits: ResidentTraits,
        prop: PolicyTraits,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> int | None:
        elapsed = batch.elapsed_s
        # only snapshots strictly newer than the last processed one may
        # integrate; repeated or stale snapshots are idempotent no-ops
        is_new_snapshot = elapsed > state.last_obs_elapsed_s

        if is_new_snapshot:
            self._integrate_hazard(state, traits, p_obs, batch)
            self._copy_observation(state, p_obs, batch)
            state.last_obs_elapsed_s = elapsed
            self._reevaluate_pending(state, batch)
            self._update_dr(state, prop, p_obs, batch)
            self._continue_recovery(state, batch)
            self._refresh_lambda(state, prop)
            self._schedule_deterministic(state, batch)

        self._mark_due(state, traits, p_obs, batch)
        return self._next_due_for(state, batch)

    # -- hazard ---------------------------------------------------------

    def _integrate_hazard(
        self,
        state: PersonState,
        traits: ResidentTraits,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> None:
        """Accumulate H over the completed interval [prev, elapsed).

        Piecewise-constant lambda decided at the previous checkpoint is used;
        this is the documented approximation. Repeated snapshots never
        re-integrate (guarded by last_obs_elapsed_s).
        """
        dt_s = batch.observation_delta_s
        elapsed = batch.elapsed_s
        if self.params.response_model != "hazard":
            return
        if dt_s <= 0 or state.hazard_threshold_E is None:
            return
        if state.pending is not None:
            return  # hazard paused while a reaction is scheduled
        if not state.discomfort_episode_active or state.lambda_per_h <= 0.0:
            return
        # integrate exactly the completed interval declared by the batch
        # ([elapsed-dt, elapsed)), clipped to hazard-active time and never
        # double-counting intervals already integrated
        acc_start = max(elapsed - dt_s, state.cooldown_until_s,
                        state.last_obs_elapsed_s)
        acc_s = max(0, elapsed - acc_start)
        if acc_s <= 0:
            return
        H_prev = state.hazard_H
        E = state.hazard_threshold_E
        H_new = H_prev + state.lambda_per_h * acc_s / 3600.0
        if H_new < E:
            state.hazard_H = H_new
            return
        # threshold crossed inside the completed interval: solve the crossing
        # time, schedule at crossing + reaction_delay (>= now), and reset H.
        cross_s = acc_start + (E - H_prev) / state.lambda_per_h * 3600.0
        state.hazard_H = 0.0
        state.hazard_threshold_E = self._draw_threshold(state.person_id)
        direction = self._discomfort_direction(state)
        if direction is None:
            direction = "cold" if p_obs.comfort_state.cold_excess_K >= \
                p_obs.comfort_state.hot_excess_K else "hot"
        # desired reaction time = crossing + delay, solved exactly (grid-
        # independent); the action executes at the next checkpoint >= due_s
        # and is never written back as an already-executed past action.
        due = int(math.ceil(cross_s)) + self.params.reaction_delay_s
        state.pending = PendingAction(
            kind=PENDING_COMFORT_SETPOINT,
            direction="up" if direction == "cold" else "down",
            due_s=due,
            request_id=self._new_request_id(batch.run_id, state),
            reason_code="cold_discomfort" if direction == "cold" else "hot_discomfort",
        )
        state.outcome_log.append({
            "event": "hazard_crossed", "cross_s": int(math.ceil(cross_s)),
            "due_s": due, "direction": direction,
        })

    def _refresh_lambda(self, state: PersonState, prop: PolicyTraits) -> None:
        lam = self._lambda(state, prop)
        state.lambda_per_h = lam
        was_active = state.discomfort_episode_active
        state.discomfort_episode_active = lam > 0.0
        if state.discomfort_episode_active and not was_active:
            # new discomfort episode: fresh accumulation with a fresh threshold
            state.hazard_H = 0.0
            state.hazard_threshold_E = self._draw_threshold(state.person_id)

    def _schedule_deterministic(
        self, state: PersonState, batch: ObservationBatch
    ) -> None:
        """Deterministic debug path (DeterministicThresholdPolicy)."""
        if self.params.response_model != "deterministic":
            return
        if state.pending is not None or batch.elapsed_s < state.cooldown_until_s:
            return
        direction = self._discomfort_direction(state)
        if direction is None:
            return
        excess = state.cold_excess_K if direction == "cold" else state.hot_excess_K
        if excess <= self.params.discomfort_deadband_K:
            return
        state.pending = PendingAction(
            kind=PENDING_COMFORT_SETPOINT,
            direction="up" if direction == "cold" else "down",
            due_s=batch.elapsed_s + self.params.reaction_delay_s,
            request_id=self._new_request_id(batch.run_id, state),
            reason_code="cold_discomfort" if direction == "cold" else "hot_discomfort",
        )

    # -- observation copy ------------------------------------------------

    def _copy_observation(
        self,
        state: PersonState,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> None:
        cs = p_obs.comfort_state
        state.cold_excess_K = cs.cold_excess_K
        state.hot_excess_K = cs.hot_excess_K
        state.continuous_discomfort_s = cs.continuous_discomfort_s
        state.occupied_degree_hours = cs.occupied_degree_hours
        state.activity = p_obs.current_activity
        state.presence = p_obs.presence
        state.observation_mode = p_obs.observation_mode.value
        state.sensation = p_obs.sensation
        if state.current_request_C is None:
            state.current_request_C = (
                p_obs.requested_setpoint_C
                or (p_obs.current_applied_control.room_target_C
                    if p_obs.current_applied_control else None)
                or self._traits[state.person_id].T_pref_C
            )

    # -- pending re-evaluation -------------------------------------------

    def _reevaluate_pending(self, state: PersonState, batch: ObservationBatch) -> None:
        """Cancel or re-assess an un-emitted pending action if discomfort has
        vanished or reversed direction while the reaction was delayed."""
        pending = state.pending
        if pending is None or pending.emitted:
            return
        if pending.kind != PENDING_COMFORT_SETPOINT:
            return
        direction = self._discomfort_direction(state)
        want = "cold" if pending.direction == "up" else "hot"
        if direction != want:
            state.outcome_log.append({
                "event": "pending_cancelled",
                "request_id": pending.request_id,
                "reason": ("discomfort_resolved" if direction is None
                           else "discomfort_reversed"),
                "elapsed_s": batch.elapsed_s,
            })
            state.pending = None
            state.cooldown_until_s = batch.elapsed_s  # resume hazard now

    # -- DR --------------------------------------------------------------

    def _dr_period_propensity(
        self, prop: PolicyTraits, period: str | None
    ) -> float:
        fallback = self.params.profile.priors.unknown_period_propensity
        if period is None:
            return fallback
        return prop.period_propensities.get(period, fallback)

    def _dr_accept_prob(self, prop: PolicyTraits, period: str | None) -> float:
        a = prop.dr_accept_propensity
        b = self._dr_period_propensity(prop, period)
        rule = self.params.dr_combine_rule
        if rule == "product":
            return a * b
        if rule == "min":
            return min(a, b)
        return math.sqrt(a * b)

    def adjusted_dr_probability(self, person_id: str, probability: float) -> float:
        """P1+ applies the previous occupied cold K-hours and withdrawal logit costs."""
        penalty = self.prior_penalties.get(person_id, 0.0)
        if not penalty or not 0.0 < probability < 1.0:
            return probability
        odds = probability / (1.0 - probability) * math.exp(-penalty)
        return odds / (1.0 + odds)

    def _draw_dr_decision(
        self, state: PersonState, prop: PolicyTraits,
        event_id: str, period: str | None,
    ) -> None:
        """Draw the (single) acceptance decision + held magnitude for an event."""
        assert self._rng is not None
        p_accept = self.adjusted_dr_probability(state.person_id, self._dr_accept_prob(prop, period))
        u = self._rng.draw_uniform(state.person_id, PURPOSE_DR_EVENT,
                                   extra=f"{event_id}|accept")
        accepted = u < p_accept
        lo, hi = prop.dr_delta_interval_K
        delta = self._rng.draw_interval(state.person_id, PURPOSE_DR_EVENT,
                                        lo, hi, extra=f"{event_id}|delta")
        state.dr.decision_drawn = True
        state.dr.accepted = accepted
        state.dr.delta_K = delta
        # the applied magnitude is settled by the shared layer's companion
        # outcomes, never by the drawn intent
        state.dr.applied_delta_K = 0.0
        state.dr.baseline_setpoint_C = state.current_request_C
        state.dr.last_period = period

    def _update_dr(
        self,
        state: PersonState,
        prop: PolicyTraits,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> None:
        dr_obs = p_obs.dr_event
        period = _period_from_calendar(batch.calendar_time)

        ext_status = (dr_obs.status if dr_obs else None) or (
            "offered" if dr_obs else None)

        # --- a different event id arrives -------------------------------
        if dr_obs is not None and dr_obs.event_id != state.dr.event_id:
            if state.dr.status in _ACTIVE_DR_STATUSES | {DR_RECOVERING}:
                # previous event implicitly ended; flag recovery of the
                # normal target (a restore pending is queued below).
                state.dr.status = DR_RECOVERING
            keep_dr = state.dr
            state.dr = DRState(event_id=dr_obs.event_id, status=DR_OFFERED)
            state.dr.last_period = period
            # Direction semantics (D12/D13): a per-event "direction" extra on
            # DRSpec overrides params.dr_direction; offered_delta_K stays a
            # non-negative magnitude, the setpoint sign comes from direction.
            direction = getattr(dr_obs, "direction", None) \
                or self.params.dr_direction
            state.dr.direction = (
                "cooling" if self.params.dr_direction_sign(direction) > 0
                else "heating"
            )
            state.dr.baseline_setpoint_C = (
                keep_dr.baseline_setpoint_C
                if keep_dr.baseline_setpoint_C is not None
                else state.current_request_C
            )
            # one acceptance draw per event id, seeded by the event id
            self._draw_dr_decision(state, prop, dr_obs.event_id, period)

        dr = state.dr
        if dr.event_id is None:
            return

        if dr_obs is not None:
            # same event guaranteed here (the block above re-keys on a new
            # id): bound the effective held magnitude by the published
            # offer if smaller — the draw (dr.delta_K) stays intact and
            # applied_delta_K is otherwise settled by companion outcomes
            offered = getattr(dr_obs, "offered_delta_K", None)
            if (
                offered is not None
                and 0 <= offered < dr.applied_delta_K - _EPS
            ):
                dr.applied_delta_K = offered
            # --- authoritative shared-layer participation status -------
            # Applies even when the local emit flags are unconfirmed
            # (e.g. after checkpoint restore). Terminal statuses go
            # straight to the local terminal state: the shared layer owns
            # the restore, so they never enter DR_RECOVERING.
            auth = _AUTHORITATIVE_DR_STATUS.get(ext_status or "")
            if auth is not None:
                dr.status = auth
                if auth != DR_ACCEPTED:
                    return
            elif ext_status in ("ended", "cancelled", "completed"):
                # legacy ended vocabulary, not an authoritative status
                if dr.status in _ACTIVE_DR_STATUSES:
                    dr.status = DR_RECOVERING
                    return
                if dr.status == DR_NONE:
                    dr.status = DR_EXPIRED
                    return
        else:
            # event absent from the observation: it implicitly ended and
            # the local recovery path drives the target back (the shared
            # layer's restore companion, when it arrives, is consumed as
            # an ordinary executed setpoint outcome).
            if dr.status in _ACTIVE_DR_STATUSES:
                dr.status = DR_RECOVERING
                return
            if dr.status == DR_NONE:
                dr.status = DR_EXPIRED
                return

        # --- named config: re-evaluate on survey-window boundary --------
        if (
            self.params.dr_reconsider_on_period_change
            and dr.status == DR_ACCEPTED
            and period is not None
            and dr.last_period is not None
            and period != dr.last_period
        ):
            assert self._rng is not None
            p_accept = self._dr_accept_prob(prop, period)
            u = self._rng.draw_uniform(state.person_id, PURPOSE_DR_EVENT,
                                       extra=f"{dr.event_id}|reconsider|{period}")
            dr.last_period = period
            if u >= p_accept:
                self._mark_due_reason(state, "dr_withdraw_period_change")
        elif period is not None:
            dr.last_period = dr.last_period or period

    def _continue_recovery(self, state: PersonState, batch: ObservationBatch) -> None:
        """Queue the next restore step while an event is being recovered.

        ``immediate`` restores the baseline in one request; ``rate_limited``
        emits bounded steps chained across checkpoints until the baseline is
        reached. Never auto-rejoins: recovery only moves the setpoint request.
        """
        dr = state.dr
        if dr.status != DR_RECOVERING or state.pending is not None:
            return
        baseline = dr.baseline_setpoint_C
        if baseline is None or state.current_request_C is None:
            dr.status = DR_EXPIRED
            return
        if abs(baseline - state.current_request_C) <= _EPS:
            dr.status = DR_EXPIRED
            return
        state.pending = PendingAction(
            kind=PENDING_DR_RESTORE,
            direction="toward",
            target_C=baseline,
            due_s=batch.elapsed_s,
            request_id=self._new_request_id(batch.run_id, state),
            reason_code="dr_recovery",
        )

    # -- due computation --------------------------------------------------

    def _mark_due_reason(self, state: PersonState, reason: str) -> None:
        self._due.setdefault(state.person_id, [])
        if reason not in self._due[state.person_id]:
            self._due[state.person_id].append(reason)

    def _mark_due(
        self,
        state: PersonState,
        traits: ResidentTraits,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> None:
        elapsed = batch.elapsed_s
        dr = state.dr

        if state.pending is not None and not state.pending.emitted:
            if state.pending.due_s <= elapsed:
                self._mark_due_reason(state, state.pending.reason_code or "reaction_due")

        if dr.status == DR_OFFERED and dr.decision_drawn and not dr.decision_emitted:
            self._mark_due_reason(state, "dr_offer")

        if dr.status == DR_ACCEPTED and not dr.withdraw_emitted:
            excess = max(state.cold_excess_K, state.hot_excess_K)
            sustained = state.continuous_discomfort_s
            if (
                sustained >= self.params.dr_withdraw_min_discomfort_s
                or excess >= self.params.dr_withdraw_min_excess_K
            ):
                self._mark_due_reason(state, "dr_withdraw_discomfort")
            elif (
                self.params.dr_reduce_before_withdraw
                and sustained >= self.params.dr_reduce_min_discomfort_s
                and dr.applied_delta_K > _EPS
                and state.pending is None
                and elapsed >= state.cooldown_until_s
            ):
                # partial reduction of the held DR magnitude
                state.pending = PendingAction(
                    kind=PENDING_DR_REDUCE,
                    direction="toward",
                    target_C=None,  # resolved at decide time
                    due_s=elapsed,
                    request_id=self._new_request_id(batch.run_id, state),
                    reason_code="dr_reduce_discomfort",
                )
                self._mark_due_reason(state, "dr_reduce_discomfort")

    def _next_due_for(self, state: PersonState, batch: ObservationBatch) -> int | None:
        candidates: list[int] = []
        if state.pending is not None and not state.pending.emitted:
            candidates.append(max(state.pending.due_s, batch.elapsed_s))
        if state.cooldown_until_s > batch.elapsed_s:
            candidates.append(state.cooldown_until_s)
        if (
            self.params.response_model == "hazard"
            and state.discomfort_episode_active
            and state.lambda_per_h > 0
            and state.hazard_threshold_E is not None
            and state.pending is None
        ):
            remain_h = (state.hazard_threshold_E - state.hazard_H) \
                / state.lambda_per_h
            cross = batch.elapsed_s + int(math.ceil(remain_h * 3600.0))
            if cross > batch.elapsed_s:
                candidates.append(cross)
        return min(candidates) if candidates else None

    # ---------------------------------------------------------------- decide

    async def decide(self, observations: ObservationBatch) -> DecisionBatch:
        decisions: list[Decision] = []
        for p_obs in observations.persons:
            state = self._states.get(p_obs.person_id)
            traits = self._traits.get(p_obs.person_id)
            if state is None or traits is None:
                continue
            reasons = list(self._due.get(p_obs.person_id, []))
            emitted: list[Decision] = []
            for reason in reasons:
                emitted.extend(
                    self._decide_for(reason, state, traits, p_obs, observations)
                )
            allowed = feasible_actions(p_obs)
            # Older feedback adapters echo the original offer after acceptance.
            if state.dr.status == DR_ACCEPTED and ActionType.WITHDRAW_DR in p_obs.control_capabilities:
                allowed = feasible_actions(p_obs, phase="accepted")
            emitted = [d for d in emitted if d.action_type in allowed]
            if reasons and not emitted:
                # due person resolved to no action (e.g. pending cancelled);
                # explicit hold keeps the decision trace auditable
                emitted.append(self._mk_decision(
                    state, observations, ActionType.HOLD, None, None,
                    "hold_no_action", f"resolved={','.join(reasons)}",
                ))
            decisions.extend(emitted)
        return DecisionBatch(
            schema_version=CONTRACT_VERSION,
            run_id=observations.run_id,
            tick_id=observations.tick_id,
            elapsed_s=observations.elapsed_s,
            snapshot_id=observations.snapshot_id,
            decisions=decisions,
        )

    def _mk_decision(
        self,
        state: PersonState,
        batch: ObservationBatch,
        action: ActionType,
        value: float | None,
        unit: str | None,
        reason: str,
        note: str | None,
        request_id: str | None = None,
        valid_s: int = 1800,
        dr_event_id: str | None = None,
    ) -> Decision:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(
                f"survey_feedback_v0 may not emit {action.value!r} "
                f"(allowed: {sorted(a.value for a in ALLOWED_ACTIONS)})"
            )
        return Decision(
            request_id=request_id or self._new_request_id(batch.run_id, state),
            person_id=state.person_id,
            household_id=state.household_id,
            action_type=action,
            requested_value=value,
            unit=unit,
            effective_from_s=batch.elapsed_s,
            valid_until_s=batch.elapsed_s + valid_s,
            reason_code=reason,
            note=note,
            dr_event_id=dr_event_id,
            policy_kind=self.policy_kind,
            decision_status=DecisionStatus.READY,
        )

    def _bounded_step_target(
        self, state: PersonState, direction: str, elapsed_s: int
    ) -> float | None:
        p = self.params
        if state.current_request_C is None:
            return None
        step = min(p.step_K, p.max_single_adjust_K)
        if state.last_change_applied_s is not None:
            hours = max(0.0, (elapsed_s - state.last_change_applied_s) / 3600.0)
            step = min(step, p.rate_limit_K_per_h * hours)
        if step <= _EPS:
            return None
        target = state.current_request_C + (step if direction == "up" else -step)
        return min(max(target, p.request_min_C), p.request_max_C)

    def _decide_for(
        self,
        reason: str,
        state: PersonState,
        traits: ResidentTraits,
        p_obs: PersonObservation,
        batch: ObservationBatch,
    ) -> list[Decision]:
        dr = state.dr
        elapsed = batch.elapsed_s
        out: list[Decision] = []

        # --- DR offer: emit the once-drawn decision --------------------
        if reason == "dr_offer" and dr.status == DR_OFFERED and dr.decision_drawn:
            dr.decision_emitted = True
            period = _period_from_calendar(batch.calendar_time) or "unknown"
            if dr.decision_request_id is None:
                dr.decision_request_id = self._new_request_id(
                    batch.run_id, state)
            if dr.accepted:
                out.append(self._mk_decision(
                    state, batch, ActionType.ACCEPT_DR, dr.delta_K, "K",
                    "dr_accept",
                    f"period={period} delta_held_K={dr.delta_K:.3f} "
                    f"dr_event={dr.event_id}",
                    request_id=dr.decision_request_id,
                    valid_s=max(0, int(
                        (dr_obs_end(batch, state) or elapsed + 3600) - elapsed)),
                    dr_event_id=dr.event_id,
                ))
                # the shared DR layer emits the companion
                # request_local_setpoint that applies the confirmed
                # reduction — the policy emits only the protocol decision
            else:
                out.append(self._mk_decision(
                    state, batch, ActionType.DECLINE_DR, None, None,
                    "dr_decline", f"period={period}",
                    request_id=dr.decision_request_id,
                    dr_event_id=dr.event_id,
                ))
            return out

        # --- DR withdrawal ----------------------------------------------
        if reason in ("dr_withdraw_discomfort", "dr_withdraw_period_change") \
                and dr.status == DR_ACCEPTED:
            dr.withdraw_emitted = True
            if dr.withdraw_request_id is None:
                dr.withdraw_request_id = self._new_request_id(
                    batch.run_id, state)
            out.append(self._mk_decision(
                state, batch, ActionType.WITHDRAW_DR, None, None,
                "withdraw_due_to_discomfort" if reason == "dr_withdraw_discomfort"
                else "withdraw_period_reconsideration",
                f"dr_event={dr.event_id}",
                request_id=dr.withdraw_request_id,
                dr_event_id=dr.event_id,
            ))
            # the shared DR layer restores the frozen baseline — no
            # companion setpoint is emitted from here
            return out

        # --- pending timed actions --------------------------------------
        pending = state.pending
        if pending is None or pending.emitted or pending.due_s > elapsed:
            return out

        if pending.kind == PENDING_COMFORT_SETPOINT:
            direction = self._discomfort_direction(state)
            want = "cold" if pending.direction == "up" else "hot"
            if direction != want:
                state.pending = None
                return out
            target = self._bounded_step_target(state, pending.direction, elapsed)
            if target is None:
                state.pending = None  # nothing actionable; rate-limited to ~0
                return out
            pending.emitted = True
            out.append(self._mk_decision(
                state, batch, ActionType.REQUEST_LOCAL_SETPOINT, target, "degC",
                pending.reason_code,
                f"step bounded by step_K/{self.params.max_single_adjust_K}",
                request_id=pending.request_id,
            ))
            return out

        if pending.kind in (PENDING_DR_RESTORE, PENDING_DR_REDUCE):
            target = self._resolve_dr_target(state, pending, elapsed)
            if target is None:
                state.pending = None
                if pending.kind == PENDING_DR_RESTORE:
                    dr.status = DR_EXPIRED
                return out
            pending.emitted = True
            out.append(self._mk_decision(
                state, batch, ActionType.REQUEST_LOCAL_SETPOINT, target, "degC",
                pending.reason_code or "dr_restore", f"dr_event={dr.event_id}",
                request_id=pending.request_id,
            ))
            return out

        return out

    def _resolve_dr_target(
        self, state: PersonState, pending: PendingAction, elapsed: int
    ) -> float | None:
        """Immediate / rate-limited movement toward the restore (or reduce)
        target. Returns None when already at target."""
        dr = state.dr
        cur = state.current_request_C
        if cur is None:
            return None
        goal: float | None
        if pending.kind == PENDING_DR_REDUCE:
            if dr.baseline_setpoint_C is None:
                return None
            new_delta = max(0.0, dr.applied_delta_K - self.params.dr_reduce_step_K)
            sign = self.params.dr_direction_sign(dr.direction)
            goal = dr.baseline_setpoint_C + sign * new_delta
            pending.target_C = goal  # remembered for feedback accounting
            step_limit = self.params.dr_reduce_step_K
        else:
            goal = pending.target_C
            if goal is None:
                return None
            if self.params.dr_recovery == "immediate":
                step_limit = abs(goal - cur)
            else:  # rate_limited
                hours = max(
                    0.0,
                    (elapsed - (state.last_change_applied_s or 0)) / 3600.0,
                )
                step_limit = self.params.rate_limit_K_per_h * hours
                if step_limit <= _EPS:
                    step_limit = self.params.step_K  # never stall recovery
                step_limit = min(step_limit, self.params.max_single_adjust_K)
        if abs(goal - cur) <= _EPS:
            return None
        move = min(abs(goal - cur), step_limit)
        target = cur + math.copysign(move, goal - cur)
        return min(max(target, self.params.request_min_C), self.params.request_max_C)

    # ----------------------------------------------------------- feedback

    def ingest_feedback(self, feedback: FeedbackBatch) -> None:
        elapsed = feedback.elapsed_s
        outcomes_by_person: dict[str, list[ActionOutcome]] = {}
        for oc in feedback.action_outcomes:
            pid = oc.requested_action.person_id
            outcomes_by_person.setdefault(pid, []).append(oc)

        for pid, outcomes in outcomes_by_person.items():
            state = self._states.get(pid)
            if state is None:
                continue
            for oc in outcomes:
                state.last_outcome_status = oc.status.value
                state.last_outcome_reason = oc.reason_code
                state.last_outcome_request_id = oc.request_id
                state.outcome_log.append({
                    "event": "action_outcome",
                    "request_id": oc.request_id,
                    "status": oc.status.value,
                    "reason_code": oc.reason_code,
                    "action": oc.requested_action.action_type.value,
                    "elapsed_s": elapsed,
                })
                if len(state.outcome_log) > _OUTCOME_LOG_MAX:
                    state.outcome_log = state.outcome_log[-_OUTCOME_LOG_MAX:]
                self._apply_outcome(state, oc, elapsed)

        for fp in feedback.persons:
            state = self._states.get(fp.person_id)
            if state is None:
                continue
            if fp.comfort_state is not None:
                state.cold_excess_K = fp.comfort_state.cold_excess_K
                state.hot_excess_K = fp.comfort_state.hot_excess_K
                state.continuous_discomfort_s = fp.comfort_state.continuous_discomfort_s
                state.occupied_degree_hours = fp.comfort_state.occupied_degree_hours
            # an explicit expired status in feedback ends the event; a missing
            # dr_event field is "no update", NOT an implicit end — the next
            # ObservationBatch is authoritative for absence.
            if fp.dr_event is not None:
                self._dr_external_status(state, fp.dr_event, elapsed)

    def _apply_outcome(
        self, state: PersonState, oc: ActionOutcome, elapsed: int
    ) -> None:
        action = oc.requested_action.action_type
        applied_value: float | None = None
        if oc.applied_action is not None and oc.applied_action.room_target_C is not None:
            applied_value = oc.applied_action.room_target_C
        elif oc.validated_action is not None:
            applied_value = oc.validated_action.value

        executed = oc.status in (OutcomeStatus.ACCEPTED, OutcomeStatus.CLIPPED)
        # Protocol outcomes: ACCEPTED/CLIPPED/DUPLICATE confirm the action
        # (a confirmation, not physical execution — the shared DR layer
        # emits the companion setpoint separately); REJECTED is a permanent
        # refusal — a settled action is never re-emitted with a new request
        # id, so only deferred/transport failures reopen the emit flag.
        confirmed = executed or oc.status == OutcomeStatus.DUPLICATE
        rejected = oc.status == OutcomeStatus.REJECTED
        if action == ActionType.ACCEPT_DR:
            if confirmed:
                state.dr.status = DR_ACCEPTED
            elif not rejected:
                state.dr.decision_emitted = False  # retry emit, same draw
        elif action == ActionType.DECLINE_DR:
            if confirmed:
                state.dr.status = DR_DECLINED
            elif not rejected:
                state.dr.decision_emitted = False
        elif action == ActionType.WITHDRAW_DR:
            if confirmed:
                # the shared layer restores the frozen baseline — the
                # withdraw goes straight to the terminal state
                state.dr.status = DR_WITHDRAWN
            elif not rejected:
                state.dr.withdraw_emitted = False  # retry emit next checkpoint

        # setpoint outcomes
        pending = state.pending
        matched = pending is not None and pending.request_id == oc.request_id
        if action == ActionType.REQUEST_LOCAL_SETPOINT:
            if executed and applied_value is not None:
                state.current_request_C = applied_value
                state.last_change_applied_s = elapsed
                if matched and pending is not None and pending.kind == PENDING_DR_REDUCE \
                        and state.dr.baseline_setpoint_C is not None:
                    state.dr.applied_delta_K = abs(
                        state.dr.baseline_setpoint_C - applied_value)
                if matched and pending is not None and pending.kind == PENDING_DR_RESTORE \
                        and state.dr.status == DR_RECOVERING:
                    goal = pending.target_C
                    if goal is None or abs(goal - applied_value) <= _EPS:
                        state.dr.status = DR_EXPIRED
                    # else stays RECOVERING; next advance queues the next step
            # rejected/clipped-without-value: request NOT applied — keep
            # current_request_C unchanged (B07: never assume execution)

        if matched:
            state.pending = None
            state.cooldown_until_s = elapsed + self.params.cooldown_s

        # DR companion bookkeeping: the shared DR layer applies/restores
        # the reduction through ordinary request_local_setpoint outcomes
        # marked with reason_code dr_participation/dr_revoke and the bound
        # dr_event_id — match either marker. A rejected companion leaves
        # current_request_C unchanged (generic rule above).
        is_dr_companion = (
            state.dr.status == DR_ACCEPTED
            and oc.requested_action.reason_code == "dr_participation"
        ) or (
            state.dr.event_id is not None
            and getattr(oc.requested_action, "dr_event_id", None)
            == state.dr.event_id
        )
        if action == ActionType.REQUEST_LOCAL_SETPOINT and executed \
                and state.dr.baseline_setpoint_C is not None \
                and applied_value is not None \
                and is_dr_companion:
            state.dr.applied_delta_K = abs(
                state.dr.baseline_setpoint_C - applied_value)

    def _dr_external_status(
        self, state: PersonState, dr_obs: DRSpec | None, elapsed: int
    ) -> None:
        dr = state.dr
        if dr.event_id is None or dr_obs is None:
            return
        if dr_obs.event_id != dr.event_id:
            return
        auth = _AUTHORITATIVE_DR_STATUS.get(dr_obs.status or "")
        if auth is not None:
            # authoritative even when local emit flags are unconfirmed;
            # terminal states bypass DR_RECOVERING (shared layer restores)
            dr.status = auth
            return
        if dr_obs.status in ("ended", "cancelled", "completed"):
            if dr.status in _ACTIVE_DR_STATUSES:
                dr.status = DR_RECOVERING
                # recovery pending is queued on the next advance

    # -------------------------------------------------- snapshot / restore

    def snapshot(self) -> dict:
        return PolicyState(
            policy_name=self.params.policy_name,
            params=self.params.model_dump(mode="json"),
            replicate_id=self._replicate_id,
            base_seed=self._base_seed,
            persons={pid: st.to_dict() for pid, st in self._states.items()},
            traits={pid: tr.model_dump(mode="json")
                    for pid, tr in self._traits.items()},
            prop={pid: pr.model_dump(mode="json")
                  for pid, pr in self._prop.items()},
            rng=self._rng.snapshot_state() if self._rng else {},
            due={pid: list(reasons) for pid, reasons in self._due.items()},
            prior_penalties=dict(self.prior_penalties),
        ).to_dict()

    def restore(self, state: dict) -> None:
        snap = PolicyState.from_dict(state)
        if snap.policy_name != self.params.policy_name:
            raise ValueError(
                f"snapshot policy {snap.policy_name!r} != {self.params.policy_name!r}"
            )
        self.params = SurveyFeedbackV0Params.model_validate(snap.params)
        self.prior_penalties = dict(snap.prior_penalties)
        self._replicate_id = snap.replicate_id
        self._base_seed = snap.base_seed
        self._traits = {
            pid: ResidentTraits.model_validate(tr)
            for pid, tr in snap.traits.items()
        }
        self._prop = {
            pid: PolicyTraits.model_validate(pr)
            for pid, pr in snap.prop.items()
        }
        # snapshots from before the prop/traits split: re-derive deterministically
        for pid, tr in self._traits.items():
            self._prop.setdefault(pid, derive_propensities(tr, self.params))
        self._states = {
            pid: PersonState.from_dict(st) for pid, st in snap.persons.items()
        }
        self._rng = RngRegistry(base_seed=self._base_seed,
                                replicate_id=self._replicate_id)
        self._rng.restore_state(snap.rng)
        # restore the advance()->decide() hand-off cache verbatim: a
        # checkpoint between advance and decide (or a repeated decide) must
        # emit exactly what the uninterrupted policy would.
        self._due = {pid: list(reasons) for pid, reasons in snap.due.items()}


def dr_obs_end(batch: ObservationBatch, state: PersonState) -> int | None:
    """End time of the person's current DR event if published."""
    for p in batch.persons:
        if p.person_id == state.person_id and p.dr_event is not None:
            return p.dr_event.end_s
    return None
