"""Shared fixtures: observation builders + a minimal closed-loop harness.

MiniEvaluator/MiniResolver/MiniLoop are *test-local* stand-ins that mirror the
contract semantics (ComfortEvaluator owns comfort integration; resolver owns
validation; physics owns temperature). They are NOT reimplementations of the
M2/M5 components — they only exist so the policy can be exercised end to end
before those land.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field

import pytest

from urban_energy.contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    AppliedAction,
    AppliedControl,
    ComfortReference,
    ComfortState,
    Decision,
    DecisionBatch,
    DecisionStatus,
    DRSpec,
    FeedbackBatch,
    FeedbackPerson,
    HouseholdControl,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
    ValidatedAction,
)
from urban_energy.behavior.survey_feedback.profiles import (
    PolicyTraits,
    ResidentTraits,
)
from urban_energy.parameters.behavior.survey_feedback import (
    SurveyFeedbackV0Params,
)

ALL_PERMS = [
    ActionType.REQUEST_LOCAL_SETPOINT,
    ActionType.ACCEPT_DR,
    ActionType.DECLINE_DR,
    ActionType.WITHDRAW_DR,
    ActionType.HOLD,
]
CAL = "2025-01-31T17:30:00+01:00"  # evening window


def make_traits(
    person_id: str = "p1",
    household_id: str = "h1",
    adjust_category: str | None = "always",
    dr_willingness_category: str | None = "always",
    dr_delta_class: str = "1_2",
    period_classes=None,
    T_pref_C: float = 20.0,
    comfort_low_C: float = 19.0,
    comfort_high_C: float = 22.0,
    **kw,
) -> ResidentTraits:
    """Build a SHARED trait record (D11): categories/facts only, no
    policy-private propensity numerics — those are set via set_prop()."""
    return ResidentTraits(
        person_id=person_id,
        household_id=household_id,
        T_pref_C=T_pref_C,
        comfort_low_C=comfort_low_C,
        comfort_high_C=comfort_high_C,
        comfort_source="synthetic_explicit",
        adjust_category=adjust_category,
        dr_willingness_category=dr_willingness_category,
        dr_delta_class=dr_delta_class,
        period_classes=period_classes
        or {w: "mostly" for w in ("morning", "afternoon", "evening", "night")},
        trait_source={"all": "synthetic"},
        **kw,
    )


def make_prop(person_id: str = "p1", **kw) -> PolicyTraits:
    """Policy-private propensity numerics (survey_feedback_v0 only)."""
    base = dict(
        adjust_propensity=1.0,
        dr_accept_propensity=1.0,
        dr_delta_interval_K=(1.0, 2.0),
        period_propensities={
            w: 1.0 for w in ("morning", "afternoon", "evening", "night")
        },
        habit_multiplier=1.0,
        label_lambda_multiplier=1.0,
    )
    base.update(kw)
    return PolicyTraits(person_id=person_id, **base)


def set_prop(policy, person_id: str = "p1", **kw) -> None:
    """Test-only: force the policy-private propensity record for person_id
    after reset(). Keeps the shared ResidentTraits record untouched — this is
    exactly the D11 split: fixtures pin numerics without rewriting facts."""
    policy._prop[person_id] = make_prop(person_id=person_id, **kw)


def make_person_obs(
    person_id: str = "p1",
    household_id: str = "h1",
    temperature: float = 18.0,
    low: float = 19.0,
    high: float = 22.0,
    cold: float | None = None,
    hot: float | None = None,
    discomfort_s: int = 0,
    degree_hours: float = 0.0,
    activity: str = "at_home",
    presence: bool = True,
    requested: float = 20.0,
    applied: float = 20.0,
    permissions=None,
    dr_event: DRSpec | None = None,
) -> PersonObservation:
    cold_excess = max(0.0, low - temperature) if cold is None else cold
    hot_excess = max(0.0, temperature - high) if hot is None else hot
    return PersonObservation(
        person_id=person_id,
        household_id=household_id,
        current_activity=activity,
        presence=presence,
        indoor_temperature_C=temperature,
        comfort_reference=ComfortReference(low_C=low, high_C=high, source="test"),
        comfort_state=ComfortState(
            cold_excess_K=cold_excess,
            hot_excess_K=hot_excess,
            continuous_discomfort_s=discomfort_s,
            occupied_degree_hours=degree_hours,
        ),
        requested_setpoint_C=requested,
        current_applied_control=AppliedControl(room_target_C=applied),
        control_capabilities=list(ALL_PERMS),
        control_permissions=list(permissions if permissions is not None else ALL_PERMS),
        dr_event=dr_event,
    )


def make_obs(
    persons,
    elapsed_s: int = 0,
    delta_s: int = 0,
    tick: int = 0,
    run_id: str = "test-run",
    calendar_time: str | None = CAL,
) -> ObservationBatch:
    return ObservationBatch(
        schema_version=CONTRACT_VERSION,
        run_id=run_id,
        tick_id=tick,
        elapsed_s=elapsed_s,
        snapshot_id=f"{run_id}:{tick}",
        observation_delta_s=delta_s,
        calendar_time=calendar_time,
        persons=list(persons),
    )


def make_feedback(
    outcomes,
    elapsed_s: int,
    persons_comfort: dict | None = None,
    run_id: str = "test-run",
    tick: int = 1,
) -> FeedbackBatch:
    persons = []
    for pid, data in (persons_comfort or {}).items():
        persons.append(FeedbackPerson(
            person_id=pid, household_id=data.get("household_id", "h1"),
            indoor_temperature_C=data.get("temperature"),
            comfort_state=ComfortState(
                cold_excess_K=data.get("cold", 0.0),
                hot_excess_K=data.get("hot", 0.0),
                continuous_discomfort_s=data.get("discomfort_s", 0),
                occupied_degree_hours=data.get("degree_hours", 0.0),
            ),
            current_applied_control=AppliedControl(
                room_target_C=data.get("applied")),
            dr_event=data.get("dr_event"),
        ))
    return FeedbackBatch(
        schema_version=CONTRACT_VERSION,
        run_id=run_id,
        tick_id=tick,
        elapsed_s=elapsed_s,
        snapshot_id=f"{run_id}:{tick}",
        action_outcomes=list(outcomes),
        persons=persons,
    )


def accept_outcome(decision: Decision, applied_C: float | None = None,
                   status: OutcomeStatus = OutcomeStatus.ACCEPTED,
                   reason: str = "ok") -> ActionOutcome:
    return ActionOutcome(
        request_id=decision.request_id,
        status=status,
        reason_code=reason,
        requested_action=decision,
        validated_action=ValidatedAction(
            action_type=decision.action_type,
            value=decision.requested_value, unit=decision.unit),
        applied_action=AppliedAction(
            household_id=decision.household_id,
            room_target_C=applied_C,
            effective_from_s=decision.effective_from_s,
        ) if applied_C is not None else None,
        resolver_version="test-resolver-0",
    )


def companion_outcome(
    event_id: str,
    applied_C: float,
    *,
    person_id: str = "p1",
    household_id: str = "h1",
    reason_code: str = "dr_participation",
    status: OutcomeStatus = OutcomeStatus.ACCEPTED,
    request_id: str | None = None,
) -> ActionOutcome:
    """Shared-DR-layer companion outcome (dr_participation / dr_revoke):
    a request_local_setpoint the DR session manager emits to apply or
    restore the reduction — never a policy decision — tagged with the
    bound dr_event_id."""
    req = Decision(
        request_id=request_id or f"dr-session:{event_id}:{applied_C}",
        person_id=person_id, household_id=household_id,
        action_type=ActionType.REQUEST_LOCAL_SETPOINT,
        requested_value=applied_C, unit="degC",
        reason_code=reason_code, dr_event_id=event_id,
        policy_kind=PolicyKind.MOCK,
        decision_status=DecisionStatus.READY,
    )
    return accept_outcome(
        req,
        applied_C=(applied_C if status in (
            OutcomeStatus.ACCEPTED, OutcomeStatus.CLIPPED) else None),
        status=status)


# --------------------------------------------------------------------------
# Minimal closed-loop harness (test-local stand-ins for M2 physics/evaluator
# and M5 resolver; contract semantics mirrored).
# --------------------------------------------------------------------------


class MiniEvaluator:
    """Sole integrator of comfort metrics inside the test loop."""

    def __init__(self, low: float, high: float) -> None:
        self.low = low
        self.high = high
        self.discomfort_s = 0
        self.degree_hours = 0.0

    def update(self, T: float, present: bool, dt_s: int) -> ComfortState:
        cold = max(0.0, self.low - T)
        hot = max(0.0, T - self.high)
        if present:
            self.degree_hours += (cold + hot) * dt_s / 3600.0
            self.discomfort_s = (
                self.discomfort_s + dt_s if (cold + hot) > 0 else 0
            )
        return ComfortState(
            cold_excess_K=cold, hot_excess_K=hot,
            continuous_discomfort_s=self.discomfort_s,
            occupied_degree_hours=self.degree_hours,
        )


class MiniResolver:
    """Permission check + device clamp; outcomes for every request.

    Doubles as the shared-DR-layer stand-in: a confirmed DR protocol
    action emits the companion request_local_setpoint outcome that
    physically applies/restores the reduction (the DRSessionManager role)
    — policies only ever emit the protocol decision itself."""

    def __init__(self, device_min: float = 10.0, device_max: float = 30.0) -> None:
        self.device_min = device_min
        self.device_max = device_max
        # frozen pre-event targets, keyed (person_id, dr_event_id)
        self._dr_baseline: dict[tuple[str, str], float] = {}

    def resolve(self, batch: DecisionBatch, obs: ObservationBatch):
        perms = {
            p.person_id: set(p.control_permissions) for p in obs.persons
        }
        caps = {
            p.person_id: set(p.control_capabilities) for p in obs.persons
        }
        outcomes: list[ActionOutcome] = []
        controls: dict[str, float] = {}
        for d in batch.decisions:
            allowed = (
                d.action_type in perms.get(d.person_id, set())
                and d.action_type in caps.get(d.person_id, set())
            )
            if not allowed:
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.REJECTED,
                    reason_code="no_permission", requested_action=d,
                    resolver_version="mini-0"))
                continue
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT:
                val = min(max(d.requested_value, self.device_min), self.device_max)
                clipped = abs(val - d.requested_value) > 1e-12
                controls[d.household_id] = val
                outcomes.append(ActionOutcome(
                    request_id=d.request_id,
                    status=(OutcomeStatus.CLIPPED if clipped
                            else OutcomeStatus.ACCEPTED),
                    reason_code="clipped_to_device_range" if clipped else "applied",
                    requested_action=d,
                    validated_action=ValidatedAction(
                        action_type=d.action_type, value=val, unit=d.unit,
                        clipped_from=d.requested_value if clipped else None),
                    applied_action=AppliedAction(
                        household_id=d.household_id, room_target_C=val,
                        effective_from_s=d.effective_from_s,
                        valid_until_s=d.valid_until_s),
                    resolver_version="mini-0"))
            else:
                outcomes.append(ActionOutcome(
                    request_id=d.request_id, status=OutcomeStatus.ACCEPTED,
                    reason_code="registered", requested_action=d,
                    validated_action=ValidatedAction(
                        action_type=d.action_type, value=d.requested_value,
                        unit=d.unit),
                    resolver_version="mini-0"))
                companion = self._dr_companion(d, obs, controls)
                if companion is not None:
                    comp_req, target = companion
                    controls[d.household_id] = target
                    outcomes.append(ActionOutcome(
                        request_id=comp_req.request_id,
                        status=OutcomeStatus.ACCEPTED,
                        reason_code="applied",
                        requested_action=comp_req,
                        validated_action=ValidatedAction(
                            action_type=comp_req.action_type, value=target,
                            unit="degC"),
                        applied_action=AppliedAction(
                            household_id=d.household_id,
                            room_target_C=target,
                            effective_from_s=d.effective_from_s,
                            valid_until_s=d.valid_until_s),
                        resolver_version="mini-0"))
        return controls, outcomes

    def _dr_companion(
        self, d: Decision, obs: ObservationBatch, controls: dict
    ) -> tuple[Decision, float] | None:
        """Companion setpoint the shared DR layer emits for a confirmed
        accept (dr_participation, applied at min(intent, offered)) or
        withdraw (dr_revoke, back to the frozen baseline)."""
        event_id = getattr(d, "dr_event_id", None)
        if event_id is None:
            return None
        person = next(
            (p for p in obs.persons if p.person_id == d.person_id), None)
        if d.action_type == ActionType.ACCEPT_DR:
            spec = person.dr_event if person is not None else None
            if spec is None or spec.event_id != event_id:
                return None
            delta = min(d.requested_value or 0.0,
                        spec.offered_delta_K or 0.0)
            direction = getattr(spec, "direction", None) or "heating"
            sign = -1.0 if direction == "heating" else 1.0
            current = controls.get(d.household_id)
            if current is None:
                current = person.requested_setpoint_C
            if current is None and person.current_applied_control is not None:
                current = person.current_applied_control.room_target_C
            if current is None:
                return None
            self._dr_baseline[(d.person_id, event_id)] = current
            target = current + sign * delta
            reason_code = "dr_participation"
        elif d.action_type == ActionType.WITHDRAW_DR:
            baseline = self._dr_baseline.pop((d.person_id, event_id), None)
            if baseline is None:
                return None
            target = baseline
            reason_code = "dr_revoke"
        else:
            return None
        return Decision(
            request_id=f"{d.request_id}:dr_companion",
            person_id=d.person_id, household_id=d.household_id,
            action_type=ActionType.REQUEST_LOCAL_SETPOINT,
            requested_value=target, unit="degC",
            effective_from_s=d.effective_from_s,
            valid_until_s=d.valid_until_s,
            reason_code=reason_code, dr_event_id=event_id,
            policy_kind=PolicyKind.MOCK,
            decision_status=DecisionStatus.READY,
        ), target


def _analytic_step(T: float, T_out: float, gains_W: float, heat_W: float,
                   UA: float, C: float, dt: float) -> float:
    a = UA / C
    b = (UA * T_out + gains_W + heat_W) / C
    T_inf = b / a
    return T_inf + (T - T_inf) * math.exp(-a * dt)


@dataclass
class LoopResult:
    trace: list[dict] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    outcomes: list[ActionOutcome] = field(default_factory=list)


def run_loop(
    policy,
    *,
    T0: float = 18.0,
    target0: float = 20.0,
    T_out: float = 0.0,
    gains_W: float = 300.0,
    UA: float = 100.0,
    C: float = 1.0e7,
    capacity_W: float = 5000.0,
    low: float = 19.0,
    high: float = 22.0,
    dt: int = 300,
    ticks: int = 24,
    person_id: str = "p1",
    household_id: str = "h1",
    permissions=None,
    dr_plan: dict[int, DRSpec | None] | None = None,
    calendar_time: str | None = CAL,
    activity: str = "at_home",
) -> LoopResult:
    """Deterministic closed loop: advance -> decide -> resolve -> 1R1C ->
    evaluate -> feedback. One household/person."""
    ev = MiniEvaluator(low, high)
    resolver = MiniResolver()
    T = T0
    applied = target0
    res = LoopResult()
    cs = ev.update(T, True, 0)
    for k in range(ticks):
        elapsed = k * dt
        dr = (dr_plan or {}).get(k, None)
        obs = make_obs(
            [make_person_obs(
                person_id=person_id, household_id=household_id,
                temperature=T, low=low, high=high,
                cold=cs.cold_excess_K, hot=cs.hot_excess_K,
                discomfort_s=cs.continuous_discomfort_s,
                degree_hours=cs.occupied_degree_hours,
                activity=activity, requested=applied, applied=applied,
                permissions=permissions, dr_event=dr)],
            elapsed_s=elapsed, delta_s=0 if k == 0 else dt, tick=k,
            calendar_time=calendar_time,
        )
        schedule = policy.advance(obs)
        dbatch = asyncio.run(policy.decide(obs))
        controls, outcomes = resolver.resolve(dbatch, obs)
        if household_id in controls:
            applied = controls[household_id]
        # physics: constant heat to reach target, capped (ideal tracking)
        a = UA / C
        decay = math.exp(-a * dt)
        T_inf_req = (applied - T * decay) / (1.0 - decay)
        heat = max(0.0, min(T_inf_req * UA - UA * T_out - gains_W, capacity_W))
        T_end = _analytic_step(T, T_out, gains_W, heat, UA, C, dt)
        cs = ev.update(T_end, True, dt)
        fb = make_feedback(
            outcomes, elapsed_s=elapsed + dt,
            persons_comfort={person_id: {
                "household_id": household_id, "temperature": T_end,
                "cold": cs.cold_excess_K, "hot": cs.hot_excess_K,
                "discomfort_s": cs.continuous_discomfort_s,
                "degree_hours": cs.occupied_degree_hours,
                "applied": applied,
                "dr_event": dr,
            }},
            tick=k + 1,
        )
        policy.ingest_feedback(fb)
        res.trace.append({
            "tick": k, "elapsed_s": elapsed,
            "decisions": [d.model_dump(mode="json") for d in dbatch.decisions],
            "applied_target_C": applied,
            "T_start_C": T, "T_end_C": T_end,
            "cold_excess_K": cs.cold_excess_K,
            "discomfort_s": cs.continuous_discomfort_s,
            "due": list(schedule.due_person_ids),
        })
        res.decisions.extend(dbatch.decisions)
        res.outcomes.extend(outcomes)
        T = T_end
    return res
