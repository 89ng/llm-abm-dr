"""FeedbackBatch: post-interval truth returned to policies (contract v0.1)."""
from __future__ import annotations

from pydantic import Field

from .base import ContractModel, Envelope
from .decisions import ActionOutcome
from .observation import (
    AppliedControl,
    ComfortReference,
    ComfortState,
    DRSpec,
    ObservationBatch,
    SimEvent,
)


class FeedbackPerson(ContractModel):
    person_id: str
    household_id: str
    indoor_temperature_C: float | None = None
    comfort_reference: ComfortReference | None = None
    comfort_state: ComfortState | None = None
    current_applied_control: AppliedControl | None = None
    dr_event: DRSpec | None = None


class FeedbackBatch(Envelope):
    snapshot_id: str | None = None
    action_outcomes: list[ActionOutcome] = Field(default_factory=list)
    persons: list[FeedbackPerson] = Field(default_factory=list)
    events: list[SimEvent] = Field(default_factory=list)
    observation: ObservationBatch | None = None
