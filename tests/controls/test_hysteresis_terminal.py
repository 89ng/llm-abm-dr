"""P07: wcc_hysteresis_terminal — deadband keeps latch, state persists and
restores through checkpoints; target-change rule is configurable."""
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
from urban_energy.controls.equipment.wcc_terminals import hysteresis_update
from urban_energy.parameters.thermal import (
    BuildingThermalParams,
    TerminalLatchRule,
    TerminalParams,
)
from urban_energy.thermal import ThermalBackend
from urban_energy.thermal.state import BackendState


def test_latch_rules() -> None:
    t = TerminalParams(half_band_K=0.5)
    # below lower edge -> open
    assert hysteresis_update(False, 19.0, 20.0, t) is True
    # above upper edge -> closed
    assert hysteresis_update(True, 21.0, 20.0, t) is False
    # inside deadband -> keep previous
    assert hysteresis_update(True, 20.0, 20.0, t) is True
    assert hysteresis_update(False, 20.4, 20.0, t) is False
    # at the edges (inclusive)
    assert hysteresis_update(False, 19.5, 20.0, t) is True
    assert hysteresis_update(True, 20.5, 20.0, t) is False


def test_deadband_holds_state_in_backend() -> None:
    """Latch opened while cold stays open through the deadband (no chatter)."""
    hp = wcc_household(mode=EquipmentMode.WCC_HYSTERESIS_TERMINAL,
                     half_band_K=0.5)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": 17.0, "room_target_C": 20.0}})
    outs = []
    for i in range(12):
        r = be.step(be.state, 300, weather(-5.0),
                    frame(hb_row("h1", power_W=0.0), elapsed_s=i * 300),
                    hh_controls(h1=20.0))
        outs.append(r.households[0])
    ns_latch = r.next_state.households["h1"].terminal_latch
    assert ns_latch is True  # opened while cold, still in/at deadband region
    # heat is either full-on or off — never an intermediate opening
    assert outs[-1].terminal_opening_end in (0.0, 1.0)


def test_latch_persists_and_restores() -> None:
    hp = wcc_household(mode=EquipmentMode.WCC_HYSTERESIS_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    ps = param_set([hp], [b])

    def run(n, init=None):
        be = ThermalBackend()
        be.reset(ps, init or {"households": {"h1": {"t_air_C": 16.0, "room_target_C": 20.0}}})
        last = None
        for i in range(n):
            last = be.step(be.state, 300, weather(-5.0),
                           frame(hb_row("h1", power_W=0.0)), hh_controls(h1=20.0))
            be.commit(BackendState.from_next_state(last.next_state))
        return last

    full = run(8)
    part = run(4)
    latch_at_4 = part.next_state.households["h1"].terminal_latch
    assert latch_at_4 is True
    cont = run(4, {"state": BackendState.from_next_state(part.next_state).model_dump()})
    assert cont.next_state.model_dump() == full.next_state.model_dump()


def test_target_change_rule_configurable() -> None:
    t_re = TerminalParams(half_band_K=0.5, on_target_change=TerminalLatchRule.REEVALUATE)
    t_open = TerminalParams(half_band_K=0.5, on_target_change=TerminalLatchRule.RESET_TO_OPEN)
    t_hold = TerminalParams(half_band_K=0.5, on_target_change=TerminalLatchRule.HOLD)
    # inside the new deadband, closed latch + target_changed:
    assert hysteresis_update(False, 20.0, 20.0, t_re, target_changed=True) is False
    assert hysteresis_update(False, 20.0, 20.0, t_open, target_changed=True) is True
    assert hysteresis_update(True, 20.0, 20.0, t_hold, target_changed=True) is True


def test_hysteresis_differs_from_proportional() -> None:
    """Same conditions: hysteresis bang-bang heat vs proportional partial."""
    hp_h = wcc_household("h", mode=EquipmentMode.WCC_HYSTERESIS_TERMINAL)
    hp_p = wcc_household("h", mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    outs = {}
    for mode, hp in (("hyst", hp_h), ("prop", hp_p)):
        be = make_backend(param_set([hp], [b]),
                          {"h": {"t_air_C": 19.5, "room_target_C": 20.0}})
        r = be.step(be.state, 300, weather(-5.0), frame(hb_row("h", power_W=0.0)),
                    hh_controls(h=20.0))
        outs[mode] = r.households[0]
    assert outs["hyst"].terminal_opening_end in (0.0, 1.0)
    assert 0.0 < outs["prop"].terminal_opening_end < 1.0
