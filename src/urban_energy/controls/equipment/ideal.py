"""ideal_room_tracking equipment mode.

Heat required to bring the room to its target by the end of the interval,
clipped to [0, capacity]. Insufficient capacity leaves unmet demand; lowering
the target never produces negative heat or free cooling. Cooling is a
separate, capacity-limited path that only runs when the household explicitly
declared cooling capability.
"""
from __future__ import annotations

from typing import NamedTuple

from ...parameters.thermal.models import HouseholdThermalParams
from ...thermal.rc import required_heat_for_target_W


class IdealDemand(NamedTuple):
    heat_req_W: float      # signed requirement (negative = cooling needed)
    heat_W: float          # applied heating >= 0
    cool_W: float          # applied cooling >= 0
    capacity_limited: bool


def ideal_heating_demand_W(
    params: HouseholdThermalParams,
    t_C: float,
    t_out_C: float,
    q_gains_W: float,
    dt_s: float,
    target_C: float | None,
) -> IdealDemand:
    if target_C is None:
        return IdealDemand(0.0, 0.0, 0.0, False)
    req = required_heat_for_target_W(
        t_C, t_out_C, q_gains_W, params.ua_W_K, params.c_J_K, dt_s, target_C
    )
    cap = params.heating_capacity_W
    heat = max(0.0, req)
    limited = False
    if cap is not None and heat > cap:
        heat = cap
        limited = True
    cool = 0.0
    if req < 0.0 and params.cooling_enabled:
        cool_cap = params.cooling_capacity_W
        cool = -req
        if cool_cap is not None and cool > cool_cap:
            cool = cool_cap
            limited = True
    return IdealDemand(req, heat, cool, limited)
