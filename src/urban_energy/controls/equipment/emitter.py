"""Quasi-static, energy-conserving emitter model (v1).

    H_eff    = m_dot * c_water * (1 - exp(-UA_emitter / (m_dot * c_water)))
    Q        = max(0, H_eff * (T_supply - T_room))
    T_return = T_supply - Q / (m_dot * c_water)

Zero flow -> Q = 0 (numeric limit handled explicitly). Opening fraction is
not heat-power fraction: H_eff is a non-linear function of flow.

This simplification is not a hydraulic network and not a field-calibrated
radiator model; see docs/handoff/04_THERMAL_CONTROLS.md "末端换热".
"""
from __future__ import annotations

import math
from typing import NamedTuple

from ...parameters.thermal.models import C_WATER_J_KG_K, EmitterParams


class EmitterDemand(NamedTuple):
    q_W: float
    m_dot_kg_s: float
    h_eff_W_K: float
    t_return_C: float  # return temp at the REQUESTED heat rate
    t_supply_C: float


def emitter_heat(
    emitter: EmitterParams,
    opening: float,
    t_supply_C: float,
    t_room_C: float,
) -> EmitterDemand:
    """Heat the emitter would deliver at the given opening."""
    m_dot = emitter.flow_for_opening(opening)
    if m_dot <= 0.0:
        return EmitterDemand(0.0, 0.0, 0.0, t_supply_C, t_supply_C)
    mc = m_dot * C_WATER_J_KG_K
    h_eff = mc * (1.0 - math.exp(-emitter.ua_emitter_W_K / mc))
    q = h_eff * (t_supply_C - t_room_C)
    q = max(0.0, q)
    return EmitterDemand(q, m_dot, h_eff, emitter_return_temp_C(q, m_dot, t_supply_C), t_supply_C)


def emitter_return_temp_C(q_W: float, m_dot_kg_s: float, t_supply_C: float) -> float:
    """Return temperature consistent with the ACTUAL heat rate.

    Recompute after the actual Q was capped by allocated source capacity.
    """
    if m_dot_kg_s <= 0.0:
        return t_supply_C
    return t_supply_C - q_W / (m_dot_kg_s * C_WATER_J_KG_K)
