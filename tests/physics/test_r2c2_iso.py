from __future__ import annotations

import pytest

from ph_builders import ideal_household, make_backend, param_set, weather
from urban_energy.contracts.enums import ThermalModel
from urban_energy.parameters.thermal.r2c2_iso import build_iso_2r2c_params
from urban_energy.thermal.rc import required_heat_2r2c_W, step_1r1c, step_2r2c
from urban_energy.thermal.ventilation import ExtraVentilationSchedule, VentilationParameters


def _solver_params(p):
    return {k: getattr(p, k) for k in (
        "h_out_W_K", "h_out_mass_W_K", "h_mass_W_K", "c_air_J_K", "c_mass_J_K",
    )}


def test_iso_conserves_lumped_parameters_and_clamps_air_mass():
    for emitter, conv in (("radiator", 0.5), ("underfloor", 0.3), ("convective", 0.85)):
        p = build_iso_2r2c_params(128.0, 194.56, 1e6, emitter_kind=emitter)
        assert p.c_air_J_K == 0.25e6
        assert p.c_air_J_K + p.c_mass_J_K == 1e6
        assert p.h_out_W_K + p.h_out_mass_W_K == 194.56
        assert p.h_out_W_K == pytest.approx(0.45 * 194.56)
        assert p.heat_conv_fraction == conv
        assert p.gains_conv_fraction == 0.5
        assert p.solar_conv_fraction == 0.15


@pytest.mark.parametrize("dt_s", [60, 371, 3600, 7200])
def test_split_loss_conserves_energy_and_composes_exactly(dt_s):
    p = build_iso_2r2c_params(128, 194.56, 64e6)
    model = _solver_params(p)
    t0, m0, t_out, qc, qr = 20.0, 19.0, 1.0, 500.0, 300.0
    whole = step_2r2c(t0, m0, t_out, qc, qr, dt_s=dt_s, **model)
    dU = p.c_air_J_K * (whole.t_air_end_C - t0) + p.c_mass_J_K * (whole.t_mass_end_C - m0)
    assert abs(dU - (whole.envelope_int_J + (qc + qr) * dt_s)) < 1e-9
    first = step_2r2c(t0, m0, t_out, qc, qr, dt_s=dt_s / 2, **model)
    second = step_2r2c(first.t_air_end_C, first.t_mass_end_C, t_out, qc, qr,
                       dt_s=dt_s / 2, **model)
    assert second.t_air_end_C == pytest.approx(whole.t_air_end_C, abs=1e-12, rel=0)
    assert second.t_mass_end_C == pytest.approx(whole.t_mass_end_C, abs=1e-12, rel=0)
    assert first.envelope_int_J + second.envelope_int_J == pytest.approx(
        whole.envelope_int_J, abs=1e-8, rel=0,
    )


def test_split_loss_isothermal_steady_state_matches_lumped_model():
    ua, capacity, t_in, t_out, dt = 194.56, 64e6, 21.0, 1.0, 3600
    p = build_iso_2r2c_params(128, ua, capacity)
    heat = ua * (t_in - t_out)
    # At a common air and mass temperature each node receives its own
    # envelope loss. A different emitter split creates a temperature gradient.
    qc, qr = (p.h_out_W_K * (t_in - t_out), p.h_out_mass_W_K * (t_in - t_out))
    split = step_2r2c(t_in, t_in, t_out, qc, qr, dt_s=dt, **_solver_params(p))
    lumped = step_1r1c(t_in, t_out, heat, ua, capacity, dt)
    assert split.t_air_end_C == pytest.approx(lumped.t_end_C, abs=1e-12, rel=0)
    assert split.t_mass_end_C == pytest.approx(lumped.t_end_C, abs=1e-12, rel=0)
    assert split.envelope_int_J == pytest.approx(-heat * dt, abs=1e-8, rel=0)


def test_hh248_initial_cooldown_and_target_recovery():
    p = build_iso_2r2c_params(128, 194.56, 64e6)
    model = _solver_params(p)
    for dt, expected in ((3600, 1.29349785415), (7200, 1.67185229693)):
        split = step_2r2c(21, 21, 0, 0, 0, dt_s=dt, **model)
        lumped = step_1r1c(21, 0, 0, 194.56, 64e6, dt)
        assert 21 - split.t_air_end_C == pytest.approx(expected, abs=1e-9, rel=0)
        assert 21 - split.t_air_end_C > 3 * (21 - lumped.t_end_C)
    required = required_heat_2r2c_W(
        19, 18, 0, 100, 200, dt_s=3600, target_air_C=21,
        heat_conv_fraction=p.heat_conv_fraction, **model,
    )
    split = step_2r2c(19, 18, 0, 100 + required / 2, 200 + required / 2,
                     dt_s=3600, **model)
    assert split.t_air_end_C == pytest.approx(21.0, abs=1e-12, rel=0)


def test_ventilation_adds_conductance_only_to_air_node():
    p = build_iso_2r2c_params(128, 194.56, 64e6)
    hh = ideal_household(area_m2=128.0, r2c2=p)
    params = param_set([hh], thermal_model=ThermalModel.RC_2R2C)
    schedule = ExtraVentilationSchedule(windows=[
        {"start_s": 0, "end_s": 3600, "extra_ach_by_household": {"h1": 1.0}},
    ])
    ventilation = VentilationParameters(params, schedule)
    effective = ventilation.for_interval(0, 3600).households["h1"].r2c2
    assert effective.h_out_W_K == pytest.approx(p.h_out_W_K + 105.6)
    assert effective.model_dump(exclude={"h_out_W_K"}) == p.model_dump(exclude={"h_out_W_K"})
    assert ventilation.for_interval(3600, 3600).households["h1"].r2c2 == p
    be = make_backend(params, {"h1": {"t_air_C": 21, "t_mass_C": 21}})
    be.reset(params, be.state, extra_ventilation=schedule)
    actual = be.step(be.state, 3600, weather(0.0), None, None)
    expected = step_2r2c(21, 21, 0, 0, 0, dt_s=3600, **_solver_params(effective))
    assert actual.households[0].temperature_end_C == pytest.approx(expected.t_air_end_C)
    assert abs(actual.households[0].energy_balance_residual_J) < 1e-9
