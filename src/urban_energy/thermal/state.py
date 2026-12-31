"""Authoritative backend state, convertible to/from the contract NextState.

The state carries everything needed for an exact resume: temperatures,
terminal latch, effective controls, cumulative energies and the tick counter.
The contract ``NextState`` uses ``extra="allow"`` on household/building
entries, so the full state round-trips through ``StepResult.next_state``
without a contract change.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from pydantic import Field

from ..contracts.base import ContractModel
from ..contracts.step_result import (
    BuildingNextState,
    HouseholdNextState,
    NextState,
)


class HouseholdState(ContractModel):
    t_air_C: float
    t_mass_C: float | None = None
    # hysteresis terminal latch: True=open, False=closed, None=not applicable
    latch_open: bool | None = None
    # effective controls persisted between intervals
    room_target_C: float | None = None
    # D12: separate cooling setpoint (distinct from the heating target so a
    # heating-side DR setback can never move the cooling threshold). None =
    # fall back to room_target_C (legacy single-setpoint behaviour).
    cooling_target_C: float | None = None
    manual_opening: float | None = None
    cumulative_thermal_delivered_kWh: float = 0.0
    cumulative_hvac_final_energy_kWh: dict[str, float] = Field(
        default_factory=dict
    )
    cumulative_non_hvac_kWh: float = 0.0


class BuildingState(ContractModel):
    # effective building-level WCC offset accepted by the resolver
    wcc_offset_K: float = 0.0
    cumulative_thermal_delivered_kWh: float = 0.0


class BackendState(ContractModel):
    """Complete authoritative state handed between intervals."""

    elapsed_s: int = 0
    tick_id: int = 0
    households: dict[str, HouseholdState] = Field(default_factory=dict)
    buildings: dict[str, BuildingState] = Field(default_factory=dict)

    # --- contract conversion -------------------------------------------------

    def to_next_state(
        self,
        modes: dict[str, Any],
        building_capacities: dict[str, float | None] | None = None,
    ) -> NextState:
        hh: dict[str, HouseholdNextState] = {}
        for hid, st in self.households.items():
            hh[hid] = HouseholdNextState(
                T_air_C=st.t_air_C,
                T_mass_C=st.t_mass_C,
                equipment_mode=modes.get(hid),
                terminal_latch=st.latch_open,
                room_target_C=st.room_target_C,
                # lossless extras for restore
                cooling_target_C=st.cooling_target_C,
                manual_opening=st.manual_opening,
                cumulative_thermal_delivered_kWh=st.cumulative_thermal_delivered_kWh,
                cumulative_hvac_final_energy_kWh=dict(
                    st.cumulative_hvac_final_energy_kWh
                ),
                cumulative_non_hvac_kWh=st.cumulative_non_hvac_kWh,
            )
        bd: dict[str, BuildingNextState] = {}
        for bid, building in self.buildings.items():
            bd[bid] = BuildingNextState(
                heating_capacity_W=(building_capacities or {}).get(bid),
                wcc_offset_K=building.wcc_offset_K,
                cumulative_thermal_delivered_kWh=building.cumulative_thermal_delivered_kWh,
            )
        return NextState(
            elapsed_s=self.elapsed_s,
            tick_id=self.tick_id,
            households=hh,
            buildings=bd,
            # The built-in float summation algorithm changed in Python 3.12.
            # This total is part of the canonical cross-interpreter replay digest.
            cumulative_thermal_delivered_kWh=math.fsum(
                st.cumulative_thermal_delivered_kWh
                for st in self.households.values()
            ),
        )

    @classmethod
    def from_next_state(cls, ns: NextState) -> BackendState:
        hh = {}
        for hid, h in ns.households.items():
            extra: Mapping[str, Any] = h.model_extra or {}
            hh[hid] = HouseholdState(
                t_air_C=h.T_air_C,
                t_mass_C=h.T_mass_C,
                latch_open=h.terminal_latch,
                room_target_C=h.room_target_C,
                cooling_target_C=extra.get("cooling_target_C"),
                manual_opening=extra.get("manual_opening"),
                cumulative_thermal_delivered_kWh=extra.get(
                    "cumulative_thermal_delivered_kWh", 0.0
                ),
                cumulative_hvac_final_energy_kWh=dict(
                    extra.get("cumulative_hvac_final_energy_kWh") or {}
                ),
                cumulative_non_hvac_kWh=extra.get("cumulative_non_hvac_kWh", 0.0),
            )
        bd = {}
        for bid, b in ns.buildings.items():
            extra = b.model_extra or {}
            bd[bid] = BuildingState(
                wcc_offset_K=extra.get("wcc_offset_K", 0.0),
                cumulative_thermal_delivered_kWh=extra.get(
                    "cumulative_thermal_delivered_kWh", 0.0
                ),
            )
        tick = 0
        if ns.model_extra:
            tick = int(ns.model_extra.get("tick_id", 0))
        return cls(
            elapsed_s=ns.elapsed_s,
            tick_id=tick,
            households=hh,
            buildings=bd,
        )

    @classmethod
    def coerce(cls, state: BackendState | NextState | dict) -> BackendState:
        if isinstance(state, BackendState):
            return state
        if isinstance(state, NextState):
            return cls.from_next_state(state)
        if isinstance(state, dict):
            if "households" in state and isinstance(
                next(iter(state["households"].values()), None), dict
            ):
                # try NextState shape first (T_air_C key), else BackendState
                sample = next(iter(state["households"].values()))
                if "T_air_C" in sample:
                    return cls.from_next_state(NextState.model_validate(state))
            return cls.model_validate(state)
        raise TypeError(f"unsupported state type {type(state)!r}")
