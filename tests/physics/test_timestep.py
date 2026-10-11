"""P10: coordination-step sensitivity across 60/300/600/900 s.

With fixed internal substeps, a WCC-mode household sees identical physics for
different coordinator intervals (the same substeps run). The physics substep
itself converges as it shrinks.
"""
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


def _run(hp, params_extra, total_s: int, dt: int, substep: int | None = None):
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    ps = param_set([hp], [b], **params_extra)
    if substep is not None:
        ps = ps.model_copy(update={"physics_substep_s": substep})
    be = make_backend(ps, {"h1": {"t_air_C": 15.0, "room_target_C": 21.0}})
    last = None
    elapsed = 0
    while elapsed < total_s:
        last = be.step(be.state, dt, weather(-2.0, 50.0),
                       frame(hb_row("h1", power_W=100.0), elapsed_s=elapsed),
                       hh_controls(h1=21.0))
        elapsed += dt
    return last


@pytest.mark.parametrize("mode", [
    EquipmentMode.WCC_FIXED_TERMINAL,
    EquipmentMode.WCC_PROPORTIONAL_TERMINAL,
    EquipmentMode.WCC_HYSTERESIS_TERMINAL,
])
def test_coordinator_dt_invariant_with_fixed_substeps(mode) -> None:
    """Same physical substep size -> identical trajectories for any
    coordinator dt over the same horizon (bitwise-deterministic)."""
    results = {}
    for dt in (60, 300, 600, 900):
        r = _run(wcc_household(mode=mode), {}, 3600, dt)
        results[dt] = r.households[0]
    for dt in (300, 600, 900):
        assert results[dt].temperature_end_C == pytest.approx(
            results[60].temperature_end_C, abs=1e-9
        )


def test_physics_substep_convergence() -> None:
    """First-order room-feedback splitting converges as substep shrinks."""
    temps = {}
    energies = {}
    for sub in (60, 300, 600, 900):
        r = _run(
            wcc_household(mode=EquipmentMode.WCC_PROPORTIONAL_TERMINAL),
            {}, 3600, 900, substep=sub,
        )
        temps[sub] = r.households[0].temperature_end_C
        energies[sub] = r.households[0].thermal_delivered_kWh
    # fine-vs-coarse differences bounded and shrinking
    d_60_300 = abs(temps[60] - temps[300])
    d_300_900 = abs(temps[300] - temps[900])
    assert d_60_300 <= d_300_900 + 1e-9
    assert d_300_900 < 0.1  # K, over a 1 K-band proportional response
    # energies consistent within a small relative band
    assert abs(energies[60] - energies[900]) / max(energies[60], 1e-9) < 0.05


def test_ideal_mode_exact_for_any_dt() -> None:
    """Analytic ideal tracking is exact regardless of interval size."""
    temps = {}
    for dt in (60, 300, 600, 900):
        hp = ideal_household(capacity_W=300.0)  # capacity-limited -> pure Q
        be = make_backend(param_set([hp], physics_substep_s=60),
                          {"h1": {"t_air_C": 10.0, "room_target_C": 30.0}})
        elapsed, last = 0, None
        while elapsed < 3600:
            last = be.step(be.state, dt, weather(0.0),
                           frame(hb_row("h1", power_W=0.0), elapsed_s=elapsed),
                           hh_controls(h1=30.0))
            elapsed += dt
        temps[dt] = last.households[0].temperature_end_C
    for dt in (300, 600, 900):
        assert temps[dt] == pytest.approx(temps[60], abs=1e-9)


def test_thermal_model_not_silently_switched() -> None:
    """The RC order comes from the parameter set, never silently."""
    from urban_energy.contracts.enums import ThermalModel

    hp = ideal_household()
    ps = param_set([hp])
    assert ps.thermal_model == ThermalModel.RC_1R1C
    ps2 = ps.model_copy(update={"thermal_model": ThermalModel.RC_2R2C})
    assert ps2.thermal_model == ThermalModel.RC_2R2C
