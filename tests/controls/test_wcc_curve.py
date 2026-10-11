"""WCC supply curve: clip, offset plumbing, and the permission path (P05)."""
from __future__ import annotations

import pytest

from ctl_builders import (
    EquipmentMode,
    bld_controls,
    default_wcc,
    frame,
    hb_row,
    hh_controls,
    make_backend,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.contracts import BuildingControl, ValidatedControls
from urban_energy.parameters.thermal import BuildingThermalParams, WccParams


def test_supply_curve_clip() -> None:
    wcc = default_wcc()
    # T_out = T_ref -> supply = ref
    assert wcc.supply_temperature_C(0.0) == pytest.approx(45.0)
    # colder outside -> higher supply (slope 1.2)
    assert wcc.supply_temperature_C(-10.0) == pytest.approx(45.0 + 12.0)
    # clipped at max
    assert wcc.supply_temperature_C(-50.0) == pytest.approx(65.0)
    # warm outside -> clipped at min
    assert wcc.supply_temperature_C(30.0) == pytest.approx(25.0)
    # offset shifts the curve before clipping
    assert wcc.supply_temperature_C(0.0, 5.0) == pytest.approx(50.0)
    assert wcc.supply_temperature_C(0.0, -30.0) == pytest.approx(25.0)


def test_offset_applied_only_when_building_allows() -> None:
    """P05: an authorized building-level offset moves the supply temperature;
    the same request on a building without the capability is ignored."""
    hp = wcc_household(mode=EquipmentMode.WCC_FIXED_TERMINAL, fixed_opening=1.0,
                       capacity_W=None)
    b_ok = BuildingThermalParams(building_id="b1", wcc=default_wcc(),
                                 wcc_offset_allowed=True)
    be = make_backend(param_set([hp], [b_ok]),
                      {"h1": {"t_air_C": 18.0, "room_target_C": 20.0}})

    r0 = be.step(be.state, 300, weather(0.0), frame(hb_row("h1")), bld_controls("b1", 0.0))
    r_off = None
    be2 = make_backend(param_set([hp], [b_ok]),
                       {"h1": {"t_air_C": 18.0, "room_target_C": 20.0}})
    r_off = be2.step(be2.state, 300, weather(0.0), frame(hb_row("h1")),
                     bld_controls("b1", 10.0))
    # +10K offset -> supply 45+10=55 -> more heat
    q0 = r0.households[0].heating_delivered_W_avg
    q1 = r_off.households[0].heating_delivered_W_avg
    assert q1 > q0
    assert r_off.households[0].supply_temperature_C == pytest.approx(55.0)

    b_no = BuildingThermalParams(building_id="b1", wcc=default_wcc(),
                                 wcc_offset_allowed=False)
    be3 = make_backend(param_set([hp], [b_no]),
                       {"h1": {"t_air_C": 18.0, "room_target_C": 20.0}})
    r3 = be3.step(be3.state, 300, weather(0.0), frame(hb_row("h1")),
                  bld_controls("b1", 10.0))
    assert "wcc_offset_ignored_no_capability" in r3.households[0].quality_flags
    assert r3.households[0].heating_delivered_W_avg == pytest.approx(q0)


def test_outdoor_cutoff_stops_heating() -> None:
    wcc = default_wcc(outdoor_cutoff_C=16.0)
    hp = wcc_household(mode=EquipmentMode.WCC_FIXED_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=wcc)
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": 18.0, "room_target_C": 21.0}})
    r = be.step(be.state, 300, weather(20.0), frame(hb_row("h1")), None)
    assert r.households[0].heating_delivered_W_avg == 0.0
