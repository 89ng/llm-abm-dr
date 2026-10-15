"""WCC terminal modes: fixed, continuous proportional, two-state hysteresis.

All three share the WCC supply curve and the quasi-static emitter; they
differ only in how the terminal opening is determined:

* fixed        — constant preset opening; the equipment does NOT regulate on
  room-temperature error and never back-computes a target-reaching heat;
* proportional — u = clip((T_close - T_eff)/proportional_band_K, 0, 1)
  with T_close = target + close_offset_K and
  T_eff = feedback_reference_C + room_feedback_alpha*(T_proxy - feedback_reference_C);
  intermediate openings and saturation both occur; opening is not a power
  fraction;
* hysteresis   — open when T_proxy <= target - half_band_K, closed when
  T_proxy >= target + half_band_K, otherwise keep the previous latch; the
  latch is part of the authoritative state and checkpoint.

T_proxy is the simulated room air — a declared equivalent assumption, not a
measured valve-head temperature.
"""
from __future__ import annotations

from typing import NamedTuple

from ...contracts.enums import EquipmentMode
from ...parameters.thermal.models import (
    EmitterParams,
    HouseholdThermalParams,
    TerminalLatchRule,
    TerminalParams,
    WccParams,
)
from ...thermal.state import HouseholdState
from .emitter import EmitterDemand, emitter_heat


def fixed_terminal_opening(params: HouseholdThermalParams) -> float:
    """Preset opening; manual override only if explicitly allowed + given."""
    assert params.emitter is not None
    return params.emitter.fixed_opening


def proportional_opening(
    t_proxy_C: float, target_C: float, terminal: TerminalParams
) -> float:
    """Continuous saturating proportional opening in [0, 1].

    The valve responds to the effective temperature
    T_eff = T_ref + alpha*(T_proxy - T_ref). alpha = 1 keeps the original
    room-air arithmetic path bit-identical; alpha = 0 removes the room
    feedback contribution while the manual target keeps its full effect.
    T_eff never reaches the emitter: delivered heat keeps real T_air.
    """
    t_close = target_C + terminal.close_offset_K
    alpha = terminal.room_feedback_alpha
    t_eff = (
        t_proxy_C if alpha >= 1.0 else
        terminal.feedback_reference_C + alpha * (t_proxy_C - terminal.feedback_reference_C)
    )
    u = (t_close - t_eff) / terminal.proportional_band_K
    return min(1.0, max(0.0, u))


def hysteresis_update(
    latch_open: bool | None,
    t_proxy_C: float,
    target_C: float,
    terminal: TerminalParams,
    *,
    target_changed: bool = False,
) -> bool:
    """Two-state latch update.

    T_proxy <= target - half_band_K -> open
    T_proxy >= target + half_band_K -> closed
    otherwise                        -> keep previous state

    ``target_changed`` applies the configured on_target_change rule once at
    the first evaluation after the target moved.
    """
    previous = latch_open if latch_open is not None else False
    if target_changed:
        rule = terminal.on_target_change
        if rule == TerminalLatchRule.RESET_TO_OPEN:
            return True
        if rule == TerminalLatchRule.RESET_TO_CLOSED:
            return False
        if rule == TerminalLatchRule.HOLD:
            return previous
        # REEVALUATE falls through to the normal band rules below
    low = target_C - terminal.half_band_K
    high = target_C + terminal.half_band_K
    if t_proxy_C <= low:
        return True
    if t_proxy_C >= high:
        return False
    return previous


class TerminalEvaluation(NamedTuple):
    opening: float
    latch_open: bool | None  # updated latch (hysteresis mode only)
    demand: EmitterDemand    # requested emitter heat before capacity limits


def terminal_opening_for_mode(
    params: HouseholdThermalParams,
    state: HouseholdState,
    t_proxy_C: float,
    *,
    target_changed: bool = False,
) -> tuple[float, bool | None]:
    """Opening (and updated latch) for the household's terminal mode."""
    mode = params.equipment_mode
    terminal = params.terminal
    target = state.room_target_C

    # manual valve override (physical action held between human actions) —
    # only when the capability was declared; not an automatic controller.
    if state.manual_opening is not None:
        return state.manual_opening, state.latch_open

    if mode == EquipmentMode.WCC_FIXED_TERMINAL:
        return fixed_terminal_opening(params), None

    if target is None:
        return 0.0, state.latch_open

    if mode == EquipmentMode.WCC_PROPORTIONAL_TERMINAL:
        return proportional_opening(t_proxy_C, target, terminal), None

    if mode == EquipmentMode.WCC_HYSTERESIS_TERMINAL:
        new_latch = hysteresis_update(
            state.latch_open, t_proxy_C, target, terminal,
            target_changed=target_changed,
        )
        assert params.emitter is not None
        opening = (
            params.emitter.hysteresis_open_opening if new_latch else 0.0
        )
        return opening, new_latch

    raise ValueError(f"mode {mode} is not a WCC terminal mode")


def wcc_terminal_evaluation(
    params: HouseholdThermalParams,
    wcc: WccParams,
    emitter: EmitterParams,
    state: HouseholdState,
    t_out_C: float,
    building_offset_K: float,
    *,
    target_changed: bool = False,
) -> TerminalEvaluation:
    """Opening + emitter demand for one WCC-mode household at substep start."""
    opening, latch = terminal_opening_for_mode(
        params, state, state.t_air_C, target_changed=target_changed
    )
    if not wcc.heating_active(t_out_C):
        return TerminalEvaluation(
            opening, latch, EmitterDemand(0.0, 0.0, 0.0, 0.0, 0.0)
        )
    t_supply = wcc.supply_temperature_C(t_out_C, building_offset_K)
    demand = emitter_heat(emitter, opening, t_supply, state.t_air_C)
    return TerminalEvaluation(opening, latch, demand)
