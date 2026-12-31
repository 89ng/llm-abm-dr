"""ScenarioConfig: a complete, self-describing offline run configuration."""
from __future__ import annotations

from pydantic import ConfigDict, Field

from .base import CONTRACT_VERSION, ContractModel
from .enums import ActionType, EquipmentMode, PolicyKind, ThermalModel


class SeedSpec(ContractModel):
    replicate_id: str = "r000"
    base_seed: int = 0
    channels: list[str] = Field(default_factory=list)


class TwoR2CParams(ContractModel):
    """Explicit 2R2C parameters (optional second model order).

        C_air  dT_air/dt  = H_out(T_out-T_air) + H_mass(T_mass-T_air) + Q_conv
        C_mass dT_mass/dt = H_out_mass(T_out-T_mass) + H_mass(T_air-T_mass) + Q_rad

    These are a compact comparison model: the two capacitances and the
    coupling are NOT identifiable from a single lumped capacitance, so all
    values must be supplied explicitly (archetype/sensitivity config) with a
    provenance label — never randomly invented per household.
    """

    model_config = ConfigDict(allow_inf_nan=False, revalidate_instances="always", str_strip_whitespace=True)

    c_air_J_K: float = Field(gt=0.0)
    c_mass_J_K: float = Field(gt=0.0)
    h_out_W_K: float = Field(ge=0.0)
    h_mass_W_K: float = Field(ge=0.0)
    h_out_mass_W_K: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    # Legacy parameters use the same fraction for both gains. ISO parameters
    # specify distinct fractions for internal and solar gains.
    gains_conv_fraction: float = Field(default=0.6, ge=0.0, le=1.0)
    solar_conv_fraction: float | None = Field(default=None, ge=0.0, le=1.0)
    # delivered heating/cooling acts on the air node (convective emitters)
    heat_conv_fraction: float = Field(default=1.0, ge=0.0, le=1.0)
    provenance: str = Field(min_length=1)


class ScenarioHousehold(ContractModel):
    household_id: str
    building_id: str | None = None
    building_group_verified: bool = False

    C_J_K: float
    UA_W_K: float
    initial_temperature_C: float = Field(allow_inf_nan=False)
    initial_mass_temperature_C: float | None = Field(default=None, allow_inf_nan=False)
    r2c2: TwoR2CParams | None = None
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
