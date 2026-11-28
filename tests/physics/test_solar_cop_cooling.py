from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from ph_builders import (
    bld_controls, default_wcc, frame, hb_row, ideal_household, make_backend,
    param_set, weather, wcc_household,
)
from urban_energy.contracts.enums import CarrierKind, EquipmentMode, ThermalModel
from urban_energy.parameters.thermal import BuildingThermalParams, CarrierComponent, GainsConfig
from urban_energy.parameters.thermal.r2c2_iso import build_iso_2r2c_params
from urban_energy.thermal import WeatherSlice
from urban_energy.thermal.rc import step_2r2c
from urban_energy.thermal.solar_gains import (
    calibrate_qbuildings_shading_factor, facade_irradiance_from_epw,
    facade_irradiance_W_m2, household_solar_aperture_m2,
)


def test_facade_projection_and_qbuildings_transmission():
    result = facade_irradiance_W_m2(500, 400, 100, 60, 90, [0, 90, 180, 270])
    assert result == pytest.approx([100, 100 + 200 * np.sqrt(3), 100, 100])
    assert facade_irradiance_W_m2(500, 400, 100, 95, 90, 90) == 0
    for place, factor in (("Urban", .55), ("Intermediate", .70), ("Rural", .85)):
        assert household_solar_aperture_m2(.05, 100, place) == pytest.approx(5 * factor)
    calibrated = calibrate_qbuildings_shading_factor([20, 80], [100, 100], weights=[1, 3])
    assert calibrated == pytest.approx(.65)
    assert household_solar_aperture_m2(.05, 100, shading_factor=calibrated) == pytest.approx(3.25)


def test_pvlib_epw_facade_generator(tmp_path):
    pytest.importorskip("pvlib")
    epw = Path(__file__).resolve().parents[2] / "data/fixtures/synthetic/weather/synth_tmy.epw"
    lines = epw.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.startswith("1999,1,1,12,"):
            fields = line.split(",")
            fields[4], fields[14], fields[15] = "60", "400", "100"
            lines[i] = ",".join(fields)
            break
    source = tmp_path / "facade.epw"
    source.write_text("\n".join(lines) + "\n")
    irradiance = facade_irradiance_from_epw(source)
    assert list(irradiance) == ["N", "E", "S", "W"]
    assert irradiance.index[0].utcoffset().total_seconds() == 3600
    assert irradiance.loc["2000-01-01 00:00"].eq(0).all()
    noon = irradiance.loc["2000-01-01 11:00"]
    assert noon["S"] > noon["N"] > 0


@pytest.mark.parametrize(("enabled", "temp", "incident", "gain"), [
    (False, 25.0, 220.0, 600.0),
    (True, 24.0, 220.0, 600.0),
    (True, 25.0, 200.0, 600.0),
    (True, 25.0, None, 600.0),
    (True, 25.0, 220.0, 180.0),
])
def test_external_blinds_gate_on_incident_irradiance(enabled, temp, incident, gain):
    cfg = GainsConfig(external_blinds_enabled=enabled)
    hp = ideal_household().model_copy(update={"solar_aperture_factor": 3.0})
    be = make_backend(param_set([hp], gains=cfg), {"h1": {"t_air_C": temp}})
    w = WeatherSlice(outdoor_temperature_C=20.0, solar_gain_W=200.0,
                     facade_irradiance_W_m2=incident)
    result = be.step(be.state, 300, w, frame(hb_row("h1", power_W=0)), None).households[0]
    assert result.internal_and_solar_gain_W_avg == 90 + gain


def test_iso_splits_solar_and_internal_gains_independently():
    p = build_iso_2r2c_params(128, 194.56, 64e6)
    hp = ideal_household(r2c2=p)
    be = make_backend(param_set([hp], thermal_model=ThermalModel.RC_2R2C),
                      {"h1": {"t_air_C": 21, "t_mass_C": 21}})
    w = WeatherSlice(outdoor_temperature_C=18, solar_gain_W=800)
    result = be.step(be.state, 600, w, frame(hb_row("h1", power_W=100), dt_s=600), None)
    expected = step_2r2c(
        21, 21, 18, 180 * .5 + 800 * .15, 180 * .5 + 800 * .85,
        p.h_out_W_K, p.h_mass_W_K, p.c_air_J_K, p.c_mass_J_K, 600, p.h_out_mass_W_K,
    )
    assert result.next_state.households["h1"].T_air_C == pytest.approx(
        expected.t_air_end_C, abs=1e-12, rel=0,
    )
    assert result.next_state.households["h1"].T_mass_C == pytest.approx(
        expected.t_mass_end_C, abs=1e-12, rel=0,
    )


def test_carnot_cop_bounds_and_legacy_models():
    carnot = CarrierComponent(carrier=CarrierKind.ELECTRICITY, cop_model="carnot_supply")
    assert carnot.cop_at(2, 45) == pytest.approx(3.0)
    assert carnot.cop_at(2, 50) == pytest.approx(2.72973636649, abs=1e-10, rel=0)
    assert carnot.cop_at(-10, 45) < carnot.cop_at(2, 50)
    assert carnot.cop_at(-30, 70) == 1.8
    assert carnot.cop_at(20, 21) == 5.5
    assert CarrierComponent(carrier=CarrierKind.ELECTRICITY, cop=2.7).cop_at(2, 50) == 2.7
    linear = CarrierComponent(carrier=CarrierKind.ELECTRICITY, cop_model="linear_t_out",
                              cop_a=2.5, cop_b=.2, cop_min=2.0, cop_max=4.0)
    assert linear.cop_at(2, 50) == 2.9


@pytest.mark.parametrize("alpha", [0.0, 0.25, 1.0])
def test_wcc_preheat_applies_supply_cop_penalty_with_original_terminal(alpha):
    component = CarrierComponent(carrier=CarrierKind.ELECTRICITY, cop_model="carnot_supply")
    hp = wcc_household(
        mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL, terminal_kw={"room_feedback_alpha": alpha},
    ).model_copy(update={"carriers": [component]})
    bd = BuildingThermalParams(building_id="b1", wcc_offset_allowed=True,
                               wcc=default_wcc(t_out_ref_C=2.0))
    params = param_set([hp], [bd])
    init = {"h1": {"t_air_C": 19.0, "room_target_C": 21.0}}
    out = []
    for offset in (0.0, 5.0):
        be = make_backend(params, init)
        result = be.step(be.state, 60, weather(2), None, bld_controls("b1", offset))
        h = result.households[0]
        assert result.next_state.households["h1"].equipment_mode == hp.equipment_mode
        assert h.terminal_opening_end == pytest.approx((1 + alpha) / 2)
        assert h.supply_temperature_C == 45 + offset
        assert h.hvac_final_energy_kWh.electricity == pytest.approx(
            h.thermal_delivered_kWh / component.cop_at(2, 45 + offset),
        )
        out.append(h)
    assert out[1].hvac_final_energy_kWh.electricity > out[0].hvac_final_energy_kWh.electricity


@pytest.mark.parametrize("model", [ThermalModel.RC_1R1C, ThermalModel.RC_2R2C])
@pytest.mark.parametrize("wcc", [False, True])
@pytest.mark.parametrize("cap", [500.0, 300000.0])
def test_reversible_cooling_capacity_and_accounting(model, wcc, cap):
    r2 = build_iso_2r2c_params(128, 194.56, 64e6)
    mode = EquipmentMode.WCC_PROPORTIONAL_TERMINAL
    kwargs = dict(r2c2=r2, cooling_capacity_W=cap, cooling_cop=3.5,
                  c_J_K=64e6, ua_W_K=194.56)
    if wcc:
        hp = wcc_household(mode=mode, cooling_enabled=True,
                           wcc=default_wcc(outdoor_cutoff_C=18.0), **kwargs)
    else:
        hp = ideal_household(cooling=True, **kwargs)
    be = make_backend(param_set([hp], thermal_model=model, season="summer"),
                      {"h1": {"t_air_C": 25.2, "t_mass_C": 25.0,
                              "room_target_C": 20, "cooling_target_C": 25}})
    result = be.step(be.state, 1800, weather(32.0), None, None)
    h = result.households[0]
    assert h.heating_delivered_W_avg == 0
    assert 0 < h.cooling_removed_W_avg <= cap
    assert h.hvac_final_energy_kWh.electricity == pytest.approx(h.cooling_removed_kWh / 3.5)
    assert h.non_hvac_electricity_kWh == 0
    tolerance = 1e-9 if model == ThermalModel.RC_2R2C else 1e-12 * abs(h.storage_change_J)
    assert abs(h.energy_balance_residual_J) < tolerance
    if cap == 500:
        assert h.cooling_removed_W_avg == 500
        assert h.temperature_end_C > 25
        assert h.capacity_limited
    else:
        assert h.temperature_end_C == pytest.approx(25, abs=1e-9, rel=0)
        assert not h.capacity_limited
    if wcc:
        assert result.next_state.households["h1"].equipment_mode == mode
        assert h.supply_temperature_C is None
