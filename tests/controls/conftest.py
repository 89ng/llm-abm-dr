"""Shared synthetic builders for M2 physics/control tests.

All fixtures are fully fictional; none encode calibrated building data.
"""
from __future__ import annotations

import pytest

from urban_energy.contracts import (
    CONTRACT_VERSION,
    BehaviorFrame,
    HouseholdBehavior,
    HouseholdControl,
    OccupancySemantics,
    SourceKind,
    ValidatedControls,
    BuildingControl,
)
from urban_energy.contracts.enums import CarrierKind, EquipmentMode
from urban_energy.parameters.thermal import (
    BuildingThermalParams,
    CarrierComponent,
    EmitterParams,
    HouseholdThermalParams,
    TerminalParams,
    ThermalParameterSet,
    WccParams,
)
from urban_energy.thermal import ThermalBackend

RUN = "phys-test"


def ideal_household(
    hid: str = "h1",
    *,
    building_id: str | None = None,
    c_J_K: float = 1.0e7,
    ua_W_K: float = 100.0,
    capacity_W: float | None = 3500.0,
    carrier: CarrierKind = CarrierKind.ELECTRICITY,
    cop: float = 1.0,
    cooling: bool = False,
    cooling_capacity_W: float | None = 3000.0,
    aperture: float | None = None,
    **kw,
) -> HouseholdThermalParams:
    return HouseholdThermalParams(
        household_id=hid,
        building_id=building_id,
        equipment_mode=EquipmentMode.IDEAL_ROOM_TRACKING,
        c_J_K=c_J_K,
        ua_W_K=ua_W_K,
        heating_capacity_W=capacity_W,
        heating_capacity_source="synthetic_test",
        cooling_enabled=cooling,
        cooling_capacity_W=cooling_capacity_W,
        carriers=[CarrierComponent(carrier=carrier, cop=cop, provenance="test")],
        parameter_source="synthetic_test",
        **kw,
    )


def wcc_household(
    hid: str = "h1",
    mode: EquipmentMode = EquipmentMode.WCC_FIXED_TERMINAL,
    *,
    building_id: str | None = "b1",
    c_J_K: float = 1.0e7,
    ua_W_K: float = 100.0,
    capacity_W: float | None = 8000.0,
    fixed_opening: float = 0.6,
    max_flow: float = 0.15,
    ua_emitter: float = 600.0,
    band_K: float = 2.0,
    half_band_K: float = 0.5,
    local_setpoint_effective: bool | None = None,
    manual_override: bool = False,
    carrier: CarrierKind = CarrierKind.GAS,
    **kw,
) -> HouseholdThermalParams:
    if local_setpoint_effective is None:
        local_setpoint_effective = mode != EquipmentMode.WCC_FIXED_TERMINAL
    return HouseholdThermalParams(
        household_id=hid,
        building_id=building_id,
        equipment_mode=mode,
        c_J_K=c_J_K,
        ua_W_K=ua_W_K,
        heating_capacity_W=capacity_W,
        heating_capacity_source="synthetic_test",
        carriers=[CarrierComponent(carrier=carrier, efficiency=1.0, provenance="test")],
        emitter=EmitterParams(
            ua_emitter_W_K=ua_emitter,
            max_flow_kg_s=max_flow,
            fixed_opening=fixed_opening,
            provenance="synthetic_test",
        ),
        terminal=TerminalParams(
            proportional_band_K=band_K,
            half_band_K=half_band_K,
            manual_terminal_override=manual_override,
            **{k: v for k, v in kw.pop("terminal_kw", {}).items()},
        ),
        local_setpoint_effective=local_setpoint_effective,
        parameter_source="synthetic_test",
        **kw,
    )


def default_wcc(**kw) -> WccParams:
    base = dict(
        t_supply_ref_C=45.0,
        t_out_ref_C=0.0,
        slope=1.2,
        t_supply_min_C=25.0,
        t_supply_max_C=65.0,
        provenance="synthetic_test",
    )
    base.update(kw)
    return WccParams(**base)


def param_set(
    households: list[HouseholdThermalParams],
    buildings: list[BuildingThermalParams] | None = None,
    **kw,
) -> ThermalParameterSet:
    base = dict(
        run_id=RUN,
        physics_substep_s=60,
        households={h.household_id: h for h in households},
        buildings={b.building_id: b for b in (buildings or [])},
    )
    base.update(kw)
    return ThermalParameterSet(**base)


def make_backend(
    params: ThermalParameterSet, init: dict[str, dict]
) -> ThermalBackend:
    be = ThermalBackend()
    be.reset(params, {"households": init})
    return be


def frame(
    *rows: HouseholdBehavior, dt_s: int = 300, elapsed_s: int = 0
) -> BehaviorFrame:
    return BehaviorFrame(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=0,
        elapsed_s=elapsed_s,
        dt_s=dt_s,
        source_kind=SourceKind.SYNTHETIC_FIXTURE,
        source_run_id="test",
        households=list(rows),
    )


def hb_row(
    hid: str,
    *,
    present: int | None = 1,
    sleeping: int | None = 0,
    occupied: bool | None = None,
    power_W: float | None = 200.0,
    building_id: str | None = None,
) -> HouseholdBehavior:
    if present is None:
        return HouseholdBehavior(
            household_id=hid,
            building_id=building_id,
            occupants_present=None,
            household_occupied=occupied if occupied is not None else True,
            household_sleeping=False,
            occupancy_semantics=OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN,
            non_hvac_electric_power_W=power_W,
        )
    return HouseholdBehavior(
        household_id=hid,
        building_id=building_id,
        occupants_present=present,
        occupants_sleeping=sleeping,
        household_occupied=occupied,
        occupancy_semantics=OccupancySemantics.COUNT,
        non_hvac_electric_power_W=power_W,
        authoritative_power="aggregate",
    )


def hh_controls(**targets: float) -> ValidatedControls:
    return ValidatedControls(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=0,
        elapsed_s=0,
        snapshot_id="t:0",
        household_controls=[
            HouseholdControl(household_id=k, room_target_C=v)
            for k, v in targets.items()
        ],
    )


def bld_controls(bid: str, offset_K: float) -> ValidatedControls:
    return ValidatedControls(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=0,
        elapsed_s=0,
        snapshot_id="t:0",
        building_controls=[BuildingControl(building_id=bid, wcc_offset_K=offset_K)],
    )


def weather(t_out: float = 0.0, solar: float = 0.0) -> dict:
    return {"outdoor_temperature_C": t_out, "solar_gain_W": solar,
            "provenance": "synthetic_test"}
