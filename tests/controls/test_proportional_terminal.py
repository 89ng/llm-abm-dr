"""P06: wcc_proportional_terminal — intermediate openings, saturation,
opening != power fraction."""
from __future__ import annotations

import pytest

from ctl_builders import (
    EquipmentMode,
    default_wcc,
    frame,
    hb_row,
    hh_controls,
    make_backend,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.controls.equipment.emitter import emitter_heat
from urban_energy.controls.equipment.wcc_terminals import proportional_opening
from urban_energy.parameters.thermal import BuildingThermalParams, TerminalParams


def test_opening_function_shape() -> None:
    t = TerminalParams(proportional_band_K=2.0, close_offset_K=0.0)
    # u = clip((T_close - T_proxy)/band, 0, 1), T_close = target
    assert proportional_opening(18.0, 20.0, t) == pytest.approx(1.0)   # saturated
    assert proportional_opening(19.5, 20.0, t) == pytest.approx(0.25)  # intermediate
    assert proportional_opening(20.0, 20.0, t) == pytest.approx(0.0)   # closed
    assert proportional_opening(22.0, 20.0, t) == pytest.approx(0.0)
    # close_offset shifts the fully-closed point
    t2 = TerminalParams(proportional_band_K=2.0, close_offset_K=1.0)
    assert proportional_opening(20.5, 20.0, t2) == pytest.approx(0.25)


def _run(t0, target, steps=1, **kw):
    hp = wcc_household(mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL, **kw)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": t0, "room_target_C": target}})
    last = None
    for i in range(steps):
        last = be.step(be.state, 300, weather(-5.0), frame(hb_row("h1", power_W=0.0)),
                       hh_controls(h1=target))
    return last.households[0]


def test_intermediate_opening_occurs() -> None:
    """Room just below target -> 0 < u < 1 (intermediate, not bang-bang)."""
    h = _run(19.9, 20.0, band_K=2.0)
    u = h.terminal_opening_end
    assert u is not None and 0.0 < u < 1.0


def test_saturation_regions() -> None:
    cold = _run(10.0, 20.0)
    assert cold.terminal_opening_end == pytest.approx(1.0)
    warm = _run(25.0, 20.0)
    assert warm.terminal_opening_end == pytest.approx(0.0)
    assert warm.heating_delivered_W_avg == 0.0


def test_opening_is_not_power_fraction() -> None:
    """Emitter effectiveness makes Q(u) non-linear in u."""
    hp = wcc_household(mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    e = hp.emitter
    q_full = emitter_heat(e, 1.0, 45.0, 18.0).q_W
    q_half = emitter_heat(e, 0.5, 45.0, 18.0).q_W
    assert q_half / q_full > 0.5  # sub-linear effectiveness curve
    assert q_half / q_full != pytest.approx(0.5, abs=0.05)


def test_proportional_tracks_target_asymptotically() -> None:
    """Continuous feedback settles near the target (unlike fixed terminal)."""
    h = _run(15.0, 20.0, steps=48)
    assert h.temperature_end_C == pytest.approx(20.0, abs=0.6)


def test_local_target_changes_response() -> None:
    """The proportional terminal reacts to the accepted local target (it is
    the mechanism's input), unlike the fixed terminal."""
    low = _run(15.0, 18.0, steps=24)
    high = _run(15.0, 23.0, steps=24)
    assert high.temperature_end_C > low.temperature_end_C + 1.0
