"""BehaviorFrame: occupancy / activity / non-HVAC load for one interval.

Fields represent state or average power over [elapsed_s, elapsed_s + dt_s),
not integrated energy. See docs/handoff/03_SHARED_CONTRACT.md.
"""
from __future__ import annotations

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from .base import ContractModel, Envelope
from .enums import OccupancySemantics, SourceKind


class HouseholdBehavior(ContractModel):
    household_id: str
    building_id: str | None = None

    occupants_present: int | None = None
    occupants_sleeping: int | None = None
    household_occupied: bool | None = None
    household_sleeping: bool | None = None
    occupancy_semantics: OccupancySemantics | None = None

    non_hvac_electric_power_W: float | None = None
    non_hvac_sensible_gain_W: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    appliance_states: dict[str, float] | None = None
    authoritative_power: str | None = None  # "aggregate" | "appliance_states"

    activity_code: str | None = None
    activity_indicators: dict[str, bool] | None = None
    person_activity: dict[str, str] | None = None

    quality_flags: list[str] = Field(default_factory=list)
    mapping_provenance: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, serialize: SerializerFunctionWrapHandler):
        payload = serialize(self)
        if self.activity_indicators is None:
            payload.pop("activity_indicators", None)
        if self.non_hvac_sensible_gain_W is None:
            payload.pop("non_hvac_sensible_gain_W", None)
        return payload

    @model_validator(mode="after")
    def _occupancy_consistency(self) -> "HouseholdBehavior":
        if self.occupants_present is None:
            if self.household_occupied is None:
                raise ValueError(
                    "occupants_present is null: household_occupied boolean is required"
                )
            if self.occupancy_semantics != OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN:
                raise ValueError(
                    "occupants_present is null: occupancy_semantics must be "
                    "'household_presence_boolean'"
                )
        else:
            if self.occupants_sleeping is not None and (
                self.occupants_sleeping > self.occupants_present
            ):
                raise ValueError("occupants_sleeping cannot exceed occupants_present")
        if (
            self.non_hvac_electric_power_W is not None
            and self.appliance_states is not None
            and self.authoritative_power is None
        ):
            raise ValueError(
                "both aggregate power and appliance_states present: "
                "authoritative_power must declare which is authoritative"
            )
        return self


class BehaviorFrame(Envelope):
    dt_s: int = Field(gt=0)
    source_kind: SourceKind
    source_run_id: str | None = None
    households: list[HouseholdBehavior] = Field(default_factory=list)
