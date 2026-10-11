"""P04: capacity limits, unmet demand, no negative heat / free cooling."""
from __future__ import annotations

import pytest

from ph_builders import (
    frame,
    hb_row,
    hh_controls,
    ideal_household,
    make_backend,
    param_set,
    weather,
)


def test_capacity_shortfall_keeps_unmet() -> None:
    """Unreachable target: no jump to target, unmet reported, capped at cap."""
    hp = ideal_household(c_J_K=1.0e7, ua_W_K=100.0, capacity_W=500.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 10.0, "room_target_C": 24.0}})
    r = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)), hh_controls(h1=24.0))
    h = r.households[0]
    assert h.heating_delivered_W_avg == pytest.approx(500.0)
    assert h.capacity_limited
    assert h.temperature_end_C < 24.0
    assert h.unmet_target_K_end == pytest.approx(24.0 - h.temperature_end_C)


def test_lowering_target_never_cools() -> None:
    """Dropping the target yields zero heat, not negative heat: the room only
    decays through the envelope."""
    hp = ideal_household(c_J_K=1.0e6, ua_W_K=100.0, capacity_W=5000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 24.0, "room_target_C": 18.0}})
    r = be.step(be.state, 300, weather(5.0), frame(hb_row("h1", power_W=0.0)), hh_controls(h1=18.0))
    h = r.households[0]
    assert h.heating_delivered_W_avg == pytest.approx(0.0)
    assert h.cooling_removed_W_avg == pytest.approx(0.0)
    # free decay toward T_out=5, bounded below by start temp minus envelope loss
    assert 18.0 < h.temperature_end_C < 24.0


def test_no_free_cooling_without_capability() -> None:
    """Above-target room without cooling capability -> heat 0, cool 0."""
    hp = ideal_household(capacity_W=5000.0, cooling=False)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 25.0, "room_target_C": 20.0}})
    r = be.step(be.state, 300, weather(30.0), frame(hb_row("h1", power_W=0.0)), hh_controls(h1=20.0))
    h = r.households[0]
    assert h.heating_delivered_W_avg == 0.0
    assert h.cooling_removed_W_avg == 0.0
    # T_out above room -> passive warming, but no active cooling
    assert h.temperature_end_C > 25.0


def test_cooling_only_with_explicit_capability() -> None:
    hp = ideal_household(capacity_W=5000.0, cooling=True, cooling_capacity_W=1000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 26.0, "room_target_C": 21.0}})
    r = be.step(be.state, 300, weather(35.0), frame(hb_row("h1", power_W=0.0)), hh_controls(h1=21.0))
    h = r.households[0]
    assert h.cooling_removed_W_avg == pytest.approx(1000.0)
    assert h.heating_delivered_W_avg == 0.0
    assert h.capacity_limited
    # cooling electricity lands in HVAC column once, not in non-HVAC
    assert h.hvac_final_energy_kWh.electricity == pytest.approx(
        1000.0 * 300 / 3.6e6 / 3.0  # default cooling_cop=3.0
    )
    assert h.non_hvac_electricity_kWh == pytest.approx(0.0)


def test_no_simultaneous_heat_and_cool() -> None:
    hp = ideal_household(capacity_W=5000.0, cooling=True, cooling_capacity_W=5000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 19.0, "room_target_C": 21.0}})
    r = be.step(be.state, 300, weather(0.0), frame(hb_row("h1", power_W=0.0)), hh_controls(h1=21.0))
    h = r.households[0]
    assert not (h.heating_delivered_W_avg > 0 and h.cooling_removed_W_avg > 0)
