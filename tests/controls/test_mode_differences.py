"""Cross-mode evidence: the four equipment modes produce measurably
different mechanisms on identical households/weather/occupancy."""
from __future__ import annotations

import pytest

from ctl_builders import (
    EquipmentMode,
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
from urban_energy.contracts.enums import EquipmentMode
from urban_energy.parameters.thermal import BuildingThermalParams


def _run(mode: EquipmentMode, hours: float = 4.0, t0: float = 15.0):
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    if mode == EquipmentMode.IDEAL_ROOM_TRACKING:
        hp = ideal_household(capacity_W=8000.0)
    else:
        hp = wcc_household(mode=mode, capacity_W=8000.0)
    be = make_backend(param_set([hp], [b]), {"h1": {"t_air_C": t0, "room_target_C": 20.0}})
    n = int(hours * 3600 / 300)
    last = None
    for i in range(n):
        last = be.step(be.state, 300, weather(-5.0, 0.0),
                       frame(hb_row("h1", power_W=0.0), elapsed_s=i * 300),
                       hh_controls(h1=20.0))
    return last.households[0]


def test_four_modes_mechanisms_differ() -> None:
    out = {m: _run(m) for m in EquipmentMode}

    # ideal hits the target exactly; WCC modes do not chase it
    assert out[EquipmentMode.IDEAL_ROOM_TRACKING].temperature_end_C == pytest.approx(20.0, abs=1e-6)

    fixed = out[EquipmentMode.WCC_FIXED_TERMINAL]
    prop = out[EquipmentMode.WCC_PROPORTIONAL_TERMINAL]
    hyst = out[EquipmentMode.WCC_HYSTERESIS_TERMINAL]

    # fixed terminal: no room feedback -> steady offset determined by emitter
    assert fixed.terminal_opening_end == pytest.approx(0.6)
    assert abs(fixed.temperature_end_C - 20.0) > 0.3

    # proportional settles near the target via intermediate openings
    assert 0.0 < prop.terminal_opening_end < 1.0
    assert abs(prop.temperature_end_C - 20.0) < 2.0

    # hysteresis bang-bang: opening saturated, temperature oscillates
    assert hyst.terminal_opening_end in (0.0, 1.0)

    # the four equilibrium temperatures are not all equal
    temps = [out[m].temperature_end_C for m in EquipmentMode]
    assert max(temps) - min(temps) > 0.5


def test_fixed_terminal_ignores_room_temperature_trajectory() -> None:
    """Fixed terminal heat is independent of where the room started."""
    r1 = _run(EquipmentMode.WCC_FIXED_TERMINAL, hours=1.0, t0=10.0)
    r2 = _run(EquipmentMode.WCC_FIXED_TERMINAL, hours=1.0, t0=19.0)
    # first-step heat differs (larger dT across emitter) but steady opening same
    assert r1.terminal_opening_end == r2.terminal_opening_end == pytest.approx(0.6)
