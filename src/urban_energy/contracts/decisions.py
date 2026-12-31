"""DecisionBatch, ActionOutcome and ValidatedControls (contract v0.1).

Policies may never write room temperature, thermal power, COP or the comfort
band directly; they only emit Decisions which the ActionResolver validates.
"""
from __future__ import annotations

from pydantic import ConfigDict, Field

from .base import ContractModel, Envelope
from .enums import ActionType, DecisionStatus, OutcomeStatus, PolicyKind


class Decision(ContractModel):
    request_id: str  # stable across retries of the same logical decision
    person_id: str
    household_id: str
    action_type: ActionType
    requested_value: float | None = None
    unit: str | None = None  # e.g. "degC", "K", "fraction"
    effective_from_s: int | None = None
    valid_until_s: int | None = None
    reason_code: str | None = None
    note: str | None = None  # optional short human-readable explanation
    policy_kind: PolicyKind
    decision_status: DecisionStatus
    # explicit machine binding of the decision to a DR event; protocol
    # decisions (accept/decline/withdraw) and DR companion controls set it.
    # Event identity is never inferred from free-form notes (M6 DR repair).
    dr_event_id: str | None = None


class DecisionBatch(Envelope):
    snapshot_id: str
    decisions: list[Decision] = Field(default_factory=list)


class ValidatedAction(ContractModel):
    action_type: ActionType
    value: float | None = None
    unit: str | None = None
    clipped_from: float | None = None


class AppliedAction(ContractModel):
    """The control actually applied to the equipment layer.

    Additional mode-specific keys are allowed (e.g. terminal_opening,
    wcc_offset_K, supply_temperature_offset_C)."""

    model_config = ConfigDict(extra="allow")

    household_id: str | None = None
    building_id: str | None = None
    room_target_C: float | None = None
    effective_from_s: int | None = None
    valid_until_s: int | None = None


class ActionOutcome(ContractModel):
    """Result of resolving one Decision. Rejections are also fed back so the
    policy never assumes an unexecuted request took effect."""

    request_id: str
    status: OutcomeStatus
    reason_code: str | None = None
    requested_action: Decision
    validated_action: ValidatedAction | None = None
    applied_action: AppliedAction | None = None
    resolver_version: str | None = None
    permission_rule: str | None = None
    conflict_rule_version: str | None = None


class HouseholdControl(ContractModel):
    """Effective control applied to one household over an interval."""

    model_config = ConfigDict(extra="allow")

    household_id: str
    room_target_C: float | None = None
    terminal_opening: float | None = None
    wcc_offset_K: float | None = None
    source_request_ids: list[str] = Field(default_factory=list)


class BuildingControl(ContractModel):
    model_config = ConfigDict(extra="allow")

    building_id: str
    wcc_offset_K: float | None = None
    supply_temperature_offset_C: float | None = None
    source_request_ids: list[str] = Field(default_factory=list)


class ValidatedControls(Envelope):
    """Output of ActionResolver.resolve; input to ThermalBackend.step."""

    snapshot_id: str
    household_controls: list[HouseholdControl] = Field(default_factory=list)
    building_controls: list[BuildingControl] = Field(default_factory=list)
    # Coordinator-only equipment intervention, never a resident control.
    compressor_locks: list[str] = Field(default_factory=list)
    outcomes: list[ActionOutcome] = Field(default_factory=list)


class DecisionSchedule(ContractModel):
    """Result of the cheap ResidentPolicy.advance (no LLM)."""

    due_person_ids: list[str] = Field(default_factory=list)
    next_due_s: int | None = None
    reason_codes: dict[str, list[str]] = Field(default_factory=dict)
