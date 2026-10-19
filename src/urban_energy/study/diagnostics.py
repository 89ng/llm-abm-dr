"""Offline diagnostics for the v2 heterogeneous-thermal implementation.

These are *diagnostics*, not DR-effect predictions: the zero-gain passive
cool-down verifies the 1R1C discretization against its analytic solution
``T(t) = T_out + (T0 - T_out) * exp(-t/tau)``; the fixed-target run verifies
the constant-power energy balance. Neither measures a demand response.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from ..contracts.enums import EquipmentMode
from ..parameters.thermal.mapping import household_params_from_row
from ..parameters.thermal.models import (
    EmitterParams, TerminalParams, ThermalParameterSet, WccParams)
from ..thermal.backend import ThermalBackend

PASSIVE_HOURS = (1, 2, 4, 6, 12)
T0_C = 20.0
T_OUT_C = 5.0


def _passive_params(row: Mapping[str, Any], priors, *,
                    c_override_J_K: float | None = None) -> Any:
    """WCC household whose terminal can be held permanently closed."""
    from .cohort import thermal_record
    rec = thermal_record(row, priors)
    hp = household_params_from_row(
        row, household_id=str(row["household_id"]),
        equipment_mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL,
        hp_cop=priors.heat_pump_cop,
        emitter=EmitterParams.model_validate(rec["emitter"]),
        wcc=WccParams.model_validate(rec["wcc"]),
        terminal=TerminalParams.model_validate(rec["terminal"]),
    )
    if c_override_J_K is not None:
        hp = hp.model_copy(update={"c_J_K": c_override_J_K})
    return hp


def _run_passive(params_set: ThermalParameterSet, hid: str, hours: int,
                 *, backend=None, substep_s: int = 60) -> dict:
    """Passive cool-down with the real backend; target held far below room."""
    be = backend or ThermalBackend()
    state = {"households": {hid: {"t_air_C": T0_C, "room_target_C": -100.0}}}
    be.reset(params_set, state)
    weather = {"outdoor_temperature_C": T_OUT_C, "solar_gain_W": 0.0}
    samples = {}
    t = 0
    horizon = hours * 3600
    while t < horizon:
        # committed-state stepping: backend keeps its own advancing state
        result = be.step(be._state, substep_s, weather, None, None)
        t += substep_s
        if t % 3600 == 0 and t // 3600 in PASSIVE_HOURS:
            rec = next(h for h in result.households if h.household_id == hid)
            samples[t // 3600] = dict(t_end_C=rec.temperature_end_C)
    return samples


def passive_cooling_rows(row: Mapping[str, Any], priors, *,
                         c_variants: Mapping[str, float],
                         substep_s: int = 60) -> list[dict[str, Any]]:
    """Analytic vs backend passive cool-down per capacity variant.

    ``c_variants`` maps a variant label (e.g. ``legacy``, ``class_medium``,
    ``drawn``) to C_J_K.
    """
    hid = str(row["household_id"])
    rows: list[dict[str, Any]] = []
    for label, c_jk in c_variants.items():
        hp = _passive_params(row, priors, c_override_J_K=c_jk)
        tau_h = hp.c_J_K / hp.ua_W_K / 3600.0
        params = ThermalParameterSet(households={hid: hp})
        measured = _run_passive(params, hid, 12, substep_s=substep_s)
        for h, sample in measured.items():
            analytic = T_OUT_C + (T0_C - T_OUT_C) * math.exp(-h / tau_h)
            rows.append({
                "household_id": hid, "variant": label,
                "C_J_K": hp.c_J_K, "UA_W_K": hp.ua_W_K, "tau_h": tau_h,
                "hour": h, "t_analytic_C": analytic,
                "t_backend_C": sample["t_end_C"],
                "abs_error_C": abs(sample["t_end_C"] - analytic),
            })
    return rows


def constant_heat_balance(row: Mapping[str, Any], priors, *,
                          hours: int = 6, substep_s: int = 60) -> dict[str, Any]:
    """Ideal tracking at fixed target: delivered = H*(T_ref-Tout)*t (no gains).

    Checks the nonzero constant heat-input balance and the stored-energy
    accounting (delta_U = 0 for a held temperature).
    """
    hid = str(row["household_id"])
    hp = household_params_from_row(
        row, household_id=hid, equipment_mode=EquipmentMode.IDEAL_ROOM_TRACKING,
        hp_cop=priors.heat_pump_cop)
    params = ThermalParameterSet(households={hid: hp})
    be = ThermalBackend()
    state = {"households": {hid: {"t_air_C": T0_C, "room_target_C": T0_C}}}
    be.reset(params, state)
    weather = {"outdoor_temperature_C": T_OUT_C, "solar_gain_W": 0.0}
    delivered = 0.0
    max_resid = 0.0
    t = 0
    while t < hours * 3600:
        result = be.step(be._state, substep_s, weather, None, None)
        t += substep_s
        rec = next(h for h in result.households if h.household_id == hid)
        delivered += rec.thermal_delivered_kWh
        resid = rec.energy_balance_residual_J or 0.0
        max_resid = max(max_resid, abs(resid))
    expected = hp.ua_W_K * (T0_C - T_OUT_C) * hours / 1000.0
    return {"household_id": hid, "tau_h": hp.c_J_K / hp.ua_W_K / 3600.0,
            "delivered_kWh": delivered, "expected_kWh": expected,
            "abs_error_kWh": abs(delivered - expected),
            "max_step_residual_J": max_resid}


def jax_available() -> bool:
    try:
        import jax  # noqa: F401
        return True
    except Exception:
        return False
