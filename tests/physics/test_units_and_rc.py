"""P01/P02: units and analytic 1R1C against closed-form references."""
from __future__ import annotations

import math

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
from urban_energy.contracts.base import J_PER_KWH
from urban_energy.thermal.rc import required_heat_for_target_W, step_1r1c

TOL_C = 1e-6


def test_kilowatt_hour_unit() -> None:
    """P01: 1000 W sustained for 3600 s delivers exactly 1 kWh."""
    hp = ideal_household(c_J_K=1.0e12, ua_W_K=0.0, capacity_W=1000.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": 10.0, "room_target_C": 30.0}})
    # huge C + unreachable target -> capacity-limited constant 1000 W
    r = be.step(be.state, 3600, weather(0.0), frame(hb_row("h1", present=0, power_W=0.0)), None)
    h = r.households[0]
    assert h.heating_delivered_W_avg == pytest.approx(1000.0)
    assert h.thermal_delivered_kWh == pytest.approx(1.0, abs=1e-12)
    assert h.capacity_limited


def test_wh_per_K_to_J_per_K() -> None:
    """P01: legacy Wh/K input converts via x3600 at the mapping boundary."""
    from urban_energy.parameters.thermal import household_params_from_row

    row = {
        "household_id": "hx",
        "floor_area_m2": "100",
        "qb_thermal_specific_capacity_Wh_m2_K": "90",
        "qb_thermal_transmittance_signature_kW_m2_K": "0.002",
        "qb_power_heating_signature_kW": "5",
        "qb_source_heating": "Gas",
        "qb_egid": "42",
    }
    p = household_params_from_row(row)
    assert p.c_J_K == pytest.approx(90.0 * 100.0 * 3600.0)
    assert p.ua_W_K == pytest.approx(0.002 * 1000.0 * 100.0)
    assert p.heating_capacity_W == pytest.approx(5000.0)


def test_free_decay_analytic() -> None:
    """P02: unforced decay matches the closed-form exponential to 1e-6 C."""
    T0, T_out, UA, C = 25.0, 10.0, 100.0, 1.0e6
    for dt in (60, 300, 600, 900):
        r = step_1r1c(T0, T_out, 0.0, UA, C, float(dt))
        expected = T_out + (T0 - T_out) * math.exp(-UA / C * dt)
        assert r.t_end_C == pytest.approx(expected, abs=TOL_C)


def test_constant_source_analytic() -> None:
    """P02: constant gains + heat match T_inf + (T0-T_inf)e^{-a dt}."""
    T0, T_out, UA, C, Q = 12.0, -5.0, 80.0, 2.0e6, 2500.0
    for dt in (60, 300, 600, 900, 3600):
        r = step_1r1c(T0, T_out, Q, UA, C, float(dt))
        t_inf = T_out + Q / UA
        expected = t_inf + (T0 - t_inf) * math.exp(-UA / C * dt)
        assert r.t_end_C == pytest.approx(expected, abs=TOL_C)


def test_zero_ua_limit_is_linear_and_stable() -> None:
    """P02: UA=0 edge integrates linearly without blowing up."""
    r = step_1r1c(20.0, 0.0, 1000.0, 0.0, 3.6e6, 900.0)
    assert r.t_end_C == pytest.approx(20.0 + 1000.0 * 900.0 / 3.6e6, abs=TOL_C)
    assert r.envelope_int_J == 0.0
    r2 = step_1r1c(20.0, -40.0, 0.0, 0.0, 3.6e6, 900.0)
    assert r2.t_end_C == pytest.approx(20.0, abs=TOL_C)


def test_backend_free_decay_matches_closed_form() -> None:
    """P02 end-to-end: ideal household with no target decays analytically."""
    UA, C, T0, T_out = 100.0, 1.0e6, 25.0, 10.0
    hp = ideal_household(c_J_K=C, ua_W_K=UA, capacity_W=0.0)
    be = make_backend(param_set([hp]), {"h1": {"t_air_C": T0, "room_target_C": None}})
    for i, dt in enumerate((300, 600, 900)):
        r = be.step(be.state, dt, weather(T_out),
                    frame(hb_row("h1", present=0, power_W=0.0), elapsed_s=0), None)
        elapsed = sum((300, 600, 900)[: i + 1])
        expected = T_out + (T0 - T_out) * math.exp(-UA / C * elapsed)
        assert r.households[0].temperature_end_C == pytest.approx(expected, abs=TOL_C)


def test_required_heat_inverts_analytic_step() -> None:
    """The ideal-mode required heat really lands on the target."""
    T0, T_out, gains, UA, C, dt, target = 15.0, -2.0, 300.0, 90.0, 5.0e6, 600.0, 21.5
    q = required_heat_for_target_W(T0, T_out, gains, UA, C, dt, target)
    r = step_1r1c(T0, T_out, gains + q, UA, C, dt)
    assert r.t_end_C == pytest.approx(target, abs=TOL_C)
    # zero-UA branch
    q0 = required_heat_for_target_W(T0, T_out, gains, 0.0, C, dt, target)
    r0 = step_1r1c(T0, T_out, gains + q0, 0.0, C, dt)
    assert r0.t_end_C == pytest.approx(target, abs=TOL_C)
