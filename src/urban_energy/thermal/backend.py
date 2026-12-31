"""ThermalBackend: deterministic CPU float64 physics (contract v0.1).

Implements the ``contracts.ThermalBackend`` protocol:

    reset(parameters, initial_state)
    step(state, dt_s, weather, behavior, validated_controls) -> StepResult

``step`` is a deterministic pure function of (parameters, state, dt_s,
weather, behavior, controls): it reads the tick/elapsed counters from the
passed state and returns the complete authoritative ``next_state``. The
backend additionally mirrors the last state in ``self.state`` for driver
convenience and supports snapshot/restore through the contract NextState
(lossless: all device/cumulative state travels in allowed extra fields).

Numerics
--------
* 1R1C with exact analytic update under constant substep inputs;
* equipment whose output depends on room temperature (WCC terminals, shared
  building capacity) advances on explicit substeps of ``physics_substep_s``;
* standalone ideal-tracking households use one exact interval step;
* per-interval start/end temperatures, average heat flows and the energy
  balance residual (dU vs integrated flows) are reported per household.

Human decisions never enter this module directly: only resolver-validated
controls are applied, and only where the equipment physically supports them.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, NamedTuple, cast

import numpy as np
from pydantic import Field

from ..contracts.base import CONTRACT_VERSION, J_PER_KWH, ContractModel
from ..contracts.behavior_frame import BehaviorFrame, HouseholdBehavior
from ..contracts.decisions import ValidatedControls
from ..contracts.enums import CarrierKind, EquipmentMode, ThermalModel
from ..contracts.step_result import (
    HouseholdStepResult,
    NextState,
    StepResult,
)
from ..contracts import protocols as _protocols
from ..controls.equipment.emitter import emitter_return_temp_C
from ..controls.equipment.ideal import IdealDemand, ideal_heating_demand_W
from ..controls.equipment.wcc_terminals import wcc_terminal_evaluation
from ..parameters.thermal.models import (
    HouseholdThermalParams,
    ThermalParameterSet,
    TwoR2CParams,
)
from . import carriers as carrier_mod
from .gains import HouseholdGains, household_gains
from .rc import required_heat_2r2c_W, step_1r1c, step_2r2c
from .state import BackendState, BuildingState, HouseholdState
from .ventilation import ExtraVentilationSchedule, VentilationParameters


class WeatherSlice(ContractModel):
    """Weather over one interval (average/state semantics, like the frame)."""

    outdoor_temperature_C: float
    # solar power per unit aperture when households declare an aperture
    # factor, else the household solar gain directly (fixture semantics)
    solar_gain_W: float = 0.0
    facade_irradiance_W_m2: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    provenance: str | None = None

    @classmethod
    def coerce(cls, w: "WeatherSlice | Mapping | float | int | None") -> "WeatherSlice":
        if isinstance(w, WeatherSlice):
            return w
        if w is None:
            return cls(outdoor_temperature_C=0.0)
        if isinstance(w, (int, float)):
            return cls(outdoor_temperature_C=float(w))
        return cls.model_validate(dict(w))


def initial_state_from_scenario(scenario: Any) -> dict[str, Any]:
    """Convenience: initial state dict from a ScenarioConfig."""
    return {
        "households": {
            h.household_id: {
                "t_air_C": h.initial_temperature_C,
                **({"t_mass_C": h.initial_mass_temperature_C
                    if h.initial_mass_temperature_C is not None else h.initial_temperature_C}
                   if scenario.thermal_model == ThermalModel.RC_2R2C else {}),
                "room_target_C": h.initial_target_C,
            }
            for h in scenario.households
        }
    }


class _IntervalAccum(NamedTuple):
    heat_J: float
    cool_J: float
    env_int_J: float
    emitter_req_J: float
    capacity_limited: bool
    last_opening: float | None
    last_supply_C: float | None
    last_return_C: float | None
    last_supply_req_C: float | None


def _extended(value: float) -> float:
    # The solver accepts real scalars. Keep the wider NumPy value through the
    # balance check (a runtime float() here would round it prematurely).
    return cast(float, np.longdouble(value))


def _split_gains(gains: HouseholdGains, r2: TwoR2CParams) -> tuple[float, float]:
    conv = r2.gains_conv_fraction
    if r2.h_out_mass_W_K != 0.0:
        total = _extended(gains.total_gain_W)
        solar = _extended(gains.solar_gain_W)
        if r2.solar_conv_fraction is None:
            q_conv = total * conv
        else:
            q_conv = (total - solar) * conv + solar * r2.solar_conv_fraction
        return q_conv, total - q_conv
    if r2.solar_conv_fraction is None:
        return gains.total_gain_W * conv, gains.total_gain_W * (1.0 - conv)
    internal_W = gains.people_gain_W + gains.appliance_heat_W
    q_conv = internal_W * conv + gains.solar_gain_W * r2.solar_conv_fraction
    return q_conv, gains.total_gain_W - q_conv


class ThermalBackend(_protocols.ThermalBackend):
    """CPU float64 reference backend. See module docstring."""

    def __init__(self, *, record_substeps: bool = False) -> None:
        self.record_substeps = record_substeps
        self.temperature_paths: dict[str, list[tuple[float, float | None]]] = {}
        self.params: ThermalParameterSet | None = None
        self._state: BackendState | None = None
        self._ventilation: VentilationParameters | None = None

    # -- protocol ---------------------------------------------------------

    def reset(
        self,
        parameters: Any,
        initial_state: Any,
        *,
        extra_ventilation: ExtraVentilationSchedule | None = None,
    ) -> None:
        if isinstance(parameters, ThermalParameterSet):
            params = parameters
        elif isinstance(parameters, Mapping):
            params = ThermalParameterSet.model_validate(dict(parameters))
        else:
            raise TypeError(
                "ThermalBackend.reset expects a ThermalParameterSet (or dict)"
            )
        self._validate_params(params)
        self._ventilation = (
            VentilationParameters(params, extra_ventilation)
            if extra_ventilation is not None else None
        )
        self.params = params
        self._state = self._build_initial_state(params, initial_state)

    def step(
        self,
        state: Any,
        dt_s: int,
        weather: Any,
        behavior: BehaviorFrame | None,
        validated_controls: ValidatedControls | None,
    ) -> StepResult:
        if self.params is None:
            raise RuntimeError("ThermalBackend.step before reset")
        commit = state is self._state
        st = BackendState.coerce(state).model_copy(deep=True)
        w = WeatherSlice.coerce(weather)
        dt_s = int(dt_s)
        if dt_s <= 0:
            raise ValueError("dt_s must be positive")
        params = self._parameters_for_interval(st.elapsed_s, dt_s)

        flags: dict[str, list[str]] = {hid: [] for hid in params.households}

        compressor_locks = validated_controls.compressor_locks if validated_controls else []
        if compressor_locks:
            # Effective capacity only for this interval. Targets and valve
            # hysteresis continue to evolve under the normal controller.
            households = params.households.copy()
            for hid in compressor_locks:
                households[hid] = households[hid].model_copy(update={"heating_capacity_W": 0.0})
                flags[hid].append("compressor_locked")
            params = params.model_copy(update={"households": households})

        # 1. apply resolver-validated controls -> persistent effective state
        target_changed = self._apply_controls(st, controls=validated_controls,
                                              flags=flags)

        # 2. behavior gains (constant over the interval)
        frame_rows: dict[str, Any] = {}
        if behavior is not None:
            frame_rows = {hb.household_id: hb for hb in behavior.households}
        gains: dict[str, HouseholdGains] = {}
        for hid, hp in params.households.items():
            g = self._household_gains(frame_rows.get(hid), hp, st.households[hid], params, w)
            gains[hid] = g
            flags[hid].extend(g.quality_flags)

        # 3. dispatch: dynamic households are substepped
        dynamic = self._dynamic_households()
        accums: dict[str, _IntervalAccum] = {}
        start_temps: dict[str, tuple[float, float | None]] = {
            hid: (st.households[hid].t_air_C, st.households[hid].t_mass_C)
            for hid in params.households
        }

        # Optional transient diagnostics. Never part of the authoritative checkpoint.
        self.temperature_paths = {hid: [] for hid in dynamic} if self.record_substeps else {}
        if dynamic:
            self._advance_dynamic(
                st, params, w, gains, dynamic, dt_s, target_changed,
                accums, flags,
            )
        for hid, hp in params.households.items():
            if hid in dynamic:
                continue
            acc, t_air, t_mass = self._advance_static_ideal(
                params, st.households[hid], hp, gains[hid], w, dt_s, flags[hid]
            )
            accums[hid] = acc
            st.households[hid].t_air_C = t_air
            st.households[hid].t_mass_C = t_mass

        # 4. assemble results
        result = self._assemble(
            st, params, w, gains, accums, start_temps, dt_s, flags,
            validated_controls,
        )
        if commit:
            self._state = st
        return result

    def snapshot(self) -> dict:
        if self._state is None:
            raise RuntimeError("snapshot before reset")
        return {"state": self._state.model_dump()}

    def restore(self, state: dict) -> None:
        if self.params is not None:
            self._state = self._build_initial_state(self.params, state)
        elif "state" in state and isinstance(state["state"], Mapping):
            self._state = BackendState.coerce(dict(state["state"]))
        else:
            self._state = BackendState.coerce(dict(state))

    @property
    def state(self) -> BackendState:
        if self._state is None:
            raise RuntimeError("no state: call reset()")
        return self._state

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _household_gains(
        hb: HouseholdBehavior | None, hp: HouseholdThermalParams, hs: HouseholdState,
        params: ThermalParameterSet, weather: WeatherSlice,
    ) -> HouseholdGains:
        cfg = params.gains
        solar_W = weather.solar_gain_W
        if (
            cfg.external_blinds_enabled
            and hs.t_air_C > cfg.blind_trigger_C
            and weather.facade_irradiance_W_m2 is not None
            and weather.facade_irradiance_W_m2 > cfg.blind_irradiance_W_m2
        ):
            solar_W *= cfg.blind_transmission
        return household_gains(
            hb, hp, cfg, solar_W, missing_policy=params.missing_behavior_policy,
        )

    @property
    def ventilation_boundaries(self) -> set[int]:
        return self._ventilation.boundaries if self._ventilation is not None else set()

    def _parameters_for_interval(self, elapsed_s: int, dt_s: int) -> ThermalParameterSet:
        assert self.params is not None
        if self._ventilation is None:
            return self.params
        return self._ventilation.for_interval(elapsed_s, dt_s)

    @staticmethod
    def _validate_params(params: ThermalParameterSet) -> None:
        for hid, hp in params.households.items():
            if hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING:
                if params.wcc_for(hid) is None:
                    raise ValueError(
                        f"{hid}: WCC equipment mode without any WCC curve "
                        "(household or building level)"
                    )
                if hp.emitter is None:
                    raise ValueError(f"{hid}: WCC mode without emitter params")
            if params.thermal_model == ThermalModel.RC_2R2C and hp.r2c2 is None:
                raise ValueError(
                    f"{hid}: thermal_model=rc_2r2c requires explicit r2c2 "
                    "parameters (archetype/sensitivity config); refusing to "
                    "invent them"
                )

    def _build_initial_state(
        self, params: ThermalParameterSet, initial_state: Any
    ) -> BackendState:
        st: BackendState
        if isinstance(initial_state, (BackendState, NextState)):
            st = BackendState.coerce(initial_state)
        elif isinstance(initial_state, Mapping):
            if set(initial_state) == {"state"}:
                # snapshot() wrapper format
                inner = initial_state["state"]
                st = self._build_initial_state(params, inner)
                missing = set(params.households) - set(st.households)
                if missing:
                    raise ValueError(
                        f"initial_state missing households: {sorted(missing)}"
                    )
                for bid in params.buildings:
                    st.buildings.setdefault(bid, BuildingState())
                return st
            hh = initial_state.get("households")
            if hh is None:
                # bare {household_id: {t_air_C: ...}} mapping
                st = BackendState(
                    households={
                        hid: HouseholdState.model_validate(dict(v))
                        for hid, v in initial_state.items()
                    }
                )
            else:
                sample: Any = next(iter(hh.values()), {})
                if isinstance(sample, Mapping) and "T_air_C" in sample:
                    st = BackendState.from_next_state(
                        NextState.model_validate(dict(initial_state))
                    )
                else:
                    st = BackendState(
                        elapsed_s=int(initial_state.get("elapsed_s", 0)),
                        tick_id=int(initial_state.get("tick_id", 0)),
                        households={
                            hid: HouseholdState.model_validate(dict(v))
                            for hid, v in hh.items()
                        },
                        buildings={
                            bid: BuildingState.model_validate(dict(v))
                            for bid, v in (
                                initial_state.get("buildings") or {}
                            ).items()
                        },
                    )
        else:
            raise TypeError(
                "unsupported initial_state; provide dict/BackendState/NextState"
            )
        missing = set(params.households) - set(st.households)
        if missing:
            raise ValueError(
                f"initial_state missing households: {sorted(missing)}"
            )
        if params.thermal_model == ThermalModel.RC_2R2C:
            no_mass = [
                hid for hid in params.households
                if st.households[hid].t_mass_C is None
            ]
            if no_mass:
                raise ValueError(
                    f"rc_2r2c requires initial t_mass_C for: {sorted(no_mass)}"
                )
        for bid in params.buildings:
            st.buildings.setdefault(bid, BuildingState())
        return st

    def _apply_controls(
        self,
        st: BackendState,
        *,
        controls: ValidatedControls | None,
        flags: dict[str, list[str]],
    ) -> dict[str, bool]:
        """Apply effective controls; returns per-household target_changed."""
        changed: dict[str, bool] = {hid: False for hid in self.params.households}  # type: ignore[union-attr]
        if controls is None:
            return changed
        # recognised HouseholdControl extras; anything else is an extended
        # action the physics has no effect path for (fan/shading/window/
        # clothing...) and must not be silently swallowed (D13)
        _KNOWN_HH_EXTRA = {"cooling_target_C"}
        for hc in controls.household_controls:
            hid = hc.household_id
            hp = self.params.households.get(hid)  # type: ignore[union-attr]
            if hp is None or hid not in st.households:
                raise ValueError(
                    f"validated control addresses unknown household {hid!r}"
                )
            hs = st.households[hid]
            for name in (hc.model_extra or {}):
                if name not in _KNOWN_HH_EXTRA:
                    flags[hid].append(
                        f"unsupported_control_field_ignored:{name}"
                    )
            if hc.room_target_C is not None:
                if hp.local_setpoint_effective:
                    if hs.room_target_C != hc.room_target_C:
                        changed[hid] = True
                    hs.room_target_C = hc.room_target_C
                else:
                    flags[hid].append(
                        f"local_target_ignored_{hp.equipment_mode.value}"
                    )
            # D12: explicit cooling setpoint channel, carried as a contract-
            # allowed extra on HouseholdControl (no contract change needed)
            ct = (hc.model_extra or {}).get("cooling_target_C")
            if ct is not None:
                if hp.cooling_enabled:
                    hs.cooling_target_C = float(ct)
                else:
                    flags[hid].append(
                        "cooling_target_ignored_cooling_disabled"
                    )
            # household-level wcc_offset_K is not a physical control path;
            # offsets are building-level and must pass building_controls
            if hc.wcc_offset_K is not None:
                flags[hid].append(
                    "household_wcc_offset_ignored_use_building_control"
                )
            if hc.terminal_opening is not None:
                if (
                    hp.terminal.manual_terminal_override
                    and hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING
                ):
                    hs.manual_opening = min(1.0, max(0.0, hc.terminal_opening))
                else:
                    flags[hid].append("terminal_opening_ignored_no_capability")
        for bc in controls.building_controls:
            bid = bc.building_id
            b = self.params.buildings.get(bid)  # type: ignore[union-attr]
            if b is None:
                raise ValueError(
                    f"validated control addresses unknown building {bid!r}"
                )
            member_flags = [
                flags[hid] for hid, hp in self.params.households.items()  # type: ignore[union-attr]
                if hp.building_id == bid
            ]
            for name in (bc.model_extra or {}):
                for fl in member_flags:
                    fl.append(f"unsupported_control_field_ignored:{name}")
            off = (
                bc.wcc_offset_K
                if bc.wcc_offset_K is not None
                else bc.supply_temperature_offset_C
            )
            if off is None:
                continue
            if b.wcc_offset_allowed:
                st.buildings.setdefault(bid, BuildingState()).wcc_offset_K = off
            else:
                for fl in member_flags:
                    fl.append("wcc_offset_ignored_no_capability")
        return changed

    def _dynamic_households(self) -> set[str]:
        """Households needing explicit substeps this interval."""
        params = self.params
        assert params is not None
        shared: set[str] = set()
        for bid, b in params.buildings.items():
            if b.shared_heating_enabled and b.heating_capacity_W is not None:
                members = [
                    hid for hid, hp in params.households.items()
                    if hp.building_id == bid
                ]
                shared.update(members)
        dyn = set(shared)
        for hid, hp in params.households.items():
            if hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING:
                dyn.add(hid)
        return dyn

    def _ideal_demand(
        self,
        params: ThermalParameterSet,
        hp: HouseholdThermalParams,
        hs: HouseholdState,
        gains: HouseholdGains,
        t_out_C: float,
        dt_s: float,
        flags: list[str] | None = None,
        *,
        heating_enabled: bool = True,
    ) -> IdealDemand:
        """Required heating/cooling for ideal tracking, model-order aware.

        D12: heating uses ``room_target_C``; cooling uses the separate
        ``cooling_target_C`` setpoint (fallback: the heating target, i.e. the
        legacy single-setpoint behaviour). A heating-side DR setback can
        therefore never trigger the cooling channel.
        """
        heat_target = hs.room_target_C
        cool_target = (
            hs.cooling_target_C
            if hs.cooling_target_C is not None
            else heat_target
        )

        def _flag_inverted(d: IdealDemand) -> IdealDemand:
            if d.heat_W > 0.0 and d.cool_W > 0.0 and flags is not None:
                flags.append("heating_cooling_simultaneous_targets_inverted")
            return d

        if params.thermal_model == ThermalModel.RC_2R2C:
            r2 = hp.r2c2
            assert r2 is not None
            q_conv, q_rad = _split_gains(gains, r2)
            # ISO and reversible WCC use the response at both emitter nodes.
            # Existing ideal equipment retains its convection-only inversion.
            use_emitter_split = (
                r2.h_out_mass_W_K != 0.0 or r2.solar_conv_fraction is not None or not heating_enabled
            )
            conv = r2.heat_conv_fraction if use_emitter_split else 1.0
            legacy_scale = 1.0 if use_emitter_split else max(r2.heat_conv_fraction, 1e-9)

            def _req_2r2c(target: float) -> float:
                return required_heat_2r2c_W(
                    hs.t_air_C,
                    hs.t_mass_C if hs.t_mass_C is not None else hs.t_air_C,
                    t_out_C, q_conv, q_rad,
                    r2.h_out_W_K, r2.h_mass_W_K,
                    r2.c_air_J_K, r2.c_mass_J_K, dt_s, target,
                    r2.h_out_mass_W_K,
                    heat_conv_fraction=conv,
                ) / legacy_scale

            req = _req_2r2c(heat_target) if heating_enabled and heat_target is not None else 0.0
            heat = max(0.0, req)
            limited = False
            if hp.heating_capacity_W is not None and heat > hp.heating_capacity_W:
                heat = hp.heating_capacity_W
                limited = True
            cool = 0.0
            if cool_target is not None and hp.cooling_enabled:
                cool = max(0.0, -_req_2r2c(cool_target))
                if hp.cooling_capacity_W is not None and cool > hp.cooling_capacity_W:
                    cool = hp.cooling_capacity_W
                    limited = True
            return _flag_inverted(IdealDemand(req, heat, cool, limited))
        return _flag_inverted(ideal_heating_demand_W(
            hp, hs.t_air_C, t_out_C, gains.total_gain_W, dt_s,
            heat_target if heating_enabled else None, cooling_target_C=cool_target,
        ))

    @staticmethod
    def _rc_advance(
        params: ThermalParameterSet,
        hp: HouseholdThermalParams,
        t_air_C: float,
        t_mass_C: float | None,
        gains: HouseholdGains,
        q_heat_W: float,
        q_cool_W: float,
        t_out_C: float,
        ds: float,
    ) -> tuple[float, float | None, float]:
        """Advance one RC step; returns (t_air, t_mass, envelope_int_J)."""
        if params.thermal_model == ThermalModel.RC_2R2C:
            r2 = hp.r2c2
            assert r2 is not None
            qnet = q_heat_W - q_cool_W
            gains_conv, gains_rad = _split_gains(gains, r2)
            if r2.h_out_mass_W_K != 0.0:
                qnet = _extended(q_heat_W) - _extended(q_cool_W)
                emitter_conv = qnet * r2.heat_conv_fraction
                q_conv = gains_conv + emitter_conv
                q_rad = gains_rad + (qnet - emitter_conv)
            else:
                q_conv = gains_conv + qnet * r2.heat_conv_fraction
                q_rad = gains_rad + qnet * (1.0 - r2.heat_conv_fraction)
            r = step_2r2c(
                t_air_C, t_mass_C if t_mass_C is not None else t_air_C,
                t_out_C, q_conv, q_rad,
                r2.h_out_W_K, r2.h_mass_W_K, r2.c_air_J_K, r2.c_mass_J_K, ds,
                r2.h_out_mass_W_K,
            )
            return cast(tuple[float, float, float], (r.t_air_end_C, r.t_mass_end_C, r.envelope_int_J))
        lumped = step_1r1c(
            t_air_C, t_out_C, gains.total_gain_W + q_heat_W - q_cool_W,
            hp.ua_W_K, hp.c_J_K, ds,
        )
        return lumped.t_end_C, t_mass_C, lumped.envelope_int_J

    def _advance_static_ideal(
        self,
        params: ThermalParameterSet,
        hs: HouseholdState,
        hp: HouseholdThermalParams,
        g: HouseholdGains,
        w: WeatherSlice,
        dt_s: float,
        flags: list[str],
    ) -> tuple[_IntervalAccum, float, float | None]:
        """Standalone ideal tracking: one exact interval step."""
        d = self._ideal_demand(
            params, hp, hs, g, w.outdoor_temperature_C, dt_s,
            flags=flags,
        )
        if hp.heating_capacity_W is None:
            flags.append("no_household_capacity_declared")
        t_air, t_mass, env_int = self._rc_advance(
            params, hp, hs.t_air_C, hs.t_mass_C, g,
            d.heat_W, d.cool_W, w.outdoor_temperature_C, dt_s,
        )
        duration = np.longdouble(dt_s) if isinstance(env_int, np.longdouble) else dt_s
        return _IntervalAccum(
            heat_J=d.heat_W * duration,
            cool_J=d.cool_W * duration,
            env_int_J=env_int,
            emitter_req_J=0.0,
            capacity_limited=d.capacity_limited,
            last_opening=None,
            last_supply_C=None,
            last_return_C=None,
            last_supply_req_C=None,
        ), t_air, t_mass

    def _advance_dynamic(
        self,
        st: BackendState,
        params: ThermalParameterSet,
        w: WeatherSlice,
        gains: dict[str, HouseholdGains],
        dynamic: set[str],
        dt_s: float,
        target_changed: dict[str, bool],
        accums: dict[str, _IntervalAccum],
        flags: dict[str, list[str]],
    ) -> None:
        n_sub = max(1, math.ceil(dt_s / params.physics_substep_s))
        ds = dt_s / n_sub
        split_ds = _extended(dt_s) / n_sub
        durations = {
            hid: split_ds if (
                params.thermal_model == ThermalModel.RC_2R2C
                and (r2 := params.households[hid].r2c2) is not None and r2.h_out_mass_W_K != 0.0
            ) else ds
            for hid in dynamic
        }
        t_out = w.outdoor_temperature_C

        # households in capped shared buildings, in deterministic order
        building_members: dict[str, list[str]] = {}
        for bid, b in params.buildings.items():
            if b.shared_heating_enabled and b.heating_capacity_W is not None:
                building_members[bid] = sorted(
                    hid for hid in dynamic
                    if params.households[hid].building_id == bid
                )

        # interval-constant demands for ideal households inside shared groups
        ideal_const: dict[str, float] = {}
        ideal_cool: dict[str, float] = {}
        for hid in dynamic:
            hp = params.households[hid]
            if hp.equipment_mode == EquipmentMode.IDEAL_ROOM_TRACKING:
                d = self._ideal_demand(
                    params, hp, st.households[hid], gains[hid],
                    t_out, dt_s, flags=flags[hid],
                )
                ideal_const[hid] = d.heat_W
                ideal_cool[hid] = d.cool_W

        heat_J = {hid: 0.0 for hid in dynamic}
        cool_J = {hid: 0.0 for hid in dynamic}
        env_J = {hid: 0.0 for hid in dynamic}
        emit_req_J = {hid: 0.0 for hid in dynamic}
        capped = {hid: False for hid in dynamic}
        last: dict[str, dict[str, float | None]] = {
            hid: {"opening": None, "supply": None, "ret": None, "supply_req": None}
            for hid in dynamic
        }

        first_sub = True
        for _ in range(n_sub):
            # requests
            req: dict[str, float] = {}
            m_dot: dict[str, float] = {}
            for hid in sorted(dynamic):
                hp = params.households[hid]
                hs = st.households[hid]
                if hp.equipment_mode == EquipmentMode.IDEAL_ROOM_TRACKING:
                    req[hid] = ideal_const[hid]
                    continue
                wcc = params.wcc_for(hid)
                assert wcc is not None and hp.emitter is not None
                ev = wcc_terminal_evaluation(
                    hp, wcc, hp.emitter, hs, t_out,
                    st.buildings.get(hp.building_id or "", BuildingState()).wcc_offset_K,
                    target_changed=first_sub and target_changed[hid],
                )
                if ev.latch_open is not None:
                    hs.latch_open = ev.latch_open
                req[hid] = 0.0 if hp.heating_capacity_W == 0 else ev.demand.q_W
                emit_req_J[hid] += ev.demand.q_W * ds
                m_dot[hid] = ev.demand.m_dot_kg_s
                last[hid]["opening"] = ev.opening
                last[hid]["supply_req"] = ev.demand.t_supply_C
                last[hid]["ret"] = ev.demand.t_return_C

            # shared building capacity allocation (proportional, deterministic)
            scale: dict[str, float] = {}
            for bid, members in building_members.items():
                cap = params.buildings[bid].heating_capacity_W
                total = sum(req[hid] for hid in members)
                if cap is not None and total > cap > 0.0:
                    f = cap / total
                    for hid in members:
                        scale[hid] = f
                        capped[hid] = True
                elif cap == 0.0 and total > 0.0:
                    for hid in members:
                        scale[hid] = 0.0
                        capped[hid] = True

            # clip + advance
            for hid in sorted(dynamic):
                hp = params.households[hid]
                hs = st.households[hid]
                q = req[hid] * scale.get(hid, 1.0)
                if hp.heating_capacity_W is not None and q > hp.heating_capacity_W:
                    q = hp.heating_capacity_W
                    capped[hid] = True
                elif hp.heating_capacity_W is None and q > 0:
                    flags[hid].append("no_household_capacity_declared")

                q_cool = ideal_cool.get(hid, 0.0)
                curve = params.wcc_for(hid)
                if (
                    hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING
                    and hp.cooling_enabled and req[hid] == 0.0
                    and (hs.cooling_target_C is not None
                         or (curve is not None and not curve.heating_active(t_out)))
                ):
                    d = self._ideal_demand(
                        params, hp, hs, gains[hid], t_out, ds, heating_enabled=False,
                    )
                    q_cool = d.cool_W
                    capped[hid] |= d.capacity_limited
                t_air, t_mass, env_int = self._rc_advance(
                    params, hp, hs.t_air_C, hs.t_mass_C,
                    gains[hid], q, q_cool, t_out, durations[hid],
                )
                hs.t_air_C = t_air
                hs.t_mass_C = t_mass
                if self.record_substeps:
                    self.temperature_paths[hid].append(
                        (float(t_air), float(t_mass) if t_mass is not None else None)
                    )
                heat_J[hid] += q * durations[hid]
                cool_J[hid] += q_cool * durations[hid]
                env_J[hid] += env_int
                if hp.equipment_mode != EquipmentMode.IDEAL_ROOM_TRACKING:
                    wcc = curve
                    assert wcc is not None
                    if wcc.heating_active(t_out):
                        last[hid]["supply"] = wcc.supply_temperature_C(
                            t_out, st.buildings.get(
                                hp.building_id or "", BuildingState()
                            ).wcc_offset_K,
                        )
                        last[hid]["ret"] = emitter_return_temp_C(
                            q, m_dot.get(hid, 0.0), last[hid]["supply"] or 0.0
                        )
            first_sub = False

        for hid in dynamic:
            accums[hid] = _IntervalAccum(
                heat_J=heat_J[hid],
                cool_J=cool_J[hid],
                env_int_J=env_J[hid],
                emitter_req_J=emit_req_J[hid],
                capacity_limited=capped[hid],
                last_opening=last[hid]["opening"],
                last_supply_C=last[hid]["supply"],
                last_return_C=last[hid]["ret"],
                last_supply_req_C=last[hid]["supply_req"],
            )

    def _assemble(
        self,
        st: BackendState,
        params: ThermalParameterSet,
        w: WeatherSlice,
        gains: dict[str, HouseholdGains],
        accums: dict[str, _IntervalAccum],
        start_temps: dict[str, tuple[float, float | None]],
        dt_s: float,
        flags: dict[str, list[str]],
        controls: ValidatedControls | None,
    ) -> StepResult:
        hh_results: list[HouseholdStepResult] = []
        for hid in sorted(params.households):
            hp = params.households[hid]
            hs = st.households[hid]
            acc = accums[hid]
            g = gains[hid]
            t_start, m_start = start_temps[hid]
            t_end = hs.t_air_C

            heat_kWh = float(acc.heat_J / J_PER_KWH)
            cool_kWh = float(acc.cool_J / J_PER_KWH)
            if params.thermal_model == ThermalModel.RC_2R2C:
                r2 = hp.r2c2
                assert r2 is not None
                dU_J = (
                    r2.c_air_J_K * (t_end - t_start)
                    + r2.c_mass_J_K * ((hs.t_mass_C or 0.0) - (m_start or 0.0))
                )
            else:
                dU_J = hp.c_J_K * (t_end - t_start)
            duration = np.longdouble(dt_s) if isinstance(acc.env_int_J, np.longdouble) else dt_s
            inflow_J = acc.env_int_J + g.total_gain_W * duration + acc.heat_J - acc.cool_J
            residual = dU_J - inflow_J

            t_supply_C = acc.last_supply_C
            if heat_kWh > 0.0 and t_supply_C is None and any(
                comp.cop_model == "carnot_supply" for comp in hp.carriers
            ):
                wcc = params.wcc_for(hid)
                if wcc is not None:
                    off = st.buildings.get(hp.building_id or "", BuildingState()).wcc_offset_K
                    t_supply_C = wcc.supply_temperature_C(w.outdoor_temperature_C, off)
            final_e = carrier_mod.final_energy_kWh(
                hp, heat_kWh, cool_kWh, w.outdoor_temperature_C, t_supply_C
            )
            # Keep the persisted state on the same float64 representation
            # as NextState and snapshots after the extended-precision check.
            hs.t_air_C = float(t_end)
            if hs.t_mass_C is not None:
                hs.t_mass_C = float(hs.t_mass_C)
            # accumulate
            hs.cumulative_thermal_delivered_kWh += heat_kWh
            for c in CarrierKind:
                v = getattr(final_e, c.value)
                if v:
                    hs.cumulative_hvac_final_energy_kWh[c.value] = (
                        hs.cumulative_hvac_final_energy_kWh.get(c.value, 0.0) + v
                    )
            hs.cumulative_non_hvac_kWh += g.non_hvac_power_W * dt_s / J_PER_KWH

            if hp.building_id and hp.building_id in st.buildings:
                st.buildings[hp.building_id].cumulative_thermal_delivered_kWh += heat_kWh

            hh_flags = list(flags[hid])
            if any(c.carrier == CarrierKind.UNKNOWN for c in hp.carriers):
                hh_flags.append("carrier_unknown_separate_accounting")
            target = hs.room_target_C
            unmet = None
            if target is not None and acc.heat_J > 0:
                unmet = max(0.0, target - t_end)
            # D12: symmetric cooling-side unmet reporting on the separate
            # cooling target (never mixes with the heating channel)
            cool_target = hs.cooling_target_C
            unmet_cooling = None
            if cool_target is not None and acc.cool_J > 0:
                unmet_cooling = max(0.0, t_end - cool_target)

            hh_results.append(HouseholdStepResult(
                household_id=hid,
                temperature_start_C=t_start,
                temperature_end_C=t_end,
                heating_delivered_W_avg=acc.heat_J / dt_s,
                cooling_removed_W_avg=acc.cool_J / dt_s,
                internal_and_solar_gain_W_avg=g.total_gain_W,
                envelope_heat_W_avg=acc.env_int_J / dt_s,
                thermal_delivered_kWh=heat_kWh,
                hvac_final_energy_kWh=final_e,
                non_hvac_electricity_kWh=g.non_hvac_power_W * dt_s / J_PER_KWH,
                storage_change_J=dU_J,
                energy_balance_residual_J=residual,
                capacity_limited=acc.capacity_limited,
                unmet_target_K_end=unmet,
                unmet_cooling_K_end=float(unmet_cooling) if unmet_cooling is not None else None,
                cooling_target_C=cool_target,
                quality_flags=hh_flags,
                # Extras bypass Pydantic's field conversion. Keep extended
                # precision through energy accounting, then emit JSON floats.
                terminal_opening_end=(float(acc.last_opening) if acc.last_opening is not None else None),
                emitter_requested_kWh=float(acc.emitter_req_J / J_PER_KWH),
                supply_temperature_C=float(t_supply_C) if t_supply_C is not None else None,
                return_temperature_C=(float(acc.last_return_C) if acc.last_return_C is not None else None),
                cooling_removed_kWh=cool_kWh,
            ))

        # next_state is stamped at interval END
        result_tick = st.tick_id
        result_elapsed = st.elapsed_s
        st.elapsed_s += int(dt_s)
        st.tick_id += 1
        next_state = st.to_next_state(
            modes={hid: hp.equipment_mode for hid, hp in params.households.items()},
            building_capacities={
                bid: b.heating_capacity_W for bid, b in params.buildings.items()
            },
        )
        calculation = "analytic_1r1c_float64"
        if params.thermal_model == ThermalModel.RC_2R2C and any(
            hp.r2c2 is not None and hp.r2c2.h_out_mass_W_K != 0.0
            for hp in params.households.values()
        ):
            calculation = "analytic_2r2c_split_loss_extended_precision"
        result = StepResult(
            schema_version=CONTRACT_VERSION,
            run_id=params.run_id,
            tick_id=result_tick,
            elapsed_s=result_elapsed,
            dt_s=int(dt_s),
            interval_end_s=st.elapsed_s,
            households=hh_results,
            action_outcomes=list(controls.outcomes) if controls else [],
            next_state=next_state,
            weather_provenance=w.provenance,
            fixture_calculation=(
                f"{calculation};substep_s={params.physics_substep_s};"
                "m2_reference_backend"
            ),
        )
        return result

    def commit(self, state: Any) -> None:
        """Adopt a state produced by step() as the backend's current state."""
        self._state = BackendState.coerce(state)
