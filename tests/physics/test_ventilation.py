"""Extra outdoor exchange uses the ordinary RC physics and equipment paths."""
from __future__ import annotations

import pytest

from tests.physics.ph_builders import (
    BuildingThermalParams,
    EquipmentMode,
    default_wcc,
    frame,
    hb_row,
    ideal_household,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.parameters.thermal import TwoR2CParams
from urban_energy.thermal.backend import ThermalBackend
from urban_energy.thermal.ventilation import ExtraVentilationSchedule


def _schedule(household="h1"):
    return ExtraVentilationSchedule.model_validate({"windows": [{
        "start_s": 300, "end_s": 600, "extra_ach_by_household": {household: 0.4},
    }]})


def _parameters(mode, model):
    kwargs = {"area_m2": 100.0, "c_J_K": 4e6, "ua_W_K": 120.0}
    if model == "rc_2r2c":
        kwargs["r2c2"] = TwoR2CParams(
            c_air_J_K=800_000.0, c_mass_J_K=8_000_000.0,
            h_out_W_K=80.0, h_mass_W_K=600.0,
            provenance="synthetic_test",
        )
    ideal = mode == EquipmentMode.IDEAL_ROOM_TRACKING
    h1 = (ideal_household(capacity_W=20_000.0, **kwargs)
          if ideal else wcc_household(mode=mode, **kwargs))
    b1 = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    return param_set([h1], [b1], thermal_model=model)


def _state(elapsed_s):
    return {"elapsed_s": elapsed_s, "households": {
        "h1": {"t_air_C": 19.5, "t_mass_C": 18.0, "room_target_C": 20.0},
    }}


@pytest.mark.parametrize("thermal_model", ["rc_1r1c", "rc_2r2c"])
@pytest.mark.parametrize("mode", list(EquipmentMode))
def test_cpu_extra_ventilation_equivalent_to_added_outdoor_conductance(mode, thermal_model):
    params = _parameters(mode, thermal_model)
    original = params.model_dump()
    backend = ThermalBackend()
    reference = ThermalBackend()
    initial = _state(300)
    backend.reset(params, initial, extra_ventilation=_schedule())
    delta_H = 0.33 * (100.0 * 2.5) * 0.4
    boosted = params.model_copy(deep=True)
    h1 = boosted.households["h1"]
    if thermal_model == "rc_2r2c":
        h1.r2c2.h_out_W_K += delta_H
    else:
        h1.ua_W_K += delta_H
    reference.reset(boosted, initial)

    fr = frame(hb_row("h1", power_W=0.0))
    result = backend.step(backend.state, 300, weather(), fr, None)
    expected = reference.step(reference.state, 300, weather(), fr, None)
    assert result == expected
    assert params.model_dump() == original
    assert backend.params is params


@pytest.mark.parametrize("thermal_model", ["rc_1r1c", "rc_2r2c"])
def test_jax_ventilation_batch_can_mix_active_and_baseline_intervals(thermal_model):
    pytest.importorskip("jax")
    from urban_energy.thermal.jax_backend import JaxThermalBackend

    params = _parameters(EquipmentMode.WCC_PROPORTIONAL_TERMINAL, thermal_model)
    initial = _state(0)
    schedule = _schedule()
    jax = JaxThermalBackend()
    cpu = ThermalBackend()
    jax.reset(params, initial, extra_ventilation=schedule)
    cpu.reset(params, initial, extra_ventilation=schedule)
    states = [_state(0), _state(300), _state(600)]
    fr = frame(hb_row("h1", power_W=0.0))
    results = jax.step_batch(states, 300, weather(), [fr] * 3, [None] * 3)
    assert results[1].households[0].temperature_end_C < results[0].households[0].temperature_end_C
    assert results[0].households == results[2].households
    for start, result in zip(states, results, strict=True):
        ref = cpu.step(start, 300, weather(), fr, None).households[0]
        actual = result.households[0]
        assert actual.temperature_end_C == pytest.approx(ref.temperature_end_C, abs=0.01)
        assert actual.thermal_delivered_kWh == pytest.approx(ref.thermal_delivered_kWh, rel=1e-3)
        assert actual.envelope_heat_W_avg == pytest.approx(ref.envelope_heat_W_avg, rel=0.02)


def test_backend_rejects_an_integration_step_crossing_a_ventilation_boundary():
    params = _parameters(EquipmentMode.IDEAL_ROOM_TRACKING, "rc_1r1c")
    backend = ThermalBackend()
    backend.reset(params, _state(0), extra_ventilation=_schedule())
    with pytest.raises(ValueError, match="crosses an extra ventilation boundary"):
        backend.step(backend.state, 301, weather(), None, None)
    assert backend.state.elapsed_s == 0
