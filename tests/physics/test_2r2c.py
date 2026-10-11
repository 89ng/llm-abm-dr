"""P10 (optional): rc_2r2c — explicit parameters, same interface, analytic
consistency, energy balance."""
from __future__ import annotations

import math

import numpy as np
import pytest

from ph_builders import (
    EquipmentMode,
    frame,
    hb_row,
    hh_controls,
    ideal_household,
    make_backend,
    param_set,
    weather,
)
from urban_energy.contracts.enums import ThermalModel
from urban_energy.parameters.thermal import TwoR2CParams
from urban_energy.thermal import ThermalBackend
from urban_energy.thermal.rc import required_heat_2r2c_W, step_2r2c

R2 = dict(
    h_out_W_K=120.0, h_mass_W_K=300.0,
    c_air_J_K=2.0e6, c_mass_J_K=8.0e6,
)


def _r2():
    return TwoR2CParams(provenance="synthetic_archetype", **R2)


def _numpy_reference(t0, m0, t_out, qc, qr, dt, steps=2000):
    """Independent RK4 reference at fine resolution."""
    A = np.array([
        [-(R2["h_out_W_K"] + R2["h_mass_W_K"]) / R2["c_air_J_K"],
         R2["h_mass_W_K"] / R2["c_air_J_K"]],
        [R2["h_mass_W_K"] / R2["c_mass_J_K"], -R2["h_mass_W_K"] / R2["c_mass_J_K"]],
    ])
    b = np.array([(R2["h_out_W_K"] * t_out + qc) / R2["c_air_J_K"],
                  qr / R2["c_mass_J_K"]])
    x = np.array([t0, m0])
    h = dt / steps
    for _ in range(steps):
        def f(v):
            return A @ v + b
        k1 = f(x); k2 = f(x + h * k1 / 2); k3 = f(x + h * k2 / 2); k4 = f(x + h * k3)
        x = x + h * (k1 + 2 * k2 + 2 * k3 + k4) / 6
    return x


def test_2r2c_matches_rk4_reference() -> None:
    for dt in (60, 300, 600, 900):
        r = step_2r2c(22.0, 18.0, -5.0, 800.0, 200.0, dt_s=float(dt), **R2)
        exp = _numpy_reference(22.0, 18.0, -5.0, 800.0, 200.0, float(dt))
        assert r.t_air_end_C == pytest.approx(exp[0], abs=1e-6)
        assert r.t_mass_end_C == pytest.approx(exp[1], abs=1e-6)


def test_2r2c_energy_conservation() -> None:
    """dU_total = env_int + gains — residual ~0 by construction check."""
    t0, m0, t_out, qc, qr, dt = 20.0, 15.0, 0.0, 500.0, 300.0, 300.0
    r = step_2r2c(t0, m0, t_out, qc, qr, dt_s=dt, **R2)
    dU = R2["c_air_J_K"] * (r.t_air_end_C - t0) + R2["c_mass_J_K"] * (r.t_mass_end_C - m0)
    inflow = r.envelope_int_J + (qc + qr) * dt
    assert abs(dU - inflow) <= 1e-6 * max(1.0, abs(dU), abs(inflow))


def test_required_heat_2r2c_hits_target() -> None:
    q = required_heat_2r2c_W(16.0, 14.0, -5.0, 300.0, 100.0, dt_s=600.0,
                             target_air_C=21.0, **R2)
    r = step_2r2c(16.0, 14.0, -5.0, 300.0 + q, 100.0, dt_s=600.0, **R2)
    assert r.t_air_end_C == pytest.approx(21.0, abs=1e-9)


def test_backend_rejects_2r2c_without_params() -> None:
    hp = ideal_household()
    ps = param_set([hp], thermal_model=ThermalModel.RC_2R2C)
    be = ThermalBackend()
    with pytest.raises(ValueError, match="r2c2"):
        be.reset(ps, {"households": {"h1": {"t_air_C": 18.0, "t_mass_C": 17.0}}})


def test_backend_2r2c_end_to_end() -> None:
    hp = ideal_household(capacity_W=50000.0).model_copy(update={"r2c2": _r2()})
    ps = param_set([hp], thermal_model=ThermalModel.RC_2R2C)
    be = make_backend(ps, {"h1": {"t_air_C": 18.5, "t_mass_C": 18.0,
                                "room_target_C": 20.0}})
    for i in range(8):
        r = be.step(be.state, 300, weather(-2.0),
                    frame(hb_row("h1", power_W=100.0), elapsed_s=i * 300),
                    hh_controls(h1=20.0))
    h = r.households[0]
    assert abs(h.energy_balance_residual_J) <= 1e-6 * max(
        1.0, abs(h.storage_change_J), abs(h.heating_delivered_W_avg * 300)
    )
    ns = r.next_state.households["h1"]
    assert ns.T_mass_C is not None
    # with adequate capacity the ideal mode drives the air node to target
    assert h.temperature_end_C == pytest.approx(20.0, abs=0.1)


def test_2r2c_differs_from_1r1c_not_silent() -> None:
    """Same lumped envelope, split mass: trajectories visibly differ."""
    hp1 = ideal_household(capacity_W=0.0)
    be1 = make_backend(param_set([hp1]), {"h1": {"t_air_C": 22.0, "room_target_C": None}})
    r1 = be1.step(be1.state, 900, weather(0.0), frame(hb_row("h1", present=0, power_W=0.0)), None)

    hp2 = ideal_household(capacity_W=0.0).model_copy(update={"r2c2": _r2()})
    ps2 = param_set([hp2], thermal_model=ThermalModel.RC_2R2C)
    be2 = make_backend(ps2, {"h1": {"t_air_C": 22.0, "t_mass_C": 18.0,
                                  "room_target_C": None}})
    r2 = be2.step(be2.state, 900, weather(0.0), frame(hb_row("h1", present=0, power_W=0.0)), None)
    assert abs(r1.households[0].temperature_end_C - r2.households[0].temperature_end_C) > 0.1
    assert r2.next_state.households["h1"].T_mass_C is not None
