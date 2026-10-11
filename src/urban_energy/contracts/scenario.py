"""ScenarioConfig: a complete, self-describing offline run configuration."""
from __future__ import annotations

from pydantic import Field

from .base import CONTRACT_VERSION, ContractModel
from .enums import ActionType, EquipmentMode, PolicyKind, ThermalModel


class SeedSpec(ContractModel):
    replicate_id: str = "r000"
    base_seed: int = 0
    channels: list[str] = Field(default_factory=list)


class ScenarioHousehold(ContractModel):
    household_id: str
    building_id: str | None = None
    building_group_verified: bool = False

    C_J_K: float
    UA_W_K: float
    initial_temperature_C: float
    initial_target_C: float | None = None
    heating_capacity_W: float | None = None
    heating_source: str | None = None
    cop_model: str | None = None
    cop: float | None = None
    cooling_enabled: bool = False
    parameter_source: str | None = None


class ScenarioPerson(ContractModel):
    person_id: str
    household_id: str
    T_pref_C: float | None = None
    comfort_low_C: float | None = None
    comfort_high_C: float | None = None
    trait_source: str | None = None


class ScenarioWeather(ContractModel):
    outdoor_temperature_C: float | None = None
    solar_gain_W: float | None = None
    epw_path: str | None = None
    source: str | None = None


class ScenarioConfig(ContractModel):
    schema_version: str = CONTRACT_VERSION
    run_id: str
    mode: str = "offline"  # offline | live-smoke
    calendar_start: str | None = None
    calendar_timezone: str = "Europe/Zurich"
    id_namespace: str | None = None

    horizon_s: int = Field(gt=0)
    decision_check_s: int = Field(gt=0)
    physics_substep_s: int = Field(gt=0)

    thermal_model: ThermalModel = ThermalModel.RC_1R1C
    equipment_mode: EquipmentMode
    behavior_source: str
    resident_policy: PolicyKind

    seed_spec: SeedSpec = Field(default_factory=SeedSpec)
    permissions: dict[str, list[ActionType]] = Field(default_factory=dict)

    households: list[ScenarioHousehold] = Field(default_factory=list)
    persons: list[ScenarioPerson] = Field(default_factory=list)
    weather: ScenarioWeather = Field(default_factory=ScenarioWeather)

    note: str | None = None
