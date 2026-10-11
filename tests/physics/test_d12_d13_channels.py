"""D12/D13 compliance: heating/cooling channel separation and tightened
action scope.

D12 — heating and cooling keep separate targets/capabilities; a heating-side
DR setback must never implicitly move the cooling threshold (asymmetric
responses are supported by separate channels, not by shared semantics).

D13 — only hold/setpoint/DR accept-decline-withdraw plus granted
terminal/WCC actions have physical effect; extended or unauthorized controls
are rejected or quality-flagged, never silently applied.
"""
from __future__ import annotations

import pytest

from conftest import (
    CONTRACT_VERSION,
    BuildingControl,
    BuildingThermalParams,
    EquipmentMode,
    HouseholdControl,
    TerminalParams,
    ValidatedControls,
    default_wcc,
    frame,
    hb_row,
    ideal_household,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.contracts.enums import ActionType
from urban_energy.thermal.backend import ThermalBackend
from urban_energy.thermal.state import BackendState


def _controls(**kwargs):
    return ValidatedControls(
        schema_version=CONTRACT_VERSION, run_id="t", tick_id=0, elapsed_s=0,
        snapshot_id="t:0", **kwargs,
    )


def _hh(res, hid="h1"):
    return next(h for h in res.households if h.household_id == hid)


def _cool_kwh(res, hid="h1"):
    return _hh(res, hid).cooling_removed_kWh or 0.0


def _heat_kwh(res, hid="h1"):
    return _hh(res, hid).thermal_delivered_kWh


def _flags(res, hid="h1"):
    return _hh(res, hid).quality_flags


def _frame1(hid="h1"):
    return frame(hb_row(hid, power_W=0.0))


def _cooling_params(**kw):
    hp = ideal_household(
        "h1", c_J_K=4.0e6, ua_W_K=150.0, capacity_W=8000.0,
        cooling=True, cooling_capacity_W=5000.0, building_id=None, **kw,
    )
    return param_set([hp])


def _state(t_air, target, cooling_target=None):
    h = {"t_air_C": t_air, "room_target_C": target}
    if cooling_target is not None:
        h["cooling_target_C"] = cooling_target
    return {"households": {"h1": h}, "buildings": {}}


# --- D12: channel separation ---------------------------------------------------


def test_heating_dr_setback_never_triggers_cooling():
    """The D12 hazard: cooling_enabled household, room ABOVE the DR-setback
    heating target — old single-target semantics would fire the AC. With a
    separate cooling setpoint nothing cools."""
    params = _cooling_params()
    be = ThermalBackend()
    be.reset(params, _state(24.0, 20.0, cooling_target=26.0))
    # heating-side DR: lower heating target 20 -> 18
    res = be.step(
        be.state, 300, weather(0.0), _frame1(),
        _controls(household_controls=[
            HouseholdControl(household_id="h1", room_target_C=18.0)
        ]),
    )
    assert _hh(res).thermal_delivered_kWh == 0.0
    assert _cool_kwh(res) == 0.0  # would be > 0 under shared-target semantics


def test_cooling_uses_own_setpoint_when_present():
    params = _cooling_params()
    be = ThermalBackend()
    # room 24 below cooling target 26: no cooling even with cooling_enabled
    be.reset(params, _state(24.0, 20.0, cooling_target=26.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(res) == 0.0
    # room 27 above cooling target 26: cooling runs (asymmetric band)
    be.reset(params, _state(27.0, 20.0, cooling_target=26.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(res) > 0.0
    assert _hh(res).unmet_cooling_K_end is not None


def test_legacy_single_setpoint_cooling_unchanged():
    """No cooling_target_C -> cooling falls back to room_target_C."""
    params = _cooling_params()
    be = ThermalBackend()
    be.reset(params, _state(24.0, 20.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(res) > 0.0  # room above single setpoint -> cools


def test_cooling_target_control_extra_persists():
    params = _cooling_params()
    be = ThermalBackend()
    be.reset(params, _state(24.0, 20.0))
    # resolver passes cooling target as a contract-allowed extra field
    hc = HouseholdControl.model_validate({
        "household_id": "h1", "cooling_target_C": 27.0,
    })
    res = be.step(be.state, 300, weather(0.0), _frame1(),
                  _controls(household_controls=[hc]))
    # room 24 < 27 -> no cooling this interval
    assert _cool_kwh(res) == 0.0
    # the setpoint persists in the authoritative next_state (round-trip)
    st2 = BackendState.coerce(res.next_state)
    assert st2.households["h1"].cooling_target_C == 27.0
    res2 = be.step(st2, 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(res2) == 0.0


def test_cooling_target_ignored_when_cooling_disabled():
    params = param_set([ideal_household(
        "h1", c_J_K=4.0e6, ua_W_K=150.0, capacity_W=8000.0,
        cooling=False, building_id=None,
    )])
    be = ThermalBackend()
    be.reset(params, _state(24.0, 20.0))
    hc = HouseholdControl.model_validate({
        "household_id": "h1", "cooling_target_C": 22.0,
    })
    res = be.step(be.state, 300, weather(0.0), _frame1(),
                  _controls(household_controls=[hc]))
    assert _cool_kwh(res) == 0.0
    assert "cooling_target_ignored_cooling_disabled" in _flags(res)


def test_inverted_targets_flagged():
    params = _cooling_params()
    be = ThermalBackend()
    # heating target 26 ABOVE cooling target 22 -> room between them demands
    # both channels; flagged as a pathological config, not silently applied
    be.reset(params, _state(24.0, 26.0, cooling_target=22.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(), None)
    assert "heating_cooling_simultaneous_targets_inverted" in _flags(res)


def test_jax_cooling_channel_parity():
    pytest.importorskip("jax")
    from urban_energy.thermal.jax_backend import JaxThermalBackend

    params = _cooling_params()
    st = _state(24.0, 20.0, cooling_target=26.0)
    cpu = ThermalBackend()
    jxb = JaxThermalBackend()
    cpu.reset(params, st)
    jxb.reset(params, st)
    rc = cpu.step(BackendState.coerce(st), 300, weather(0.0), _frame1(), None)
    rj = jxb.step(BackendState.coerce(st), 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(rc) == _cool_kwh(rj) == 0.0
    st = _state(28.0, 20.0, cooling_target=26.0)
    rc = cpu.step(BackendState.coerce(st), 300, weather(0.0), _frame1(), None)
    rj = jxb.step(BackendState.coerce(st), 300, weather(0.0), _frame1(), None)
    assert _cool_kwh(rj) == pytest.approx(_cool_kwh(rc), rel=1e-3)


def test_season_declared_on_parameter_set():
    params = _cooling_params()
    assert params.season == "winter"  # default declared context
    assert param_set([], season="summer").season == "summer"


# --- D13: action scope ---------------------------------------------------------


def test_extended_control_fields_flagged_not_applied():
    """fan/shading/window-style controls must have no physics effect and be
    quality-flagged (D13)."""
    params = _cooling_params()
    be = ThermalBackend()
    be.reset(params, _state(24.0, 20.0))
    hc = HouseholdControl.model_validate({
        "household_id": "h1", "fan_speed": 0.8, "shading_open": 0.3,
        "window_open": True, "clothing_level": 0.5,
    })
    res = be.step(be.state, 300, weather(0.0), _frame1(),
                  _controls(household_controls=[hc]))
    flags = _flags(res)
    for name in ("fan_speed", "shading_open", "window_open", "clothing_level"):
        assert f"unsupported_control_field_ignored:{name}" in flags
    # and no physics was applied: identical to a no-control step
    ref = ThermalBackend()
    ref.reset(params, _state(24.0, 20.0))
    ref_res = ref.step(ref.state, 300, weather(0.0), _frame1(), None)
    assert _hh(res).temperature_end_C == _hh(ref_res).temperature_end_C


def test_household_level_wcc_offset_flagged():
    hp = wcc_household("h1", mode=EquipmentMode.WCC_FIXED_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    params = param_set([hp], [b])
    be = ThermalBackend()
    be.reset(params, _state(14.0, 20.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(),
                  _controls(household_controls=[
                      HouseholdControl(household_id="h1", wcc_offset_K=5.0)
                  ]))
    assert "household_wcc_offset_ignored_use_building_control" in _flags(res)


def test_unknown_household_or_building_rejected():
    params = _cooling_params()
    be = ThermalBackend()
    be.reset(params, _state(14.0, 20.0))
    with pytest.raises(ValueError, match="unknown household"):
        be.step(be.state, 300, weather(0.0), _frame1(),
                _controls(household_controls=[
                    HouseholdControl(household_id="ghost", room_target_C=20.0)
                ]))
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    hp = wcc_household("h1", mode=EquipmentMode.WCC_FIXED_TERMINAL)
    be2 = ThermalBackend()
    be2.reset(param_set([hp], [b]), _state(14.0, 20.0))
    with pytest.raises(ValueError, match="unknown building"):
        be2.step(be2.state, 300, weather(0.0), _frame1(),
                 _controls(building_controls=[
                     BuildingControl(building_id="ghost", wcc_offset_K=1.0)
                 ]))


def test_terminal_opening_ignored_on_ideal_mode():
    """ideal_room_tracking has no terminal to override — even if a (mis-)
    configured manual_terminal_override flag exists, no effect + flag."""
    params = param_set([ideal_household(
        "h1", c_J_K=4.0e6, ua_W_K=150.0, capacity_W=8000.0,
        building_id=None,
        terminal=TerminalParams(manual_terminal_override=True),
    )])
    be = ThermalBackend()
    be.reset(params, _state(14.0, 20.0))
    res = be.step(be.state, 300, weather(0.0), _frame1(),
                  _controls(household_controls=[
                      HouseholdControl(household_id="h1", terminal_opening=0.5)
                  ]))
    assert "terminal_opening_ignored_no_capability" in _flags(res)
    assert be.state is not None
    assert BackendState.coerce(res.next_state).households[
        "h1"
    ].manual_opening is None


def test_capabilities_grant_scope():
    """D13: capabilities expose only hold/setpoint/terminal/wcc paths."""
    h_ideal = ideal_household("i", building_id=None)
    h_fixed = wcc_household("f", mode=EquipmentMode.WCC_FIXED_TERMINAL)
    h_prop = wcc_household(
        "p", mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL,
        manual_override=True,
    )
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc(),
                              wcc_offset_allowed=True)
    b2 = BuildingThermalParams(building_id="b2")
    params = param_set([h_ideal, h_fixed, h_prop], [b, b2])
    caps = params.capabilities()
    allowed_all = {
        a for acts in caps.household_actions.values() for a in acts
    } | {a for acts in caps.building_actions.values() for a in acts}
    forbidden = {
        ActionType.CHANGE_CLOTHING, ActionType.OPEN_WINDOW,
        ActionType.DEFER_APPLIANCE,
    }
    assert allowed_all.isdisjoint(forbidden)
    # terminal only where a WCC terminal + override exists
    assert ActionType.REQUEST_TERMINAL_OPENING not in caps.household_actions["i"]
    assert ActionType.REQUEST_TERMINAL_OPENING not in caps.household_actions["f"]
    assert ActionType.REQUEST_TERMINAL_OPENING in caps.household_actions["p"]
    # setpoint only where effective
    assert ActionType.REQUEST_LOCAL_SETPOINT in caps.household_actions["i"]
    assert ActionType.REQUEST_LOCAL_SETPOINT not in caps.household_actions["f"]
    # wcc offset only where authorized
    assert caps.building_actions["b1"] == [ActionType.REQUEST_WCC_OFFSET]
    assert caps.building_actions["b2"] == []
