"""Bridge between contract v0.1 types and the AS1 community agent chain.

The AS1 ``EnergyAgent`` stores comfort-related state as flat
``memory.status`` keys (see the ``m1-baseline-fixes`` vendor branch, which
adds ``thermal_sensation``, ``discomfort_duration_s``, ``comfort_*_C``,
``dr_event``, ``last_action_outcome``, ``control_permissions`` and
``pending_control_request``). This module maps those keys to and from the
contract types so the integrated coordinator can:

- write ``PersonObservation`` data into agent memory each checkpoint
  (:func:`observation_to_status_fields`);
- translate the agent's ``pending_control_request`` dict into a contract
  :class:`Decision` for the ActionResolver
  (:func:`pending_request_to_decision`).

``energy_satisfaction`` deliberately keeps its original meaning (fatigue /
the "tired" need) and is NOT part of this mapping.
"""
from __future__ import annotations

from typing import Any

from ...contracts import (
    CONTRACT_VERSION,
    ActionType,
    Decision,
    DecisionStatus,
    ObservationBatch,
    PersonObservation,
    PolicyKind,
)

# memory.status keys written by the bridge each checkpoint
STATUS_KEYS = (
    "indoor_temperature_C",
    "thermal_sensation",
    "discomfort_duration_s",
    "comfort_low_C",
    "comfort_high_C",
    "comfort_reference_source",
    "presence",
    "requested_setpoint_C",
    "current_applied_control",
    "control_permissions",
    "control_capabilities",
    "dr_event",
    "last_action_outcome",
    "pending_control_request",
)


def derive_sensation(p: PersonObservation) -> str:
    """Categorical sensation derived from the shared comfort state.

    Phase-1 observations carry exact temperature; the categorical label is
    derived here (and marked as derived) so the AS1 memory stores the same
    information the evaluator publishes.
    """
    cs = p.comfort_state
    if cs.cold_excess_K > 0:
        return "cold"
    if cs.hot_excess_K > 0:
        return "hot"
    return "neutral"


def observation_to_status_fields(p: PersonObservation) -> dict[str, Any]:
    """Flatten a PersonObservation into AS1 memory.status key/value pairs."""
    outcome = p.previous_action_outcome
    return {
        "indoor_temperature_C": p.indoor_temperature_C,
        "thermal_sensation": derive_sensation(p),
        "discomfort_duration_s": p.comfort_state.continuous_discomfort_s,
        "comfort_low_C": p.comfort_reference.low_C,
        "comfort_high_C": p.comfort_reference.high_C,
        "comfort_reference_source": p.comfort_reference.source,
        "presence": p.presence,
        "requested_setpoint_C": p.requested_setpoint_C,
        "current_applied_control": (
            p.current_applied_control.model_dump()
            if p.current_applied_control is not None
            else {}
        ),
        "control_permissions": [a.value for a in p.control_permissions],
        "control_capabilities": [a.value for a in p.control_capabilities],
        "dr_event": (
            p.dr_event.model_dump() if p.dr_event is not None else {}
        ),
        "last_action_outcome": (
            {
                "request_id": outcome.request_id,
                "status": outcome.status.value,
                "reason_code": outcome.reason_code,
            }
            if outcome is not None
            else {}
        ),
    }


def pending_request_to_decision(
    request: dict[str, Any],
    *,
    obs: ObservationBatch,
    person: PersonObservation,
    policy_kind: PolicyKind = PolicyKind.LLM,
) -> Decision:
    """Validate an AS1 ``pending_control_request`` into a contract Decision.

    Raises ``ValueError`` when the requested action is not in the ActionType
    enum or not covered by the person's ``control_permissions`` — the bridge
    never silently passes an unpermitted action to the resolver.
    """
    action_raw = request.get("action_type")
    try:
        action = ActionType(str(action_raw))
    except ValueError as e:
        raise ValueError(
            f"pending_control_request has invalid action_type {action_raw!r}"
        ) from e

    permitted = {a for a in person.control_permissions}
    if action != ActionType.HOLD and action not in permitted:
        raise ValueError(
            f"action {action.value!r} not permitted for person "
            f"{person.person_id!r} (permissions: "
            f"{sorted(a.value for a in permitted)})"
        )

    value = request.get("requested_value")
    unit = request.get("unit")
    return Decision(
        request_id=str(
            request.get("request_id")
            or f"{obs.run_id}:{person.person_id}:{obs.snapshot_id}"
        ),
        person_id=person.person_id,
        household_id=person.household_id,
        action_type=action,
        requested_value=float(value) if value is not None else None,
        unit=str(unit) if unit is not None else None,
        effective_from_s=obs.elapsed_s,
        valid_until_s=request.get("valid_until_s", obs.elapsed_s + 1800),
        reason_code=request.get("reason_code") or "as1_comfort_decision",
        note=(str(request.get("note"))[:240] or None)
        if request.get("note") is not None
        else None,
        policy_kind=policy_kind,
        decision_status=DecisionStatus.READY,
    )
