"""P03: energy-balance residual consistent with the integration scheme.

Residual tolerance: |residual| <= 1e-6 * max(1 J, |dU|, |integral Q dt|).
"""
from __future__ import annotations

import pytest

from ph_builders import (
    EquipmentMode,
    bld_controls,
    default_wcc,
    frame,
    hb_row,
    hh_controls,
    ideal_household,
    make_backend,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.parameters.thermal import BuildingThermalParams
from urban_energy.contracts.base import J_PER_KWH


def _tol(h) -> float:
    return 1e-6 * max(
        1.0,
        abs(h.storage_change_J or 0.0),
        abs((h.heating_delivered_W_avg or 0.0) * 300.0),
        abs((h.envelope_heat_W_avg or 0.0) * 300.0),
    )


def test_ideal_mode_energy_balance() -> None:
    hp = ideal_household(capacity_W=3500.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 15.0, "room_target_C": 21.0}})
    for i in range(6):
        r = be.step(be.state, 300, weather(-3.0, 150.0),
                    frame(hb_row("h1", present=2, power_W=250.0), elapsed_s=i * 300),
                    hh_controls(h1=21.0))
        h = r.households[0]
        assert abs(h.energy_balance_residual_J) <= _tol(h)


def test_wcc_substepped_energy_balance() -> None:
    """Substepped room-dependent equipment still balances exactly."""
    hp = wcc_household(mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]), {"h1": {"t_air_C": 16.0, "room_target_C": 21.0}})
    for i in range(12):
        r = be.step(be.state, 300, weather(-5.0, 100.0),
                    frame(hb_row("h1", present=1, power_W=100.0), elapsed_s=i * 300),
                    hh_controls(h1=21.0))
        h = r.households[0]
        assert abs(h.energy_balance_residual_J) <= _tol(h)


def test_shared_building_energy_balance() -> None:
    """Allocation under shared capacity does not create energy."""
    h1 = wcc_household("h1", capacity_W=None)
    h2 = wcc_household("h2", capacity_W=None)
    b = BuildingThermalParams(
        building_id="b1", wcc=default_wcc(),
        heating_capacity_W=3000.0, shared_heating_enabled=True,
        wcc_offset_allowed=True,
    )
    be = make_backend(
        param_set([h1, h2], [b]),
        {"h1": {"t_air_C": 15.0, "room_target_C": 22.0},
         "h2": {"t_air_C": 17.0, "room_target_C": 22.0}},
    )
    for i in range(8):
        r = be.step(
            be.state, 300, weather(-5.0),
            frame(hb_row("h1"), hb_row("h2"), elapsed_s=i * 300),
            hh_controls(h1=22.0, h2=22.0),
        )
        for h in r.households:
            assert abs(h.energy_balance_residual_J) <= _tol(h)
        total_heat = sum(h.heating_delivered_W_avg for h in r.households)
        assert total_heat <= 3000.0 + 1e-9
