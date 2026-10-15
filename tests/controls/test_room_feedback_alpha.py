"""Parameterized room-feedback alpha on the WCC proportional terminal.

T_eff = T_ref + alpha*(T_air - T_ref); u = clip((s + offset - T_eff)/B, 0, 1).
alpha = 1 must preserve the legacy arithmetic path exactly; alpha = 0 keeps
full manual-target sensitivity without a room-temperature contribution.
"""
from __future__ import annotations

import math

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
from urban_energy.controls.equipment.wcc_terminals import proportional_opening
from urban_energy.parameters.thermal import BuildingThermalParams, TerminalParams

PROP = EquipmentMode.WCC_PROPORTIONAL_TERMINAL


def _terminal(alpha, **kw):
    return TerminalParams(
        proportional_band_K=kw.pop("band_K", 2.5),
        close_offset_K=kw.pop("offset_K", 1.25),
        room_feedback_alpha=alpha,
        feedback_reference_C=kw.pop("t_ref_C", 20.0),
        **kw,
    )


# --- exact control law (acceptance item 2/3) --------------------------------

@pytest.mark.parametrize("temperature,expected", [(16.0, 0.5), (20.0, 0.5), (24.0, 0.5)])
def test_alpha0_holds_ratio_but_keeps_manual_effect(temperature, expected):
    t = _terminal(0.0)
    assert proportional_opening(temperature, 20.0, t) == pytest.approx(expected)


def test_alpha0_manual_targets_still_move_the_valve():
    t = _terminal(0.0)
    assert proportional_opening(20.0, 20.0, t) == pytest.approx(0.5)
    assert proportional_opening(20.0, 19.0, t) == pytest.approx(0.1)
    assert proportional_opening(20.0, 18.0, t) == pytest.approx(0.0)


@pytest.mark.parametrize("temperature,expected", [(16.0, 0.9), (20.0, 0.5), (24.0, 0.1)])
def test_alpha025_partial_feedback(temperature, expected):
    t = _terminal(0.25)
    assert proportional_opening(temperature, 20.0, t) == pytest.approx(expected)


def test_alpha1_saturation_endpoints():
    t = _terminal(1.0)
    assert proportional_opening(18.75, 20.0, t) == pytest.approx(1.0)
    assert proportional_opening(21.25, 20.0, t) == pytest.approx(0.0)


@pytest.mark.parametrize("temperature", [-40.0, -1.5, 17.83, 20.0, 35.7, 400.0])
def test_alpha1_equals_legacy_room_air_path(temperature):
    """alpha=1 uses the original operand: no extra rounding on any input."""
    alpha1 = _terminal(1.0)
    legacy = TerminalParams(proportional_band_K=2.5, close_offset_K=1.25)
    raw = (19.7 + 1.25 - temperature) / 2.5
    expected = min(1.0, max(0.0, raw))
    assert proportional_opening(temperature, 19.7, alpha1) == expected
    assert proportional_opening(temperature, 19.7, alpha1) == proportional_opening(temperature, 19.7, legacy)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -0.01, 1.01])
def test_alpha_rejects_nonfinite_and_out_of_range(value):
    with pytest.raises(Exception):
        TerminalParams(room_feedback_alpha=value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_feedback_reference_rejects_nonfinite(value):
    with pytest.raises(Exception):
        TerminalParams(feedback_reference_C=value)


def test_opening_stays_clipped_for_extreme_feedback():
    t = _terminal(1.0)
    assert proportional_opening(-50.0, 20.0, t) == 1.0
    assert proportional_opening(150.0, 20.0, t) == 0.0
    t0 = _terminal(0.0)
    assert 0.0 <= proportional_opening(20.0, -273.0, t0) <= 1.0


# --- CPU backend trajectories ------------------------------------------------

def _house(alpha, **kw):
    terminal_kw = dict(
        room_feedback_alpha=alpha, feedback_reference_C=20.0,
        close_offset_K=1.25,
    )
    return wcc_household(mode=PROP, band_K=2.5, terminal_kw=terminal_kw, **kw)


def _run(hp, t0, target, steps=1, dt=300):
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([hp], [b]),
                      {"h1": {"t_air_C": t0, "room_target_C": target}})
    last = None
    for _ in range(steps):
        last = be.step(be.state, dt, weather(-5.0), frame(hb_row("h1", power_W=0.0)),
                       hh_controls(h1=target))
    return be, last


@pytest.mark.parametrize("steps", [1, 12, 48])
def test_cpu_alpha1_matches_omitted_fields_multistep(steps):
    """Old configs omitting the new fields equal explicit alpha=1, bit for bit."""
    legacy = wcc_household(mode=PROP, band_K=2.5,
                           terminal_kw={"close_offset_K": 1.25})
    explicit = _house(1.0)
    assert legacy.terminal.room_feedback_alpha == 1.0
    be_old, last_old = _run(legacy, 17.83, 20.0, steps=steps)
    be_new, last_new = _run(explicit, 17.83, 20.0, steps=steps)
    assert be_old.state.households["h1"].t_air_C == be_new.state.households["h1"].t_air_C
    assert last_old.households[0].temperature_end_C == last_new.households[0].temperature_end_C
    assert last_old.households[0].heating_delivered_W_avg == last_new.households[0].heating_delivered_W_avg


def test_cpu_alpha0_room_temperature_still_drives_emitter():
    """alpha0 removes valve feedback but delivered heat still depends on the
    real room temperature through the emitter and the manual target."""
    _, first = _run(_house(0.0), 20.0, 20.0, steps=1)
    _, warmer = _run(_house(0.0), 24.0, 20.0, steps=1)
    assert first.households[0].terminal_opening_end == pytest.approx(0.5)
    assert warmer.households[0].terminal_opening_end == pytest.approx(0.5)
    # same opening, different T_air -> different emitter output
    assert warmer.households[0].heating_delivered_W_avg < first.households[0].heating_delivered_W_avg
    # target still effective: lowering the target reduces heat
    _, lowered = _run(_house(0.0), 20.0, 18.0, steps=6)
    assert lowered.households[0].heating_delivered_W_avg < first.households[0].heating_delivered_W_avg


def test_cpu_heterogeneous_alpha_households():
    houses = [_house(a, hid=f"h{i}") for i, a in enumerate((0.0, 0.25, 1.0))]
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set(houses, [b]),
                      {h.household_id: {"t_air_C": 22.0, "room_target_C": 20.0}
                       for h in houses})
    last = be.step(be.state, 300, weather(-5.0),
                   frame(*(hb_row(h.household_id, power_W=0.0) for h in houses)),
                   hh_controls(**{h.household_id: 20.0 for h in houses}))
    openings = {hh.household_id: hh.terminal_opening_end for hh in last.households}
    # warmer than target: stronger feedback closes more
    assert openings["h0"] == pytest.approx(0.5)
    assert openings["h2"] < openings["h1"] < openings["h0"]


def test_fixed_and_hysteresis_unaffected_by_alpha_fields():
    """The new fields only affect the proportional path."""
    fixed = wcc_household(hid="h1", mode=EquipmentMode.WCC_FIXED_TERMINAL,
                          terminal_kw={"room_feedback_alpha": 0.0})
    hyst = wcc_household(hid="h2", mode=EquipmentMode.WCC_HYSTERESIS_TERMINAL,
                         terminal_kw={"room_feedback_alpha": 0.0})
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    be = make_backend(param_set([fixed, hyst], [b]),
                      {"h1": {"t_air_C": 19.0, "room_target_C": 20.0},
                       "h2": {"t_air_C": 19.0, "room_target_C": 20.0}})
    last = be.step(be.state, 300, weather(-5.0),
                   frame(hb_row("h1", power_W=0.0), hb_row("h2", power_W=0.0)),
                   hh_controls(h1=20.0, h2=20.0))
    assert last.households[0].terminal_opening_end == pytest.approx(0.6)  # fixed opening
    assert last.households[1].terminal_opening_end == pytest.approx(1.0)  # latch open


# --- JAX parity --------------------------------------------------------------

def test_jax_heterogeneous_alpha_matches_cpu():
    jax = pytest.importorskip("jax")
    from urban_energy.thermal.jax_backend import JaxThermalBackend

    houses = [_house(a, hid=f"h{i}") for i, a in enumerate((0.0, 0.25, 1.0))]
    params = param_set(houses, [BuildingThermalParams(building_id="b1", wcc=default_wcc())])
    init = {h.household_id: {"t_air_C": 19.3, "room_target_C": 20.0} for h in houses}
    cpu = make_backend(params, {k: dict(v) for k, v in init.items()})
    jbe = JaxThermalBackend()
    jbe.reset(params, {"households": init})
    for _ in range(6):
        fr = frame(*(hb_row(h.household_id, power_W=0.0) for h in houses))
        ctrl = hh_controls(**{h.household_id: 20.0 for h in houses})
        last_cpu = cpu.step(cpu.state, 300, weather(-5.0), fr, ctrl)
        last_jax = jbe.step(jbe.state, 300, weather(-5.0), fr, ctrl)
    for hh_cpu, hh_jax in zip(last_cpu.households, last_jax.households):
        assert hh_jax.temperature_end_C == pytest.approx(hh_cpu.temperature_end_C, abs=0.01)


def test_jax_alpha1_matches_omitted_fields():
    pytest.importorskip("jax")
    from urban_energy.thermal.jax_backend import JaxThermalBackend

    legacy = wcc_household(mode=PROP, band_K=2.5, terminal_kw={"close_offset_K": 1.25})
    explicit = _house(1.0)
    temps = []
    for hp in (legacy, explicit):
        params = param_set([hp], [BuildingThermalParams(building_id="b1", wcc=default_wcc())])
        be = JaxThermalBackend()
        be.reset(params, {"households": {"h1": {"t_air_C": 17.83, "room_target_C": 20.0}}})
        for _ in range(6):
            last = be.step(be.state, 300, weather(-5.0),
                           frame(hb_row("h1", power_W=0.0)), hh_controls(h1=20.0))
        temps.append(last.households[0].temperature_end_C)
    assert temps[0] == temps[1]


def test_jax_resume_from_nonempty_checkpoint():
    pytest.importorskip("jax")
    from urban_energy.thermal.jax_backend import JaxThermalBackend

    houses = [_house(a, hid=f"h{i}") for i, a in enumerate((0.0, 1.0))]
    params = param_set(houses, [BuildingThermalParams(building_id="b1", wcc=default_wcc())])
    cpu = make_backend(params, {h.household_id: {"t_air_C": 18.5, "room_target_C": 20.0}
                                for h in houses})
    for _ in range(3):
        cpu.step(cpu.state, 300, weather(-5.0),
                 frame(*(hb_row(h.household_id, power_W=0.0) for h in houses)),
                 hh_controls(**{h.household_id: 20.0 for h in houses}))
    snapshot = cpu.snapshot()["state"]
    jbe = JaxThermalBackend()
    jbe.reset(params, snapshot)
    fr = frame(*(hb_row(h.household_id, power_W=0.0) for h in houses))
    ctrl = hh_controls(**{h.household_id: 20.0 for h in houses})
    resumed = jbe.step(jbe.state, 300, weather(-5.0), fr, ctrl)
    continued = cpu.step(cpu.state, 300, weather(-5.0), fr, ctrl)
    for a, b in zip(resumed.households, continued.households):
        assert a.temperature_end_C == pytest.approx(b.temperature_end_C, abs=0.01)
