"""StepResult and the authoritative next_state (contract v0.1)."""
from __future__ import annotations

from pydantic import ConfigDict, Field, field_validator

from .base import CONTRACT_VERSION, ContractModel, Envelope
from .decisions import ActionOutcome
from .enums import CarrierKind, EquipmentMode


class CarrierEnergy(ContractModel):
    electricity: float = 0.0
    gas: float = 0.0
    oil: float = 0.0
    district: float = 0.0
    biomass: float = 0.0
    other: float = 0.0
    unknown: float = 0.0

    def by_carrier(self) -> dict[CarrierKind, float]:
        return {c: getattr(self, c.value) for c in CarrierKind}

    def total_kWh(self) -> float:
        return sum(self.by_carrier().values())


class HouseholdStepResult(ContractModel):
    model_config = ConfigDict(extra="allow")

    household_id: str
    temperature_start_C: float
    temperature_end_C: float
    heating_delivered_W_avg: float = 0.0
    cooling_removed_W_avg: float = 0.0
    internal_and_solar_gain_W_avg: float | None = None
    envelope_heat_W_avg: float | None = None
    thermal_delivered_kWh: float = 0.0
    hvac_final_energy_kWh: CarrierEnergy = Field(default_factory=CarrierEnergy)
    non_hvac_electricity_kWh: float = 0.0
    storage_change_J: float | None = None
    energy_balance_residual_J: float | None = None
    capacity_limited: bool = False
    unmet_target_K_end: float | None = None
    quality_flags: list[str] = Field(default_factory=list)


class HouseholdNextState(ContractModel):
    model_config = ConfigDict(extra="allow")

    T_air_C: float
    T_mass_C: float | None = None
    equipment_mode: EquipmentMode | None = None
    terminal_latch: bool | None = None
    room_target_C: float | None = None


class BuildingNextState(ContractModel):
    model_config = ConfigDict(extra="allow")

    heating_capacity_W: float | None = None


class NextState(ContractModel):
    """Complete authoritative state handed to the next interval."""

    model_config = ConfigDict(extra="allow")

    schema_version: str = CONTRACT_VERSION
    elapsed_s: int
    households: dict[str, HouseholdNextState] = Field(default_factory=dict)
    buildings: dict[str, BuildingNextState] = Field(default_factory=dict)
    cumulative_thermal_delivered_kWh: float | None = None

    @field_validator("schema_version")
    @classmethod
    def _check_version(cls, v: str) -> str:
        if v != CONTRACT_VERSION:
            raise ValueError(f"unsupported schema_version {v!r}")
        return v


class StepResult(Envelope):
    dt_s: int = Field(gt=0)
    interval_end_s: int
    households: list[HouseholdStepResult] = Field(default_factory=list)
    action_outcomes: list[ActionOutcome] = Field(default_factory=list)
    next_state: NextState
    weather_provenance: str | None = None
    fixture_calculation: str | None = None
