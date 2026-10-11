"""P12: batched JAX backend vs the CPU float64 reference.

Away-from-threshold cases: |dT| <= 0.01 C, relative energy diff <= 1e-3.
Threshold-adjacent cases are exercised as event-timing comparisons.
"""
from __future__ import annotations

import pytest

jax = pytest.importorskip("jax")

from conftest import (  # noqa: E402
    BuildingThermalParams,
    EquipmentMode,
    default_wcc,
    frame,
    hb_row,
    hh_controls,
    ideal_household,
    param_set,
    wcc_household,
    weather,
)
from urban_energy.parameters.thermal import TwoR2CParams  # noqa: E402
from urban_energy.thermal.backend import ThermalBackend  # noqa: E402
from urban_energy.thermal.jax_backend import (  # noqa: E402
    JAX_NOTE,
    JaxThermalBackend,
    benchmark_replicates,
)
from urban_energy.thermal.state import BackendState  # noqa: E402

DT_T = 0.01  # deg C
REL_E = 1e-3


def _params(mode: EquipmentMode):
    if mode == EquipmentMode.IDEAL_ROOM_TRACKING:
        hp = ideal_household("h1", c_J_K=4.0e6, ua_W_K=150.0,
                             capacity_W=8000.0, building_id=None)
        return param_set([hp])
    hp = wcc_household("h1", mode=mode, c_J_K=4.0e6, ua_W_K=150.0,
                       capacity_W=8000.0)
    b = BuildingThermalParams(building_id="b1", wcc=default_wcc())
    return param_set([hp], [b])


def _state(t_air=14.0, target=20.0, hid="h1", latch=None):
    h = {"t_air_C": t_air, "room_target_C": target}
    if latch is not None:
        h["latch_open"] = latch
    return {"households": {hid: h}, "buildings": {}}


def _hh(res, hid="h1"):
    return next(h for h in res.households if h.household_id == hid)


def _t_end(res, hid="h1"):
    return _hh(res, hid).temperature_end_C


def _heat_kwh(res, hid="h1"):
    return _hh(res, hid).thermal_delivered_kWh


def _frame(hid="h1", **kw):
    kw.setdefault("power_W", 0.0)
    return frame(hb_row(hid, **kw))


def _run_pair(params, state, steps, w, frames=None, controls=None):
    """Run `steps` steps on the CPU and JAX backends; return result lists."""
    cpu = ThermalBackend()
    jxb = JaxThermalBackend()
    cpu.reset(params, state)
    jxb.reset(params, state)
    st_c = BackendState.coerce(state)
    st_j = BackendState.coerce(state)
    cpu_res, jax_res = [], []
    for k in range(steps):
        fr = frames[k] if frames else _frame()
        ct = controls[k] if controls else None
        cpu_res.append(cpu.step(st_c, 300, w, fr, ct))
        jax_res.append(jxb.step(st_j, 300, w, fr, ct))
        st_c = BackendState.coerce(cpu_res[-1].next_state)
        st_j = BackendState.coerce(jax_res[-1].next_state)
    return cpu_res, jax_res


# --- numeric parity ----------------------------------------------------------


@pytest.mark.parametrize("mode", list(EquipmentMode))
def test_jax_parity_four_modes_single_interval(mode):
    params = _params(mode)
    cpu_res, jax_res = _run_pair(params, _state(), 1, weather(0.0))
    c, j = cpu_res[0], jax_res[0]
    assert abs(_t_end(c) - _t_end(j)) <= DT_T
    a, b = _heat_kwh(c), _heat_kwh(j)
    assert abs(a - b) <= REL_E * max(1e-9, abs(a))


def test_jax_parity_multi_interval_ideal():
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    cpu_res, jax_res = _run_pair(params, _state(), 8, weather(-5.0))
    c, j = cpu_res[-1], jax_res[-1]
    assert abs(_t_end(c) - _t_end(j)) <= DT_T
    tot_c = sum(_heat_kwh(r) for r in cpu_res)
    tot_j = sum(_heat_kwh(r) for r in jax_res)
    assert abs(tot_c - tot_j) <= REL_E * tot_c


@pytest.mark.parametrize(
    "mode",
    [EquipmentMode.WCC_FIXED_TERMINAL,
     EquipmentMode.WCC_PROPORTIONAL_TERMINAL,
     EquipmentMode.WCC_HYSTERESIS_TERMINAL],
)
def test_jax_parity_multi_interval_wcc(mode):
    params = _params(mode)
    cpu_res, jax_res = _run_pair(params, _state(16.0), 8, weather(-5.0))
    c, j = cpu_res[-1], jax_res[-1]
    assert abs(_t_end(c) - _t_end(j)) <= DT_T
    tot_c = sum(_heat_kwh(r) for r in cpu_res)
    tot_j = sum(_heat_kwh(r) for r in jax_res)
    assert abs(tot_c - tot_j) <= REL_E * tot_c


def test_jax_parity_2r2c():
    hp = ideal_household(
        "h1", c_J_K=800_000.0, ua_W_K=120.0, capacity_W=8000.0,
        building_id=None,
        r2c2=TwoR2CParams(
            c_air_J_K=800_000.0, c_mass_J_K=8_000_000.0,
            h_out_W_K=120.0, h_mass_W_K=600.0,
            gains_conv_fraction=0.6, heat_conv_fraction=0.5,
            provenance="synthetic_test",
        ),
    )
    params = param_set([hp], thermal_model="rc_2r2c")
    state = {"households": {"h1": {"t_air_C": 14.0, "t_mass_C": 10.0,
                                  "room_target_C": 20.0}},
             "buildings": {}}
    cpu_res, jax_res = _run_pair(params, state, 4, weather(0.0))
    c, j = cpu_res[-1], jax_res[-1]
    assert abs(_t_end(c) - _t_end(j)) <= DT_T
    ns_c = c.next_state.households["h1"]
    ns_j = j.next_state.households["h1"]
    assert abs(ns_c.T_mass_C - ns_j.T_mass_C) <= DT_T


# --- batch / replicate semantics ----------------------------------------------


def test_jax_batch_replicates_match_cpu():
    """Two replicates with different controls in one jit call."""
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    # dt=3600 so both demands fit under the 8 kW cap and the two targets
    # actually produce different physics
    states = [_state(14.0, 20.0), _state(14.0, 18.0)]
    ctrls = [None, hh_controls(h1=18.0)]
    out = jxb.step_batch(states, 3600, weather(0.0),
                         [_frame(), _frame()], ctrls)
    assert len(out) == 2
    t0 = _t_end(out[0])
    t1 = _t_end(out[1])
    assert abs(t0 - t1) > 0.01  # different targets -> different physics

    cpu = ThermalBackend()
    cpu.reset(params, _state())
    for r in range(2):
        ref = cpu.step(
            BackendState.coerce(states[r]), 3600, weather(0.0),
            _frame(), ctrls[r],
        )
        assert abs(_t_end(out[r]) - _t_end(ref)) <= DT_T


def test_jax_per_replicate_weather():
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    out = jxb.step_batch(
        [_state(), _state()], 300, [weather(-10.0), weather(10.0)],
        [_frame(), _frame()], [None, None],
    )
    assert _t_end(out[1]) > _t_end(out[0])


def test_jax_shared_building_allocation():
    """Two households on one shared capped building — parity with CPU."""
    h1 = ideal_household("h1", c_J_K=4.0e6, ua_W_K=150.0,
                         capacity_W=None, building_id="b1")
    h2 = ideal_household("h2", c_J_K=4.0e6, ua_W_K=150.0,
                         capacity_W=None, building_id="b1")
    b = BuildingThermalParams(
        building_id="b1", shared_heating_enabled=True,
        heating_capacity_W=4000.0, heating_capacity_source="test",
    )
    params = param_set([h1, h2], [b])
    state0 = {
        "households": {
            "h1": {"t_air_C": 10.0, "room_target_C": 22.0},
            "h2": {"t_air_C": 10.0, "room_target_C": 22.0},
        },
        "buildings": {},
    }
    fr = frame(hb_row("h1", power_W=0.0), hb_row("h2", power_W=0.0))
    cpu = ThermalBackend()
    jxb = JaxThermalBackend()
    cpu.reset(params, state0)
    jxb.reset(params, state0)
    rc = cpu.step(BackendState.coerce(state0), 300, weather(0.0), fr, None)
    rj = jxb.step(BackendState.coerce(state0), 300, weather(0.0), fr, None)
    tot = sum(_heat_kwh(rj, hid) for hid in ("h1", "h2"))
    assert tot <= 4000.0 * 300 / 3.6e6 + 1e-9
    for hid in ("h1", "h2"):
        assert abs(_t_end(rc, hid) - _t_end(rj, hid)) <= DT_T
        assert _hh(rj, hid).capacity_limited


# --- state / determinism ------------------------------------------------------


def test_jax_deterministic():
    params = _params(EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    r1 = jxb.step(BackendState.coerce(_state()), 300, weather(0.0),
                  _frame(), None)
    r2 = jxb.step(BackendState.coerce(_state()), 300, weather(0.0),
                  _frame(), None)
    assert _t_end(r1) == _t_end(r2)


def test_jax_snapshot_restore_parity():
    params = _params(EquipmentMode.WCC_HYSTERESIS_TERMINAL)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    st = BackendState.coerce(_state())
    r1 = jxb.step(st, 300, weather(0.0), _frame(), None)
    snap = jxb.snapshot()
    st2 = BackendState.coerce(r1.next_state)
    r2a = jxb.step(st2, 300, weather(0.0), _frame(), None)
    jxb.restore(snap)
    r2b = jxb.step(st2, 300, weather(0.0), _frame(), None)
    assert _t_end(r2a) == _t_end(r2b)
    # latch survives in next_state
    ns = r1.next_state.households["h1"]
    assert ns.terminal_latch is not None


def test_jax_commit_semantics_match_cpu():
    """step() called with the backend's own state adopts the result."""
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    cpu = ThermalBackend()
    jxb = JaxThermalBackend()
    cpu.reset(params, _state())
    jxb.reset(params, _state())
    cpu.step(cpu.state, 300, weather(0.0), _frame(), None)
    jxb.step(jxb.state, 300, weather(0.0), _frame(), None)
    assert abs(
        cpu.state.households["h1"].t_air_C
        - jxb.state.households["h1"].t_air_C
    ) <= DT_T
    assert jxb.state.elapsed_s == cpu.state.elapsed_s == 300


def test_jax_does_not_mutate_inputs():
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    st = BackendState.coerce(_state())
    before = st.model_dump()
    jxb.step(st, 300, weather(0.0), _frame(), None)
    assert st.model_dump() == before


def test_jax_device_and_version_recorded():
    params = _params(EquipmentMode.IDEAL_ROOM_TRACKING)
    jxb = JaxThermalBackend()
    jxb.reset(params, _state())
    res = jxb.step(_state(), 300, weather(0.0), _frame(), None)
    assert JAX_NOTE in res.fixture_calculation
    assert f"jax={jax.__version__}" in res.fixture_calculation
    assert "device=" in res.fixture_calculation


# --- threshold-adjacent event timing -------------------------------------------


def test_jax_hysteresis_event_timing_matches_cpu():
    """Just outside the close band, both engines must flip the latch in the
    same interval (event timing, not just final temperature)."""
    params = _params(EquipmentMode.WCC_HYSTERESIS_TERMINAL)
    st = _state(20.51, 20.0, latch=True)
    cpu = ThermalBackend()
    jxb = JaxThermalBackend()
    cpu.reset(params, st)
    jxb.reset(params, st)
    rc = cpu.step(BackendState.coerce(st), 300, weather(0.0), _frame(), None)
    rj = jxb.step(BackendState.coerce(st), 300, weather(0.0), _frame(), None)
    assert BackendState.coerce(rc.next_state).households["h1"].latch_open is False
    assert BackendState.coerce(rj.next_state).households["h1"].latch_open is False
    # just inside the deadband with the latch CLOSED: no heating happens, so
    # T stays inside the band and both engines preserve the closed latch
    st = _state(20.49, 20.0, latch=False)
    rc2 = cpu.step(BackendState.coerce(st), 300, weather(0.0), _frame(), None)
    rj2 = jxb.step(BackendState.coerce(st), 300, weather(0.0), _frame(), None)
    assert BackendState.coerce(rc2.next_state).households["h1"].latch_open is False
    assert BackendState.coerce(rj2.next_state).households["h1"].latch_open is False
    # and with latch open but room well above the supply curve (no heat
    # delivery possible): T stays inside the band -> latch preserved open
    st = _state(20.49, 20.0, latch=True)
    rc3 = cpu.step(BackendState.coerce(st), 60, weather(30.0), _frame(), None)
    rj3 = jxb.step(BackendState.coerce(st), 60, weather(30.0), _frame(), None)
    assert BackendState.coerce(rc3.next_state).households["h1"].latch_open is True
    assert BackendState.coerce(rj3.next_state).households["h1"].latch_open is True


def test_jax_threshold_event_sequence():
    """Trajectory crossing the proportional saturation boundary: same
    per-interval on/off pattern CPU vs JAX."""
    params = _params(EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    cpu_res, jax_res = _run_pair(
        params, _state(18.0, 22.5), 6, weather(0.0)
    )
    pat_c = [(_hh(r).terminal_opening_end or 0.0) > 0.5 for r in cpu_res]
    pat_j = [(_hh(r).terminal_opening_end or 0.0) > 0.5 for r in jax_res]
    assert pat_c == pat_j


# --- benchmark smoke -----------------------------------------------------------


def test_jax_benchmark_smoke():
    params = _params(EquipmentMode.WCC_PROPORTIONAL_TERMINAL)
    base = BackendState.coerce(_state())
    rows = benchmark_replicates(
        params, base, weather(0.0), [_frame()] * 4, 300,
        replicate_counts=(1, 4),
    )
    assert [r["replicates"] for r in rows] == [1, 4]
    for r in rows:
        assert r["compile_s"] > 0
        assert r["steady_s"] > 0
        assert r["jax_version"] == jax.__version__
