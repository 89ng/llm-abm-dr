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


def test_naive_start_shares_coordinator_aware_anchor(epw):
    """R3-05: naive 12:00 on a summer day means 12:00 local wall time in the
    declared tz (CEST, +02) — i.e. standard-time 11:00. The provider must
    consume the coordinator's aware anchor, not re-attach fixed +01."""
    from zoneinfo import ZoneInfo
    aware = datetime(2025, 7, 15, 12, 0,
                     tzinfo=ZoneInfo("Europe/Zurich"))
    p = EpwWeatherProvider(epw, "2025-07-15T12:00:00",
                           calendar_start_dt=aware)
    s = p.slice_at(0, 3600)
    # [11:00,12:00) standard time -> EPW hour index 11
    assert s.outdoor_temperature_C == pytest.approx(
        epw.at(7, 15, 11).dry_bulb_C)
    # a naive datetime must not be accepted as the shared anchor
    with pytest.raises(ValueError, match="timezone-aware"):
        EpwWeatherProvider(epw, "2025-07-15T12:00:00",
                           calendar_start_dt=datetime(2025, 7, 15, 12, 0))


def test_runner_naive_summer_start_reads_dst_correct_cell(epw, tmp_path):
    """R3-05 end-to-end: calendar_start without offset + Europe/Zurich —
    the first observation renders +02:00 and the EPW read is the
    standard-time-11 cell, not hour 12."""
    from urban_energy.simulation.runner import run_closed_loop
    from urban_energy.contracts import ScenarioConfig

    epw_copy = tmp_path / "run.epw"
    epw_copy.write_text(Path(epw.path).read_text())
    sc = ScenarioConfig.model_validate({
        "schema_version": "0.1", "run_id": "naive-summer",
        "horizon_s": 600, "decision_check_s": 300, "physics_substep_s": 60,
        "calendar_start": "2025-07-15T12:00:00",   # naive: local Zurich time
        "calendar_timezone": "Europe/Zurich",
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "synthetic_fixture",
        "resident_policy": "survey_feedback_v0",
        "households": [{"household_id": "h1", "C_J_K": 1e7, "UA_W_K": 100.0,
                        "initial_temperature_C": 18.0,
                        "initial_target_C": 18.0,
                        "heating_capacity_W": 3000.0}],
        "persons": [{"person_id": "p1", "household_id": "h1"}],
        "weather": {"epw_path": str(epw_copy)},
    })
    wiring = {"policy": "survey_feedback_v0",
              "source": "synthetic_constant",
              "weather": {"solar": "off"}}
    asyncio.run(run_closed_loop(
        scenario=sc, wiring=wiring, run_dir=tmp_path / "r",
        config_dir=tmp_path, repo_root=tmp_path))
    obs = [json.loads(l) for l in
           (tmp_path / "r" / "trace" / "observations.jsonl")
           .read_text().splitlines()]
    assert obs[0]["calendar_time"] == "2025-07-15T12:00:00+02:00"
    steps = [json.loads(l) for l in
             (tmp_path / "r" / "trace" / "step_results.jsonl")
             .read_text().splitlines()]
    prov = steps[0]["weather_provenance"]
    # 'std:MM-DDT<H>+<span>' — 12:00 CEST is the standard-time-11 cell
    assert "std:07-15T11" in prov, prov
    # the consumed value is that cell's dry-bulb (provider cross-check)
    from zoneinfo import ZoneInfo
    p = EpwWeatherProvider(epw, None, emit_ghi=False,
                           calendar_start_dt=datetime(
                               2025, 7, 15, 12, 0,
                               tzinfo=ZoneInfo("Europe/Zurich")))
    assert p.slice_at(0, 300).outdoor_temperature_C == pytest.approx(
        epw.at(7, 15, 11).dry_bulb_C)


def test_missing_data_sentinel_raises_not_physics(epw, tmp_path):
    """Round-2: EPW missing-data sentinels (99.9 dry-bulb, 9999 GHI) must
    never enter physics — a missing required cell raises EpwCoverageError."""
    import copy
    import dataclasses
    epw2 = copy.copy(epw)
    pt = epw.at(2, 12, 0)
    epw2.cells = dict(epw.cells)
    epw2.cells[(2, 12, 0)] = dataclasses.replace(pt, dry_bulb_C=None)
    p = _provider(epw2, start="2025-02-12T00:00:00+01:00")
    with pytest.raises(EpwCoverageError):
        p.slice_at(0, 3600)
    # sentinel in the RAW parse maps to None rather than flowing through
    import re
    lines = (tmp_path / "sent.epw")
    raw = Path(epw.path).read_text().splitlines()
    for i, ln in enumerate(raw):
        if ln.startswith("2000,2,12,1,") or re.match(r"^\d+,2,12,1,", ln):
            parts = ln.split(",")
            parts[6] = "99.9"   # dry-bulb sentinel
            parts[13] = "9999"  # GHI sentinel
            raw[i] = ",".join(parts)
            break
    lines.write_text("\n".join(raw))
    epw3 = parse_epw(lines)
    cell = epw3.at(2, 12, 0)
    assert cell.dry_bulb_C is None and cell.ghi_W_m2 is None
    with pytest.raises(EpwCoverageError):
        _provider(epw3, start="2025-02-12T00:00:00+01:00").slice_at(0, 3600)


def test_solar_aperture_validation(epw):
    """0 aperture is a valid declaration; missing and negative are not."""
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
    from urban_energy.parameters.thermal import params_from_scenario
    params = params_from_scenario(sc, household_overrides={})
    # missing -> error
    with pytest.raises(ValueError, match="solar_aperture_factor"):
        make_weather_provider(sc, {"weather": {}}, None, None,
                              thermal_params=params)
    # negative -> error
    with pytest.raises(ValueError, match="finite and >= 0"):
        make_weather_provider(sc, {"weather": {}}, None, None,
                              household_overrides={
                                  "h1": {"solar_aperture_factor": -4.0}},
                              thermal_params=params)
    # explicit zero -> valid (declared no-aperture; provider still serves GHI,
    # the thermal gain layer multiplies by 0)
    prov = make_weather_provider(
        sc, {"weather": {}}, None, None,
        household_overrides={"h1": {"solar_aperture_factor": 0.0}},
        thermal_params=params)
    assert prov.slice_at(0, 300).solar_gain_W >= 0.0


def test_weather_identity_bound_to_checkpoint(epw, tmp_path):
    """R2-06: changing the EPW between partial run and resume is refused;
    an unchanged file resumes to identical final state."""
    from urban_energy.simulation.runner import run_closed_loop
    from urban_energy.contracts import ScenarioConfig
    import asyncio, json, re

    epw_copy = tmp_path / "review.epw"
    raw = Path(epw.path).read_text()
    epw_copy.write_text(raw)

    def scenario_dict():
        return {
            "schema_version": "0.1", "run_id": "w-resume", "horizon_s": 7200,
            "decision_check_s": 300, "physics_substep_s": 60,
            "calendar_start": "2025-02-12T00:00:00+01:00",
            "equipment_mode": "ideal_room_tracking",
            "behavior_source": "synthetic_fixture",
            "resident_policy": "survey_feedback_v0",
            "households": [{"household_id": "h1", "C_J_K": 1e7,
                            "UA_W_K": 100.0, "initial_temperature_C": 18.0,
                            "initial_target_C": 18.0,
                            "heating_capacity_W": 3000.0}],
            "persons": [{"person_id": "p1", "household_id": "h1"}],
            "weather": {"epw_path": str(epw_copy)},
        }

    wiring = {"policy": "survey_feedback_v0",
              "source": "synthetic_constant",
              "weather": {"solar": "off"}}
    sc = ScenarioConfig.model_validate(scenario_dict())
    run_dir = tmp_path / "part"
    status = asyncio.run(run_closed_loop(
        scenario=sc, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=tmp_path, max_ticks=12))
    assert status["status"] == "partial"
    ckpt = json.loads((run_dir / "checkpoint.json").read_text())
    assert ckpt["weather"]["sha256"]

    # mutate only hours AFTER the checkpoint (t > 3600 s -> hour >= 1)
    lines = raw.splitlines()
    for i, ln in enumerate(lines):
        if re.match(r"^\d+,2,12,[2-9],", ln):
            parts = ln.split(",")
            parts[6] = "30.0"   # was ~10 degC range; obvious change
            lines[i] = ",".join(parts)
    epw_copy.write_text("\n".join(lines))
    with pytest.raises(ValueError, match="weather input changed"):
        asyncio.run(run_closed_loop(
            scenario=sc, wiring=wiring, run_dir=run_dir,
            config_dir=tmp_path, repo_root=tmp_path, resume_state=ckpt))

    # unchanged file resumes cleanly and matches a straight-through run
    epw_copy.write_text(raw)
    status = asyncio.run(run_closed_loop(
        scenario=sc, wiring=wiring, run_dir=run_dir,
        config_dir=tmp_path, repo_root=tmp_path, resume_state=ckpt))
    assert status["status"] == "completed"
    full_dir = tmp_path / "full"
    asyncio.run(run_closed_loop(
        scenario=sc, wiring=wiring, run_dir=full_dir,
        config_dir=tmp_path, repo_root=tmp_path))
    def last_T(d):
        steps = [json.loads(l) for l in
                 (d / "trace" / "step_results.jsonl").read_text().splitlines()]
        return steps[-1]["next_state"]["households"]["h1"]["T_air_C"]
    assert last_T(run_dir) == pytest.approx(last_T(full_dir))
