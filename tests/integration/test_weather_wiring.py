"""EPW weather provider: sim-clock → EPW cell mapping, sub-hour resampling,
boundary semantics, and end-to-end runner evidence of time-varying weather.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from urban_energy.behavior.adapters.epw import parse_epw
from urban_energy.simulation.weather import (
    EpwCoverageError,
    EpwWeatherProvider,
    make_weather_provider,
)

REPO = Path(__file__).resolve().parents[2]
EPW_PATH = REPO / "data" / "local" / "raw" / "weather" / \
    "CHE_VD_Lausanne.Intl.AP.067100_TMYx.epw"


@pytest.fixture(scope="module")
def epw():
    if not EPW_PATH.exists():
        pytest.skip("Lausanne EPW not present locally")
    return parse_epw(EPW_PATH)


def _provider(epw, start="2025-02-12T00:00:00+01:00", **kw):
    return EpwWeatherProvider(epw, start, **kw)


def test_hour_cells_map_standard_time(epw):
    p = _provider(epw)
    # elapsed 0 = 00:00-01:00 local standard time -> hour_index 0
    s0 = p.slice_at(0, 3600)
    cell = epw.at(2, 12, 0)
    assert s0.outdoor_temperature_C == pytest.approx(cell.dry_bulb_C)
    s5 = p.slice_at(5 * 3600, 3600)
    assert s5.outdoor_temperature_C == pytest.approx(
        epw.at(2, 12, 5).dry_bulb_C)


def test_hour24_and_cross_day(epw):
    p = _provider(epw)
    # hour=24 in the file is hour_index 23: 23:00-24:00
    s23 = p.slice_at(23 * 3600, 3600)
    assert s23.outdoor_temperature_C == pytest.approx(
        epw.at(2, 12, 23).dry_bulb_C)
    # crossing midnight: 23:30-00:30 spans hour 23 of day 12 and hour 0 of 13
    s = p.slice_at(int(23.5 * 3600), 3600)
    a, b = epw.at(2, 12, 23).dry_bulb_C, epw.at(2, 13, 0).dry_bulb_C
    assert s.outdoor_temperature_C == pytest.approx((a + b) / 2)


def test_sub_hour_resample_is_overlap_weighted(epw):
    p = _provider(epw)
    # 15-min slice inside hour 10 -> exactly that cell
    s = p.slice_at(10 * 3600, 900)
    assert s.outdoor_temperature_C == pytest.approx(
        epw.at(2, 12, 10).dry_bulb_C)
    # 10:45-11:45 = 1/4 cell10 + 3/4 cell11
    s2 = p.slice_at(int(10.75 * 3600), 3600)
    a, b = (epw.at(2, 12, 10).dry_bulb_C,
            epw.at(2, 12, 11).dry_bulb_C)
    assert s2.outdoor_temperature_C == pytest.approx(0.25 * a + 0.75 * b)


def test_radiation_is_interval_mean(epw):
    p = _provider(epw)
    s = p.slice_at(12 * 3600, 3600)
    assert s.solar_gain_W == pytest.approx(
        epw.at(2, 12, 12).ghi_W_m2)


def test_year_end_wraps_to_stitched_year(epw):
    # a sim starting Dec 31 runs past midnight into Jan 1 cells
    p = _provider(epw, start="2025-12-31T23:00:00+01:00")
    s = p.slice_at(1800, 3600)   # 23:30-00:30 -> Dec31 h23 + Jan1 h0
    a, b = epw.at(12, 31, 23).dry_bulb_C, epw.at(1, 1, 0).dry_bulb_C
    assert s.outdoor_temperature_C == pytest.approx((a + b) / 2)


def test_dst_calendar_time_maps_to_standard_time(epw):
    # a summer calendar timestamp (+02:00 DST) must land on standard-time
    # cells: 12:00+02:00 -> 11:00 standard time -> hour_index 11
    p = _provider(epw, start="2025-07-15T12:00:00+02:00")
    s = p.slice_at(0, 3600)
    assert s.outdoor_temperature_C == pytest.approx(
        epw.at(7, 15, 11).dry_bulb_C)


def test_missing_cell_raises_not_substituted(epw):
    # partial file: keep only Jan cells
    from urban_energy.behavior.adapters.epw import EpwFile
    partial = EpwFile(path=epw.path, location=epw.location,
                      data_periods=epw.data_periods)
    partial.cells = {k: v for k, v in epw.cells.items() if k[0] == 1}
    p = _provider(partial, start="2025-02-12T00:00:00+01:00")
    with pytest.raises(EpwCoverageError):
        p.slice_at(0, 3600)


def test_epw_requires_aperture_or_explicit_off():
    from urban_energy.contracts import ScenarioConfig
    raw = {
        "schema_version": "0.1", "run_id": "t", "horizon_s": 600,
        "decision_check_s": 300, "physics_substep_s": 60,
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "survey_feedback_v0",
        "households": [{"household_id": "h1", "C_J_K": 1e7, "UA_W_K": 100.0,
                        "initial_temperature_C": 18.0,
                        "heating_capacity_W": 3000.0}],
        "persons": [{"person_id": "p1", "household_id": "h1"}],
        "weather": {"epw_path": str(EPW_PATH)},
    }
    sc = ScenarioConfig.model_validate(raw)
    with pytest.raises(ValueError, match="solar_aperture_factor"):
        make_weather_provider(sc, {"weather": {}}, None, None,
                              household_overrides={})
    # explicit off is allowed
    prov = make_weather_provider(sc, {"weather": {"solar": "off"}},
                                 None, None, household_overrides={})
    assert prov.slice_at(0, 300).solar_gain_W == 0.0


def test_epw_closed_loop_consumes_varying_weather(tmp_path):
    """End-to-end: the shipped epw config runs and the step trace records a
    different EPW cell per hour (not a constant substitute)."""
    if not EPW_PATH.exists():
        pytest.skip("Lausanne EPW not present locally")
    from urban_energy.simulation.runner import load_wiring, run_closed_loop

    scenario, wiring = load_wiring(REPO / "configs" / "epw_closed_loop.yaml")
    scenario = scenario.model_copy(update={"horizon_s": 7200})
    run_dir = tmp_path / "epw-run"
    status = asyncio.run(run_closed_loop(
        scenario=scenario, wiring=wiring, run_dir=run_dir,
        config_dir=REPO / "configs", repo_root=REPO))
    assert status["status"] == "completed"
    assert status["weather"]["kind"] == "epw"
    provs = [
        json.loads(l)["weather_provenance"]
        for l in (run_dir / "trace" / "step_results.jsonl")
            .read_text().splitlines()
    ]
    hours = {p.split("std:")[1].split("+")[0] for p in provs}
    assert len(hours) >= 2, "weather provenance must advance through EPW cells"
