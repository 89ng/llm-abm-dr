"""ideal_room_tracking equipment mode.

Heat required to bring the room to its target by the end of the interval,
clipped to [0, capacity]. Insufficient capacity leaves unmet demand; lowering
the target never produces negative heat or free cooling. Cooling is a
separate, capacity-limited path that only runs when the household explicitly
declared cooling capability.

D12 (heating/cooling channel separation): the cooling path has its OWN
setpoint ``cooling_target_C`` (state field, distinct from the heating
``room_target_C``). When no cooling target is given it falls back to the
heating target — preserving the pre-D12 single-setpoint behaviour. A
heating-side DR setback (lowering ``room_target_C``) can therefore never
implicitly move the cooling threshold and trigger cooling energy.
"""
from __future__ import annotations

from typing import NamedTuple

from ...parameters.thermal.models import HouseholdThermalParams
from ...thermal.rc import required_heat_for_target_W


class IdealDemand(NamedTuple):
    heat_req_W: float      # signed heating requirement (negative = none needed)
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
    *,
    cooling_target_C: float | None = None,
) -> IdealDemand:
    if target_C is None:
        req = 0.0
    else:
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
    # separate cooling threshold; falls back to the heating target for
    # backwards compatibility when no explicit cooling setpoint exists
    ct = cooling_target_C if cooling_target_C is not None else target_C
    if ct is not None and params.cooling_enabled:
        req_c = required_heat_for_target_W(
            t_C, t_out_C, q_gains_W, params.ua_W_K, params.c_J_K, dt_s, ct
        )
        cool = max(0.0, -req_c)
        cool_cap = params.cooling_capacity_W
        if cool_cap is not None and cool > cool_cap:
            cool = cool_cap
            limited = True
    return IdealDemand(req, heat, cool, limited)
