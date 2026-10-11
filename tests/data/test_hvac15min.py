"""D05/D06: 15-minute household adapter semantics."""
from __future__ import annotations

import asyncio

import pytest

from urban_energy.behavior.adapters import Hvac15MinConfig, Hvac15MinSource
from urban_energy.contracts import OccupancySemantics


def _mk(synth, **kw) -> Hvac15MinSource:
    src = Hvac15MinSource(Hvac15MinConfig(
        path=synth / "households" / "synth_hvac15min.csv", **kw))
    src.reset({"run_id": "t"})
    return src


def _frame(src, e, dt):
    return asyncio.run(src.frame(e, dt))


def test_occupancy_is_household_boolean(synth) -> None:
    src = _mk(synth)
    f = _frame(src, 0, 900)
    for hh in f.households:
        assert hh.occupants_present is None
        assert hh.occupants_sleeping is None
        assert hh.occupancy_semantics == (
            OccupancySemantics.HOUSEHOLD_PRESENCE_BOOLEAN)
        assert isinstance(hh.household_occupied, bool)


def test_total_kw_authoritative_and_unverified_flag(synth) -> None:
    src = _mk(synth)
    f = _frame(src, 0, 900)
    h0 = next(h for h in f.households if h.household_id == "0")
    assert h0.non_hvac_electric_power_W == pytest.approx(51.0)  # (0.02+0.031)kW
    assert h0.authoritative_power == "aggregate"
    assert "aggregate_composition_unverified" in h0.quality_flags
    assert h0.appliance_states["refrigerator_kw"] == pytest.approx(20.0)


def test_missing_total_kw_is_null_not_zero(synth) -> None:
    src = _mk(synth)
    f = _frame(src, 40 * 900, 900)   # cells 40..47 of hh2 are missing
    h2 = next(h for h in f.households if h.household_id == "2")
    assert h2.non_hvac_electric_power_W is None
    assert "total_kw_missing" in h2.quality_flags
    # appliance columns still reported as diagnostics
    assert h2.appliance_states is not None
    assert "aggregate_missing_appliances_diagnostic" in h2.quality_flags


def test_resample_900_to_300_conserves_energy_and_occupancy(synth) -> None:
    src = _mk(synth)
    day_energy_Wh = 0.0
    occ_bins = 0
    for k in range(96 * 3):
        f = _frame(src, k * 300, 300)
        h0 = f.households[0]
        if h0.non_hvac_electric_power_W is not None:
            day_energy_Wh += h0.non_hvac_electric_power_W * 300 / 3600.0
        if h0.household_occupied:
            occ_bins += 1
    # source: 92 cells x 0.051 kW + 4 washer cells x 0.951 kW, each 900s
    # = (92*0.051 + 4*0.951) * 0.25 kWh = 2.124 kWh = 2124 Wh
    assert day_energy_Wh == pytest.approx(2124.0, rel=1e-6)
    # hh0 occupied every cell in the fixture -> all 288 bins occupied
    assert occ_bins == 288
    # hh1 away for cells 24..79 -> occupied 24+16=40 cells = 120 bins
    occ1 = 0
    for k in range(288):
        f = _frame(src, k * 300, 300)
        if f.households[1].household_occupied:
            occ1 += 1
    assert occ1 == 120


def test_expand_to_members_declared(synth) -> None:
    src = _mk(synth, expand_to_members=True)
    f = _frame(src, 0, 900)
    h0 = f.households[0]
    assert h0.occupants_present == 2  # Total_number_members of hh0 fixture
    assert h0.occupancy_semantics == OccupancySemantics.COUNT
    assert "legacy_all_members_present" in h0.quality_flags


def test_frame_before_reset_raises(synth) -> None:
    src = Hvac15MinSource(Hvac15MinConfig(
        path=synth / "households" / "synth_hvac15min.csv"))
    with pytest.raises(RuntimeError):
        asyncio.run(src.frame(0, 300))
