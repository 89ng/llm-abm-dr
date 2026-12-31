"""P09 + state/checkpoint: household aggregation, shared capacity,
restore equivalence, cumulative state, determinism."""
from __future__ import annotations

import pytest
from ph_builders import (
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

from urban_energy.parameters.thermal import BuildingThermalParams
from urban_energy.thermal import ThermalBackend
from urban_energy.thermal.state import BackendState, HouseholdState


def test_fleet_energy_rounds_once_for_canonical_replay() -> None:
    households = {
        str(i): HouseholdState(t_air_C=20.0, cumulative_thermal_delivered_kWh=kwh)
        for i, kwh in enumerate((1.0, 2.0**-53, 2.0**-53))
    }
    for order in (households, dict(reversed(list(households.items())))):
        state = BackendState(households=order).to_next_state(modes={})
        assert state.cumulative_thermal_delivered_kWh == 1.0 + 2.0**-52


def test_multi_person_does_not_multiply_household_load() -> None:
    """P09: 3 occupants -> people heat x3, appliance load counted once."""
    hp = ideal_household(c_J_K=1.0e9, ua_W_K=0.0, capacity_W=0.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 20.0, "room_target_C": None}})
    r3 = be.step(be.state, 300, weather(20.0),
                 frame(hb_row("h1", present=3, sleeping=1, power_W=400.0)), None)
    be2 = make_backend(param_set([ideal_household(c_J_K=1.0e9, ua_W_K=0.0, capacity_W=0.0)]),
                       {"h1": {"t_air_C": 20.0, "room_target_C": None}})
    r1 = be2.step(be2.state, 300, weather(20.0),
                  frame(hb_row("h1", present=1, power_W=400.0)), None)
    g3 = r3.households[0].internal_and_solar_gain_W_avg
    g1 = r1.households[0].internal_and_solar_gain_W_avg
    # person heat delta exactly 2 * 90 W; appliance part identical
    assert g3 - g1 == pytest.approx(2 * 90.0)
    assert r3.households[0].non_hvac_electricity_kWh == pytest.approx(
        r1.households[0].non_hvac_electricity_kWh
    )


def test_shared_building_capacity_proportional_split() -> None:
    """P09: total emitter heat never exceeds the shared source capacity."""
    h1 = wcc_household("h1", capacity_W=None)
    h2 = wcc_household("h2", capacity_W=None)
    b = BuildingThermalParams(
        building_id="b1", wcc=default_wcc(),
        heating_capacity_W=2000.0, shared_heating_enabled=True,
    )
    be = make_backend(
        param_set([h1, h2], [b]),
        {"h1": {"t_air_C": 14.0, "room_target_C": 22.0},
         "h2": {"t_air_C": 14.0, "room_target_C": 22.0}},
    )
    r = be.step(be.state, 300, weather(-5.0),
                frame(hb_row("h1"), hb_row("h2")), hh_controls(h1=22.0, h2=22.0))
    total = sum(h.heating_delivered_W_avg for h in r.households)
    assert total <= 2000.0 + 1e-9
    assert all(h.capacity_limited for h in r.households)


def test_unverified_building_group_not_coupled() -> None:
    """Duplicate EGID without verified group: no capacity coupling."""
    h1 = wcc_household("h1", capacity_W=None)
    h2 = wcc_household("h2", capacity_W=None)
    b = BuildingThermalParams(
        building_id="b1", wcc=default_wcc(),
        heating_capacity_W=2000.0, shared_heating_enabled=False,
    )
    be = make_backend(
        param_set([h1, h2], [b]),
        {"h1": {"t_air_C": 14.0, "room_target_C": 22.0},
         "h2": {"t_air_C": 14.0, "room_target_C": 22.0}},
    )
    r = be.step(be.state, 300, weather(-5.0),
                frame(hb_row("h1"), hb_row("h2")), hh_controls(h1=22.0, h2=22.0))
    total = sum(h.heating_delivered_W_avg for h in r.households)
    assert total > 2000.0  # uncoupled: each draws freely


def test_checkpoint_restore_identical() -> None:
    """Mid-run checkpoint restore gives bitwise-identical continuation."""
    hp = wcc_household(mode=EquipmentMode.WCC_HYSTERESIS_TERMINAL)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())

    def run_to(n, state=None):
        be = ThermalBackend()
        be.reset(param_set([hp], [b]), state or
                 {"households": {"h1": {"t_air_C": 18.0, "room_target_C": 21.0}}})
        out = None
        for i in range(n):
            out = be.step(be.state, 300, weather(-2.0),
                          frame(hb_row("h1"), elapsed_s=i * 300), hh_controls(h1=21.0))
            be.commit(BackendState.from_next_state(out.next_state))
        return out, be

    full, _ = run_to(10)
    part, _be_part = run_to(5)
    snap_state = BackendState.from_next_state(part.next_state)
    cont, _ = run_to(5, {"state": snap_state.model_dump()})
    assert full.next_state.model_dump() == cont.next_state.model_dump()

    # also via the backend's own snapshot()/restore()
    _, be5 = run_to(5)
    snap = be5.snapshot()
    be6 = ThermalBackend()
    be6.reset(param_set([hp], [b]), {"households": {"h1": {"t_air_C": 0.0}}})
    be6.restore(snap)
    out = None
    for i in range(5, 10):
        out = be6.step(be6.state, 300, weather(-2.0),
                       frame(hb_row("h1"), elapsed_s=i * 300), hh_controls(h1=21.0))
        be6.commit(BackendState.from_next_state(out.next_state))
    assert out is not None
    assert full.next_state.model_dump() == out.next_state.model_dump()


def test_step_is_deterministic_pure_function() -> None:
    hp = ideal_household()
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 18.0, "room_target_C": 21.0}})
    st = be.state
    r1 = be.step(st, 300, weather(0.0), frame(hb_row("h1")), hh_controls(h1=21.0))
    r2 = be.step(st, 300, weather(0.0), frame(hb_row("h1")), hh_controls(h1=21.0))
    assert r1.model_dump() == r2.model_dump()
    # the input state object is not mutated by step
    assert st.households["h1"].t_air_C == 18.0
    assert st.elapsed_s == 0


def test_cumulative_state_survives_intervals() -> None:
    hp = ideal_household(capacity_W=1000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 10.0, "room_target_C": 30.0}})
    total = 0.0
    for i in range(4):
        r = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)),
                    hh_controls(h1=30.0))
        be.commit(BackendState.from_next_state(r.next_state))
        total += r.households[0].thermal_delivered_kWh
    ns = r.next_state
    assert ns.cumulative_thermal_delivered_kWh == pytest.approx(total)
    assert ns.elapsed_s == 1200
    hh = ns.households["h1"]
    assert hh.cumulative_thermal_delivered_kWh == pytest.approx(total)
    assert hh.cumulative_hvac_final_energy_kWh["electricity"] == pytest.approx(total)


def test_missing_behavior_row_flagged_not_crashed() -> None:
    hp = ideal_household()
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 20.0, "room_target_C": 20.0}})
    r = be.step(be.state, 300, weather(0.0), frame(), hh_controls(h1=20.0))
    assert "behavior_row_missing_zero_gains_assumed" in r.households[0].quality_flags


def test_missing_behavior_reject_policy() -> None:
    hp = ideal_household()
    ps = param_set([hp], missing_behavior_policy="reject")
    be = make_backend(ps, {"h1": {"t_air_C": 20.0, "room_target_C": 20.0}})
    with pytest.raises(ValueError, match="missing from behavior frame"):
        be.step(be.state, 300, weather(0.0), frame(), hh_controls(h1=20.0))
