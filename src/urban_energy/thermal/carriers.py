"""Split delivered thermal energy into final energy per carrier.

* electricity / gas / oil / district / biomass / other / unknown are separate
  columns; ``unknown`` is never treated as electric resistance and stays out
  of any "grid savings" number;
* composite systems require explicit shares (enforced upstream in mapping);
* cooling electricity is counted exactly once, under hvac_final_energy —
  never in non-HVAC electricity.
"""
from __future__ import annotations

from ..contracts.enums import CarrierKind
from ..contracts.step_result import CarrierEnergy
from ..parameters.thermal.models import HouseholdThermalParams


def final_energy_kWh(
    params: HouseholdThermalParams,
    heating_delivered_kWh: float,
    cooling_removed_kWh: float,
    t_out_C: float,
    t_supply_C: float | None = None,
) -> CarrierEnergy:
    totals = {c: 0.0 for c in CarrierKind}
    if heating_delivered_kWh > 0.0:
        for comp in params.carriers:
            share_kWh = heating_delivered_kWh * comp.share
            totals[comp.carrier] += comp.final_energy_for_heat_kWh(
                share_kWh, t_out_C, t_supply_C
            )
    if cooling_removed_kWh > 0.0:
        # cooling only runs when the household declared cooling_enabled; its
        # electricity lands in the HVAC column exactly once.
        totals[CarrierKind.ELECTRICITY] += (
            cooling_removed_kWh / params.cooling_cop
        )
    return CarrierEnergy(**{c.value: totals[c] for c in CarrierKind})
