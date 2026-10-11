"""ActionResolver skeleton for interface wiring (M5 owns the full version).

Stable, deterministic resolution of resident Decisions into effective
controls. Arrival order must never change the outcome: requests are first
deduplicated by request_id, then merged per household / building by a fixed
priority rule. See docs/handoff/03_SHARED_CONTRACT.md "冲突与失败".

Current scope (v0 skeleton):
- permission / capability validation -> rejected | unsupported
- request_id dedup -> duplicate
- per-household stable merge for room target (configurable rule:
  "priority_then_person_id" — person_id order is alphabetical, deterministic)
- building-level wcc offset requests -> BuildingControl when permitted
- value bounds clip -> clipped

Conflict rule version: ``resolver-rules-0.1``.
"""
from __future__ import annotations

from ..contracts import (
    ActionOutcome,
    ActionType,
    AppliedAction,
    BuildingControl,
    CONTRACT_VERSION,
    Decision,
    DecisionBatch,
    HouseholdControl,
    ObservationBatch,
    OutcomeStatus,
    ValidatedAction,
    ValidatedControls,
)

RESOLVER_VERSION = "0.1"
CONFLICT_RULE_VERSION = "resolver-rules-0.1"

# Lower number = wins when several persons in one household request a target.
_ACTION_PRIORITY: dict[ActionType, int] = {
    ActionType.WITHDRAW_DR: 0,
    ActionType.DECLINE_DR: 1,
    ActionType.ACCEPT_DR: 2,
    ActionType.REQUEST_LOCAL_SETPOINT: 3,
    ActionType.REQUEST_TERMINAL_OPENING: 4,
    ActionType.REQUEST_WCC_OFFSET: 5,
    ActionType.CHANGE_CLOTHING: 6,
    ActionType.OPEN_WINDOW: 7,
    ActionType.DEFER_APPLIANCE: 8,
    ActionType.HOLD: 9,
}

_SETPOINT_MIN_C = 5.0
_SETPOINT_MAX_C = 30.0


class ActionResolverSkeleton:
    """Deterministic resolver; satisfies contracts.ActionResolver protocol."""

    def __init__(self) -> None:
        self._seen_request_ids: set[str] = set()

    def resolve(
        self,
        decisions: DecisionBatch,
        snapshot: ObservationBatch,
        capabilities: dict | None = None,
        active_controls: dict | None = None,
    ) -> tuple[ValidatedControls, list[ActionOutcome]]:
        obs_by_person = {p.person_id: p for p in snapshot.persons}
        outcomes: list[ActionOutcome] = []

        # 1) reject decisions for already-committed ticks
        valid: list[Decision] = []
        for d in decisions.decisions:
            if d.effective_from_s is not None and d.effective_from_s < snapshot.elapsed_s:
                outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "stale_tick"))
            elif d.request_id in self._seen_request_ids:
                outcomes.append(self._outcome(d, OutcomeStatus.DUPLICATE, "duplicate_request_id"))
            else:
                valid.append(d)

        # 2) permission + capability validation
        allowed: list[Decision] = []
        for d in valid:
            obs = obs_by_person.get(d.person_id)
            if obs is None:
                outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "unknown_person"))
                continue
            if d.action_type not in obs.control_permissions:
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "no_permission",
                    permission_rule="person_permissions"))
                continue
            if d.action_type not in obs.control_capabilities:
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "unsupported_action",
                    permission_rule="device_capabilities"))
                continue
            allowed.append(d)

        # 3) stable per-household merge: sort by (priority, person_id, request_id)
        allowed.sort(key=lambda d: (
            d.household_id,
            _ACTION_PRIORITY.get(d.action_type, 99),
            d.person_id,
            d.request_id,
        ))
        household_controls: dict[str, HouseholdControl] = {}
        building_controls: dict[str, BuildingControl] = {}
        for d in allowed:
            clipped_from = None
            value = d.requested_value
            status = OutcomeStatus.ACCEPTED
            if d.action_type in (ActionType.REQUEST_LOCAL_SETPOINT,) and value is not None:
                clipped = min(max(value, _SETPOINT_MIN_C), _SETPOINT_MAX_C)
                if clipped != value:
                    clipped_from, value, status = value, clipped, OutcomeStatus.CLIPPED
            outcome = self._outcome(
                d, status, "authorized" if status == OutcomeStatus.ACCEPTED else "clipped_to_bounds",
                validated=ValidatedAction(
                    action_type=d.action_type, value=value, unit=d.unit,
                    clipped_from=clipped_from),
                applied=AppliedAction(
                    household_id=d.household_id, room_target_C=value,
                    effective_from_s=d.effective_from_s, valid_until_s=d.valid_until_s)
                if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT else None,
            )
            outcomes.append(outcome)
            self._seen_request_ids.add(d.request_id)

            hc = household_controls.setdefault(
                d.household_id, HouseholdControl(household_id=d.household_id))
            hc.source_request_ids.append(d.request_id)
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT and hc.room_target_C is None:
                hc.room_target_C = value  # first winner by stable order
            elif d.action_type == ActionType.REQUEST_WCC_OFFSET and d.requested_value is not None:
                obs = obs_by_person[d.person_id]
                bid = obs.building_id or d.household_id
                bc = building_controls.setdefault(
                    bid, BuildingControl(building_id=bid))
                bc.wcc_offset_K = d.requested_value
                bc.source_request_ids.append(d.request_id)

        controls = ValidatedControls(
            schema_version=CONTRACT_VERSION,
            run_id=decisions.run_id,
            tick_id=decisions.tick_id,
            elapsed_s=snapshot.elapsed_s,
            snapshot_id=decisions.snapshot_id,
            household_controls=list(household_controls.values()),
            building_controls=list(building_controls.values()),
            outcomes=outcomes,
        )
        return controls, outcomes

    def _outcome(
        self,
        d: Decision,
        status: OutcomeStatus,
        reason: str,
        validated: ValidatedAction | None = None,
        applied: AppliedAction | None = None,
        permission_rule: str | None = None,
    ) -> ActionOutcome:
        return ActionOutcome(
            request_id=d.request_id,
            status=status,
            reason_code=reason,
            requested_action=d,
            validated_action=validated,
            applied_action=applied,
            resolver_version=RESOLVER_VERSION,
            permission_rule=permission_rule,
            conflict_rule_version=CONFLICT_RULE_VERSION,
        )
