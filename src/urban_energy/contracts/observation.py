"""ObservationBatch: what policies may see at a decision checkpoint.

Phase 1 uses observation_mode=exact_temperature for both policy families.
sensation_only (future) must strip exact temperature and back-computable
numeric fields from the policy payload while the shared evaluator keeps the
full metrics. See docs/handoff/03_SHARED_CONTRACT.md.
"""
from __future__ import annotations

from pydantic import ConfigDict, Field, model_validator

from .base import ContractModel, Envelope
from .decisions import ActionOutcome
from .enums import ActionType, ObservationMode


class SimEvent(ContractModel):
    event_id: str
    event_type: str
    effective_sim_s: int
    person_id: str | None = None
    payload: dict | None = None


class ComfortReference(ContractModel):
    """Personal comfort band; fixed reference independent of the DR target."""

    low_C: float
    high_C: float
    source: str | None = None


class ComfortState(ContractModel):
    """Owned and integrated solely by ComfortEvaluator; policies hold a
    read-only copy."""

    cold_excess_K: float = 0.0
    hot_excess_K: float = 0.0
    continuous_discomfort_s: int = 0
    occupied_degree_hours: float = 0.0
    occupied_cold_degree_hours: float | None = None
    occupied_hot_degree_hours: float | None = None
    uncomfortable_occupied_s: int | None = None


class AppliedControl(ContractModel):
    """Current effective equipment control as observed by the resident.
    Mode-specific keys allowed."""

    model_config = ConfigDict(extra="allow")

    room_target_C: float | None = None
    terminal_opening: float | None = None
    wcc_offset_K: float | None = None


class DRSpec(ContractModel):
    """A published demand-response event relevant to a person/household."""

    model_config = ConfigDict(extra="allow")

    event_id: str
    start_s: int | None = None
    end_s: int | None = None
    offered_delta_K: float | None = None  # non-negative magnitude (D12)
    direction: str | None = None  # "heating" lowers target, "cooling" raises
    target_setpoint_C: float | None = None
    # per-person AUTHORITATIVE participation state projected by the shared
    # DR session layer: offered | accepted | declined | withdrawn | expired
    status: str | None = None
    reward: dict | None = None
    exit_conditions: dict | None = None
    allowed_forecast: dict | None = None
    # confirmation/execution fields (set by the shared DR layer once the
    # protocol decision is confirmed — never by intent alone)
    confirmed_delta_K: float | None = None
    confirmed_target_setpoint_C: float | None = None
    control_state: str | None = None  # pending|applied|failed:*|skipped:*|no_control


class PersonObservation(ContractModel):
    person_id: str
    household_id: str
    building_id: str | None = None
    current_activity: str | None = None
    presence: bool | None = None

    observation_mode: ObservationMode = ObservationMode.EXACT_TEMPERATURE
    indoor_temperature_C: float | None = None
    sensation: str | None = None  # categorical payload for sensation_only mode

    comfort_reference: ComfortReference
    comfort_state: ComfortState

    requested_setpoint_C: float | None = None
    current_applied_control: AppliedControl | None = None
    previous_action_outcome: ActionOutcome | None = None
    previous_action_outcomes: list[ActionOutcome] = Field(default_factory=list)
    local_heating_authority: bool = True

    control_capabilities: list[ActionType] = Field(default_factory=list)
    control_permissions: list[ActionType] = Field(default_factory=list)

    dr_event: DRSpec | None = None

    @model_validator(mode="after")
    def _mode_payload(self) -> "PersonObservation":
        if self.observation_mode == ObservationMode.EXACT_TEMPERATURE:
            if self.indoor_temperature_C is None:
                raise ValueError(
                    "exact_temperature mode requires indoor_temperature_C"
                )
        else:
            # sensation_only must not leak exact temperature or exact metrics
            if self.indoor_temperature_C is not None:
                raise ValueError(
                    "sensation_only payload must not contain indoor_temperature_C"
                )
            if self.sensation is None:
                raise ValueError("sensation_only mode requires a sensation field")
        return self


class ObservationBatch(Envelope):
    snapshot_id: str
    previous_snapshot_id: str | None = None
    observation_delta_s: int = Field(ge=0)
    calendar_time: str | None = None
    events: list[SimEvent] = Field(default_factory=list)
    persons: list[PersonObservation] = Field(default_factory=list)
