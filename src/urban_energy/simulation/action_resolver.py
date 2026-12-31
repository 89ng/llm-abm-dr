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

import math

from ..contracts.feasibility import DEVICE_UNITS, feasible_actions

from ..contracts import (
    ActionOutcome,
    ActionType,
    AppliedAction,
    BuildingControl,
    CONTRACT_VERSION,
    Decision,
    DecisionBatch,
    DecisionStatus,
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


def batch_matches_snapshot(
        decisions: DecisionBatch, snapshot: ObservationBatch) -> bool:
    """Single shared batch-admission rule (DR-R2-01): the batch envelope
    must match the frozen observation on ALL identity fields — runner,
    DR session manager and resolver all use this one check so no path
    can admit a batch that another rejected."""
    return (
        decisions.run_id == snapshot.run_id
        and decisions.tick_id == snapshot.tick_id
        and decisions.snapshot_id == snapshot.snapshot_id
        and decisions.elapsed_s == snapshot.elapsed_s)


class ActionResolverSkeleton:
    """Deterministic resolver; satisfies contracts.ActionResolver protocol."""

    # dedup memory bound: keep the newest ids only (FIFO eviction)
    _SEEN_MAX = 8192

    def __init__(self) -> None:
        self._seen_request_ids: set[str] = set()
        self._seen_order: list[str] = []  # insertion order for FIFO eviction

    def snapshot(self) -> dict:
        """Checkpointable dedup state (spec: the action dedup table is part
        of the atomic checkpoint). Sorted for deterministic serialization."""
        return {"seen_request_ids": sorted(self._seen_request_ids)}

    def restore(self, state: dict) -> None:
        self._seen_request_ids = set(state.get("seen_request_ids") or [])
        self._seen_order = sorted(self._seen_request_ids)

    def _mark_seen(self, request_id: str) -> None:
        self._seen_request_ids.add(request_id)
        self._seen_order.append(request_id)
        if len(self._seen_order) > self._SEEN_MAX:
            evict = self._seen_order[: len(self._seen_order) - self._SEEN_MAX]
            self._seen_order = self._seen_order[len(evict):]
            self._seen_request_ids.difference_update(evict)

    def resolve(
        self,
        decisions: DecisionBatch,
        snapshot: ObservationBatch,
        capabilities: dict | None = None,
        active_controls: dict | None = None,
    ) -> tuple[ValidatedControls, list[ActionOutcome]]:
        obs_by_person = {p.person_id: p for p in snapshot.persons}
        outcomes: list[ActionOutcome] = []

        # 0) snapshot/version validation (spec step 4): a decision batch that
        # does not match the frozen snapshot is never applied. The envelope
        # schema_version is enforced by pydantic at construction; run/tick/
        # snapshot/elapsed alignment is the shared batch_matches_snapshot
        # rule — identical to the DR protocol layer's admission check.
        if not batch_matches_snapshot(decisions, snapshot):
            for d in decisions.decisions:
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "snapshot_mismatch"))
            return self._controls(decisions, snapshot, outcomes, [], [])

        # 1) decision status, staleness, dedup
        valid: list[Decision] = []
        for d in decisions.decisions:
            if d.decision_status is not None and \
                    d.decision_status != DecisionStatus.READY:
                # DEFERRED/etc is never applied and does not consume the id,
                # so a later retry can still succeed.
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "decision_not_ready"))
            elif d.effective_from_s is not None and d.effective_from_s < snapshot.elapsed_s:
                outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "stale_tick"))
            elif d.effective_from_s is not None and d.effective_from_s > snapshot.elapsed_s:
                # future-dated requests are never silently re-dated to now
                # (DR-R2-02); the id is not consumed so a submission at its
                # due tick is still legal
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "not_yet_effective"))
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
            if obs.household_id != d.household_id:
                outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "household_mismatch"))
                continue
            if d.valid_until_s is not None and d.valid_until_s <= snapshot.elapsed_s:
                outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "expired_request"))
                continue
            if d.action_type != ActionType.HOLD and d.action_type not in obs.control_permissions:
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "no_permission",
                    permission_rule="person_permissions"))
                continue
            if d.action_type not in feasible_actions(obs) or (
                d.action_type != ActionType.HOLD and d.action_type not in DEVICE_UNITS
            ):
                outcomes.append(self._outcome(
                    d, OutcomeStatus.REJECTED, "unsupported_action",
                    permission_rule="device_capabilities"))
                continue
            if d.action_type in DEVICE_UNITS:
                if d.requested_value is None or not math.isfinite(d.requested_value):
                    outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "invalid_value"))
                    continue
                if d.unit != DEVICE_UNITS[d.action_type]:
                    outcomes.append(self._outcome(d, OutcomeStatus.REJECTED, "invalid_unit"))
                    continue
            allowed.append(d)

        # 3) stable per-household merge: sort by (priority, person_id, request_id)
        allowed.sort(key=lambda d: (
            d.household_id,
            _ACTION_PRIORITY.get(d.action_type, 99),
            d.person_id,
            d.request_id,
        ))
        # Arbitration BEFORE outcomes (DR-02): exactly one setpoint winner
        # per household. Losers are reported conflict_lost WITHOUT an
        # applied_action — "accepted for evaluation" is not "executed";
        # feedback must mirror what physics actually applied.
        winner_rid: dict[str, str] = {}
        for d in allowed:
            if (d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                    and d.household_id not in winner_rid):
                winner_rid[d.household_id] = d.request_id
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
            won = (
                d.action_type != ActionType.REQUEST_LOCAL_SETPOINT
                or winner_rid.get(d.household_id) == d.request_id)
            if d.action_type == ActionType.REQUEST_LOCAL_SETPOINT and not won:
                outcome = self._outcome(
                    d, OutcomeStatus.REJECTED, "conflict_lost",
                    validated=ValidatedAction(
                        action_type=d.action_type, value=value, unit=d.unit,
                        clipped_from=clipped_from),
                    permission_rule="household_merge",
                )
            else:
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
            self._mark_seen(d.request_id)

            hc = household_controls.setdefault(
                d.household_id, HouseholdControl(household_id=d.household_id))
            hc.source_request_ids.append(d.request_id)
            if (d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
                    and won and hc.room_target_C is None):
                hc.room_target_C = value  # first winner by stable order
            elif d.action_type == ActionType.REQUEST_TERMINAL_OPENING:
                hc.terminal_opening = value
            elif d.action_type == ActionType.REQUEST_WCC_OFFSET and d.requested_value is not None:
                obs = obs_by_person[d.person_id]
                bid = obs.building_id or d.household_id
                bc = building_controls.setdefault(
                    bid, BuildingControl(building_id=bid))
                bc.wcc_offset_K = d.requested_value
                bc.source_request_ids.append(d.request_id)

        return self._controls(
            decisions, snapshot, outcomes,
            list(household_controls.values()),
            list(building_controls.values()))

    def _controls(
        self,
        decisions: DecisionBatch,
        snapshot: ObservationBatch,
        outcomes: list[ActionOutcome],
        household_controls: list[HouseholdControl],
        building_controls: list[BuildingControl],
    ) -> tuple[ValidatedControls, list[ActionOutcome]]:
        controls = ValidatedControls(
            schema_version=CONTRACT_VERSION,
            # the control package always carries the frozen coordinator
            # identity, never a (possibly foreign) resident batch's
            run_id=snapshot.run_id,
            tick_id=snapshot.tick_id,
            elapsed_s=snapshot.elapsed_s,
            snapshot_id=snapshot.snapshot_id,
            household_controls=household_controls,
            building_controls=building_controls,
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
