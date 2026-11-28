"""Thermal parameter models (M2).

Every parameter carries an explicit provenance string. SI units inside the
framework: J/K, W/K, W, kg/s, degC, K. Wh/K from upstream data is converted at
the mapping boundary (x3600), never inside the solver.

See docs/handoff/04_THERMAL_CONTROLS.md.
"""
from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from ...contracts.base import ContractModel
from ...contracts.enums import ActionType, CarrierKind, EquipmentMode, ThermalModel

C_WATER_J_KG_K = 4186.0  # declared constant, not fitted


class TerminalLatchRule(str, Enum):
    """Two-state terminal: state update rule when the room target changes.

    reevaluate      - the latch is re-judged against the new band at the first
                      substep after the target change;
    reset_to_open   - latch forced open on target change, then normal rules;
    reset_to_closed - latch forced closed on target change, then normal rules;
    hold            - latch kept, no immediate re-evaluation (equivalent to
                      reevaluate for a symmetric deadband but kept as an
                      explicit, separately named option for experiment
                      bookkeeping).
    """

    REEVALUATE = "reevaluate"
    RESET_TO_OPEN = "reset_to_open"
    RESET_TO_CLOSED = "reset_to_closed"
    HOLD = "hold"


class EmitterParams(ContractModel):
    """Quasi-static energy-conserving emitter model (v1).

    H_eff = m_dot*c*(1 - exp(-UA_emitter/(m_dot*c)))
    Q     = max(0, H_eff*(T_supply - T_room)),  Q = 0 at zero flow.
    """

    ua_emitter_W_K: float = Field(ge=0.0)
    max_flow_kg_s: float = Field(ge=0.0)
    # opening u -> mass flow. "linear": m = u*max_flow. Opening fraction is NOT
    # heat power fraction (emitter effectiveness makes it non-linear).
    flow_curve: Literal["linear"] = "linear"
    fixed_opening: float = Field(default=1.0, ge=0.0, le=1.0)
    # opening fraction used while a hysteresis latch is open
    hysteresis_open_opening: float = Field(default=1.0, ge=0.0, le=1.0)
    provenance: str | None = None

    def flow_for_opening(self, u: float) -> float:
        u = min(1.0, max(0.0, u))
        return u * self.max_flow_kg_s


class WccParams(ContractModel):
    """Weather-compensated supply-temperature curve.

    T_supply = clip(T_supply_ref + slope*(T_out_ref - T_out) + offset, min, max)
    The curve maps outdoor temperature to supply temperature; it is NOT an
    energy signature and NOT a direct Q = f(T_out) relation.
    """

    t_supply_ref_C: float
    t_out_ref_C: float
    slope: float = Field(default=1.0)  # K of supply per K of outdoor depression
    t_supply_min_C: float = -273.15
    t_supply_max_C: float = 100.0
    # heating disabled when outdoor temperature >= cutoff (None: always on)
    outdoor_cutoff_C: float | None = None
    provenance: str | None = None

    def supply_temperature_C(
        self, t_out_C: float, accepted_offset_K: float = 0.0
    ) -> float:
        t = self.t_supply_ref_C + self.slope * (self.t_out_ref_C - t_out_C)
        t += accepted_offset_K
        return min(self.t_supply_max_C, max(self.t_supply_min_C, t))

    def heating_active(self, t_out_C: float) -> bool:
        return self.outdoor_cutoff_C is None or t_out_C < self.outdoor_cutoff_C


class TerminalParams(ContractModel):
    """Terminal regulation parameters shared by the WCC terminal modes."""

    # proportional terminal: u = clip((T_close - T_proxy)/proportional_band_K, 0, 1)
    proportional_band_K: float = Field(default=2.0, gt=0.0)
    # T_close = room_target + close_offset_K: u=0 at/above T_close, u=1 below
    # T_close - proportional_band_K.
    close_offset_K: float = 0.0
    # proportional terminal room-feedback strength:
    #   T_eff = feedback_reference_C + room_feedback_alpha*(T_proxy - feedback_reference_C)
    #   u = clip((T_close - T_eff)/proportional_band_K, 0, 1)
    # alpha=1 preserves the original T_proxy path exactly; alpha=0 removes the
    # room-temperature contribution while the manual target keeps full effect.
    # T_eff is used ONLY for the valve response; emitter heat keeps real T_air.
    room_feedback_alpha: float = Field(
        default=1.0, ge=0.0, le=1.0, allow_inf_nan=False
    )
    # fixed device parameter anchoring the feedback law; never re-assigned per
    # step, DR target, comfort band or current room temperature.
    feedback_reference_C: float = Field(default=20.0, allow_inf_nan=False)
    # hysteresis terminal: deadband is +/- half_band_K around the target.
    # half_band_K and the total band are deliberately different names.
    half_band_K: float = Field(default=0.5, gt=0.0)
    on_target_change: TerminalLatchRule = TerminalLatchRule.REEVALUATE
    # temperature proxy used by the terminals; v1 only supports room air as an
    # explicitly declared equivalent assumption (not a measured valve-head
    # temperature).
    t_proxy: Literal["room_air"] = "room_air"
    # whether a request_terminal_opening decision may physically override the
    # terminal opening (manual valve override). When False the capability is
    # not exposed and such controls are ignored + flagged.
    manual_terminal_override: bool = False
    provenance: str | None = None


class CarrierComponent(ContractModel):
    """One final-energy conversion path for delivered heat.

    share: fraction of thermal demand served by this carrier (sums to 1 over a
    household's components). cop/efficiency convert delivered heat to final
    energy; "constant" uses cop, "linear_t_out" uses cop = a + b*T_out clipped
    to [cop_min, cop_max] with declared validity range. "carnot_supply"
    uses outdoor and supply temperatures with a calibrated Carnot efficiency.
    """

    carrier: CarrierKind
    share: float = Field(default=1.0, ge=0.0, le=1.0)
    cop_model: Literal["constant", "linear_t_out", "carnot_supply"] = "constant"
    cop: float = Field(default=1.0, gt=0.0)
    cop_a: float | None = None
    cop_b: float | None = None
    cop_min: float | None = None
    cop_max: float | None = None
    efficiency: float = Field(default=1.0, gt=0.0)
    provenance: str | None = None

    def cop_at(self, t_out_C: float, t_supply_C: float | None = None) -> float:
        if self.cop_model == "carnot_supply":
            # Ideal equipment without a declared supply curve uses the
            # calibration supply of 45°C. WCC passes its actual supply.
            supply = 45.0 if t_supply_C is None else t_supply_C
            efficiency = 3.0 * 43.0 / 318.15
            lift_K = supply - t_out_C
            if lift_K <= 0.0:
                return 5.5
            return min(5.5, max(1.8, efficiency * (supply + 273.15) / lift_K))
        if self.cop_model == "linear_t_out":
            if self.cop_a is None or self.cop_b is None:
                raise ValueError("linear_t_out cop requires cop_a and cop_b")
            c = self.cop_a + self.cop_b * t_out_C
            if self.cop_min is not None:
                c = max(self.cop_min, c)
            if self.cop_max is not None:
                c = min(self.cop_max, c)
            return c
        return self.cop

    def final_energy_for_heat_kWh(
        self, heat_kWh: float, t_out_C: float, t_supply_C: float | None = None
    ) -> float:
        """Final (purchased) energy for a delivered-heat amount."""
        if self.carrier == CarrierKind.ELECTRICITY:
            return heat_kWh / self.cop_at(t_out_C, t_supply_C)
        if self.carrier in (CarrierKind.GAS, CarrierKind.OIL, CarrierKind.BIOMASS):
            return heat_kWh / self.efficiency
        # district / other / unknown: declared factor, not an implied electric
        # resistance fallback. unknown stays out of "grid savings" numbers.
        return heat_kWh / self.efficiency


class TwoR2CParams(ContractModel):
    """Explicit 2R2C parameters (optional second model order).

        C_air  dT_air/dt  = H_out(T_out-T_air) + H_mass(T_mass-T_air) + Q_conv
        C_mass dT_mass/dt = H_out_mass(T_out-T_mass) + H_mass(T_air-T_mass) + Q_rad

    These are a compact comparison model: the two capacitances and the
    coupling are NOT identifiable from a single lumped capacitance, so all
    values must be supplied explicitly (archetype/sensitivity config) with a
    provenance label — never randomly invented per household.
    """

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
    provenance: str


class HouseholdThermalParams(ContractModel):
    """Physics + equipment parameters for one household (SI units)."""

    household_id: str
    building_id: str | None = None

    equipment_mode: EquipmentMode
    c_J_K: float = Field(gt=0.0)
    ua_W_K: float = Field(ge=0.0)
    # explicit 2R2C parameters; required iff the run's thermal_model is rc_2r2c
    r2c2: TwoR2CParams | None = None
    area_m2: float | None = Field(default=None, gt=0.0)
    # solar aperture factor. Semantics declared in the run manifest: when set,
    # Q_solar = weather.solar_gain_W * factor; when None, solar_gain_W is taken
    # as the household's solar gain directly.
    solar_aperture_factor: float | None = None

    # household-level heating capacity (allocated share). None means "no
    # household-level cap declared" and is flagged, not silently infinite in
    # the accounting sense.
    heating_capacity_W: float | None = None
    heating_capacity_source: str | None = None

    cooling_enabled: bool = False
    cooling_capacity_W: float | None = None
    cooling_cop: float = Field(default=3.0, gt=0.0)

    carriers: list[CarrierComponent] = Field(min_length=1)
    emitter: EmitterParams | None = None
    wcc: WccParams | None = None
    terminal: TerminalParams = Field(default_factory=TerminalParams)

    # whether this household's local target input has a physical effect in the
    # current equipment mode (fixed terminal without manual override: no).
    local_setpoint_effective: bool = True

    parameter_source: str
    provenance: dict[str, str] = Field(default_factory=dict)
    quality_flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_mode_requirements(self) -> "HouseholdThermalParams":
        if self.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING:
            if self.emitter is None:
                raise ValueError(
                    f"{self.household_id}: WCC terminal modes require emitter params"
                )
        # wcc may be None here when a building-level default exists; the
        # backend resolves it via ThermalParameterSet.wcc_for and rejects the
        # parameter set at reset if no curve is defined anywhere.
        total = sum(c.share for c in self.carriers)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"{self.household_id}: carrier shares sum to {total}, expected 1.0"
            )
        return self


class BuildingThermalParams(ContractModel):
    """Building-level shared equipment / heat source parameters."""

    building_id: str
    # shared heat-source capacity. Coupling is only active when
    # shared_heating_enabled is True (verified group or declared fictional
    # fixture); duplicate EGID alone does not enable it.
    heating_capacity_W: float | None = None
    heating_capacity_source: str | None = None
    shared_heating_enabled: bool = False
    wcc: WccParams | None = None
    # whether building-level WCC offset requests may take effect. The backend
    # exposes this capability; only resolver-accepted offsets arrive here, and
    # the backend additionally ignores offsets when this flag is False.
    wcc_offset_allowed: bool = False
    provenance: str | None = None
    quality_flags: list[str] = Field(default_factory=list)


class GainsConfig(ContractModel):
    """Internal-gain conversion assumptions (declared, not calibrated)."""

    # sensible heat per present person
    person_sensible_heat_W: float = Field(default=90.0, ge=0.0)
    # sleeping persons still emit heat; a different rate may be configured.
    sleeping_person_heat_W: float | None = None
    # fraction of non-HVAC electric power released into the room air
    non_hvac_heat_fraction: float = Field(default=0.9, ge=0.0, le=1.0)
    # persons-equivalent used when only household_presence_boolean is known.
    presence_boolean_persons: float = Field(default=1.0, ge=0.0)
    external_blinds_enabled: bool = False
    blind_trigger_C: float = Field(default=24.0, allow_inf_nan=False)
    blind_irradiance_W_m2: float = Field(default=200.0, ge=0.0, allow_inf_nan=False)
    blind_transmission: float = Field(default=0.30, ge=0.0, le=1.0)
    provenance: str = "engineering_assumption_scenario_level"


class ActionPermissionSpec(ContractModel):
    """Capability/permission information the backend exposes to the resolver.

    The resolver (M5) validates requests; the backend only states which action
    types have a physical effect for each household/building.
    """

    household_actions: dict[str, list[ActionType]] = Field(default_factory=dict)
    building_actions: dict[str, list[ActionType]] = Field(default_factory=dict)


class ThermalParameterSet(ContractModel):
    """Complete parameter bundle for ThermalBackend.reset()."""

    run_id: str = "run"
    # D12: declared run context. Winter and summer parameter materials are
    # stored separately upstream; this field records which one was loaded.
    # Heating and cooling responses may be asymmetric — the cooling channel
    # has its own capability fields (cooling_enabled/capacity/cop) and its own
    # setpoint (state.cooling_target_C), distinct from the heating channel.
    season: Literal["winter", "summer"] = "winter"
    thermal_model: ThermalModel = ThermalModel.RC_1R1C
    physics_substep_s: int = Field(default=60, gt=0)
    gains: GainsConfig = Field(default_factory=GainsConfig)
    households: dict[str, HouseholdThermalParams] = Field(default_factory=dict)
    buildings: dict[str, BuildingThermalParams] = Field(default_factory=dict)
    # behavior rows missing for a known household: flag + zero gains, or reject.
    missing_behavior_policy: Literal["zero_gains_flagged", "reject"] = (
        "zero_gains_flagged"
    )
    note: str | None = None

    def wcc_for(self, household_id: str) -> WccParams | None:
        h = self.households[household_id]
        if h.wcc is not None:
            return h.wcc
        if h.building_id and h.building_id in self.buildings:
            return self.buildings[h.building_id].wcc
        return None

    def capabilities(self) -> ActionPermissionSpec:
        """Which action types have a physical effect (for the resolver).

        D13: only setpoint / terminal / wcc are ever granted; comfort or
        energy effects from fan, shading, window, clothing, etc. are never
        exposed because the backend has no such physics path. Terminal
        opening is granted only where a WCC terminal exists to receive it.
        """
        hh: dict[str, list[ActionType]] = {}
        for hid, h in self.households.items():
            acts = [ActionType.HOLD]
            if h.local_setpoint_effective:
                acts.append(ActionType.REQUEST_LOCAL_SETPOINT)
            if (
                h.terminal.manual_terminal_override
                and h.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING
            ):
                acts.append(ActionType.REQUEST_TERMINAL_OPENING)
            hh[hid] = acts
        bd: dict[str, list[ActionType]] = {}
        for bid, b in self.buildings.items():
            bd[bid] = [ActionType.REQUEST_WCC_OFFSET] if b.wcc_offset_allowed else []
        return ActionPermissionSpec(household_actions=hh, building_actions=bd)
