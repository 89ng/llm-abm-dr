"""P05: wcc_fixed_terminal — no automatic room regulation, no hidden ideal
control, unauthorized local targets do nothing."""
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
from urban_energy.contracts import HouseholdControl, ValidatedControls, CONTRACT_VERSION
from urban_energy.parameters.thermal import BuildingThermalParams
from urban_energy.controls.equipment.emitter import emitter_heat


def _fixed_be(**kw):
    hp = wcc_household(mode=EquipmentMode.WCC_FIXED_TERMINAL, **kw)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": 18.0, "room_target_C": 24.0}})
    return be, hp


def test_local_target_does_nothing() -> None:
    """A (hypothetically forwarded) local setpoint on a fixed terminal changes
    neither heat nor temperature — the device has no room feedback."""
    be, _ = _fixed_be()
    r_a = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)),
                  hh_controls(h1=18.0))
    be2, _ = _fixed_be()
    r_b = be2.step(be2.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)),
                   hh_controls(h1=35.0))
    assert r_a.households[0].heating_delivered_W_avg == pytest.approx(
        r_b.households[0].heating_delivered_W_avg
    )
    assert r_a.households[0].temperature_end_C == pytest.approx(
        r_b.households[0].temperature_end_C
    )
    assert "local_target_ignored_wcc_fixed_terminal" in r_a.households[0].quality_flags


def test_fixed_heat_matches_emitter_physics_only() -> None:
    """Heat equals the emitter model at the fixed opening — nothing chases
    the room target."""
    be, hp = _fixed_be(fixed_opening=0.6)
    r = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)),
                hh_controls(h1=24.0))
    # supply = 45 + 1.2*(0-0) = 45; emitter at opening 0.6
    expected = emitter_heat(hp.emitter, 0.6, 45.0, 18.0).q_W
    # first 60s substep demand before capacity clip
    assert r.households[0].heating_delivered_W_avg <= expected + 1e-9
    assert r.households[0].supply_temperature_C == pytest.approx(45.0)


def test_zero_flow_zero_heat() -> None:
    e = emitter_heat(
        wcc_household().emitter.model_copy(update={"max_flow_kg_s": 0.0}),
        1.0, 60.0, 18.0,
    )
    assert e.q_W == 0.0
    assert e.t_return_C == 60.0
    be, _ = _fixed_be(fixed_opening=0.0)
    r = be.step(be.state, 300, weather(-5.0), frame(hb_row("h1", power_W=0.0)), None)
    assert r.households[0].heating_delivered_W_avg == 0.0


def test_cold_room_does_not_open_valve() -> None:
    """No automatic regulation: cold room keeps the same fixed opening."""
    be, _ = _fixed_be(fixed_opening=0.4)
    r_cold = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)), None)
    be2, _ = _fixed_be(fixed_opening=0.4)
    # start the second one much colder — opening is still 0.4
    be2._state.households["h1"].t_air_C = 10.0
    r_colder = be2.step(be2.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)), None)
    assert r_cold.households[0].terminal_opening_end == pytest.approx(0.4)
    assert r_colder.households[0].terminal_opening_end == pytest.approx(0.4)


def test_manual_override_when_capability_declared() -> None:
    """An explicit manual valve action persists between human actions — and
    only when the capability was declared."""
    hp = wcc_household(mode=EquipmentMode.WCC_FIXED_TERMINAL,
                       manual_override=True)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": 18.0, "room_target_C": 20.0}})
    ctrl = ValidatedControls(
        schema_version=CONTRACT_VERSION, run_id="t", tick_id=0, elapsed_s=0,
        snapshot_id="s", household_controls=[
            HouseholdControl(household_id="h1", terminal_opening=0.2)],
    )
    r = be.step(be.state, 300, weather(0.0), frame(hb_row("h1")), ctrl)
    assert r.households[0].terminal_opening_end == pytest.approx(0.2)
    # persists into the next interval without a new control
    r2 = be.step(r.next_state, 300, weather(0.0), frame(hb_row("h1")), None)
    assert r2.households[0].terminal_opening_end == pytest.approx(0.2)

    # without the capability the same control is ignored + flagged
    hp2 = wcc_household(mode=EquipmentMode.WCC_FIXED_TERMINAL,
                        manual_override=False)
    be2 = make_backend(param_set([hp2], [b]),
                       {"h1": {"t_air_C": 18.0, "room_target_C": 20.0}})
    r3 = be2.step(be2.state, 300, weather(0.0), frame(hb_row("h1")), ctrl)
    assert r3.households[0].terminal_opening_end == pytest.approx(0.6)
    assert "terminal_opening_ignored_no_capability" in r3.households[0].quality_flags
