"""Parameter lock, latent demand, and the private-meter closed-loop adapter."""

import asyncio
import csv
import json
import pickle
from dataclasses import fields
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from urban_energy.behavior.llm.persona_v4 import load_persona_evidence
from urban_energy.contracts import ScenarioConfig
from urban_energy.nonhvac_fast import (
    ApplianceParameters,
    Traces,
    assemble_days,
    compile_population,
    obligation_balance,
    render_day,
    simulate,
)
from urban_energy.nonhvac_fast.compiler import ACTIVITIES
from urban_energy.nonhvac_fast.events import events
from urban_energy.nonhvac_fast.ledger import schedule
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.simulation.sources import NonHVACFastBehaviorSource

ROOT = Path(__file__).resolve().parents[2]


def test_parameter_lock_covers_defaults_and_nested_overrides(tmp_path):
    p = ApplianceParameters.default()
    assert len(fields(p)) == 118
    assert p.EXCLUDED_LOAD_APPLIANCES == {"microwave", "kettle"}
    assert (p.base_sensible_fraction, p.wet_sensible_fraction) == (0.9, 0.5)
    for key, value in [
        ("base_sensible_fraction", 0.91),
        ("wet_sensible_fraction", 0.49),
        ("EXCLUDED_LOAD_APPLIANCES", ["microwave"]),
        (
            "APARTMENT_BASE_LOAD_BY_MEMBERS_KW",
            {"1": {"median": p.APARTMENT_BASE_LOAD_BY_MEMBERS_KW[1]["median"] + 0.0001}},
        ),
    ]:
        assert p.with_overrides({key: value}).sha256() != p.sha256()
    before = p.sha256()
    with pytest.raises(TypeError):
        p.WET_APPLIANCE_PROGRAM_MIX["washer"][0]["energy"][0] = 5
    with pytest.raises(TypeError):
        p.APARTMENT_BASE_LOAD_BY_MEMBERS_KW[1]["median"] = 0
    with pytest.raises(AttributeError):
        p.EXCLUDED_LOAD_APPLIANCES.add("dryer")
    with pytest.raises(ValueError):
        p.lighting[0] = 0
    path = tmp_path / "params.json"
    p.to_json(path)
    raw = json.loads(path.read_text())
    raw["EXCLUDED_LOAD_APPLIANCES"].reverse()
    copy = p.with_overrides(dict(reversed(list(raw.items()))))
    raw["APPLIANCE_COUNT_COLS"].clear()
    assert copy.sha256() == before == p.sha256() == pickle.loads(pickle.dumps(p)).sha256()


def test_latent_requests_and_unserved_profiles_survive_without_slots():
    p = ApplianceParameters.default()
    app = {k: np.zeros((1, 24), bool) for k in ("oven", "electric_stove", "washer", "dryer")}
    app["washer"][0, 19] = app["dryer"][0, 19] = True
    absent = np.zeros((1, 96), bool)
    _, jobs = events(app, absent, 2, np.random.default_rng(17), p, exact=False)
    assert len(jobs[0]) == 2 and all(job.slot is None for job in jobs[0])
    carry = []
    wet, cycles = schedule(0, absent, jobs, p, float, carry=carry)
    assert not wet.any() and list(cycles["predecessor_cycle_id"]) == [-1, 0]
    assert len(carry) == 2 and carry[1]["predecessor_cycle_id"] == 0
    balance = obligation_balance(cycles)
    assert balance["requested"] == balance["pending"] == 2
    assert balance["sampled_kwh"] == balance["remaining_kwh"] > 0
    assert sum(sum(r["remaining_w"]) for r in carry) / 4000 == pytest.approx(balance["remaining_kwh"])
    cancelled = obligation_balance(cycles, cancelled={(0, 1): "drying outside"})
    assert cancelled["pending"] == cancelled["cancelled"] == 1
    assert cancelled["remaining_kwh"] + cancelled["cancelled_kwh"] == pytest.approx(
        balance["sampled_kwh"]
    )


def test_exact_replay_preserves_placement_api_and_separate_missing_programs():
    app = {
        k: np.zeros(24, bool)
        for k in (
            "oven",
            "electric_stove",
            "washer",
            "dryer",
            "television",
            "desktop_and_laptop",
            "refrigerator",
        )
    }
    app["washer"][14] = app["dryer"][14] = True
    sim = {
        "sim_row": {
            "Total_number_members": 1,
            "rooms": 2,
            "housing_type": "House",
            "television_count": 0,
            "desktop_and_laptop_count": 0,
            "desktop_and_laptop_usage": 0,
            "refrigerator_count": 1,
        },
        "occ_24": np.zeros(24),
        "act_seqs": {"sleeping": np.zeros(24)},
        "app_use": app,
    }
    day = render_day(sim, np.random.default_rng(12))
    assert not day[2] and len(day[2].obligations) == 2
    times = [datetime(2025, 1, 1) + timedelta(minutes=15 * i) for i in range(97)]
    _, _, placed, pending = assemble_days("h", times, [day], include_unplaced=True)
    assert not placed and len(pending) == 2
    for job in pending:
        assert sum(job["remaining_w"]) / 4000 == pytest.approx(job["full_cycle_kwh"])


def test_running_complete_and_pending_energy():
    p = ApplianceParameters.default()
    carry = []
    wet, rows = schedule(
        0,
        np.ones(96, bool),
        [[(0, 0, np.full(2, 200.0)), (1, 95, np.full(4, 400.0)), (2, 95, np.full(2, 600.0))]],
        p,
        float,
        carry=carry,
    )
    for seconds in (301, 900, 1201):
        prefix = obligation_balance(rows, elapsed_s=seconds, wet_w=wet[None])
        assert prefix["running"] == prefix["requested"] == 1
        assert prefix["delivered_kwh"] == pytest.approx(seconds * 200 / 3.6e6)
        assert prefix["delivered_kwh"] + prefix["remaining_kwh"] == pytest.approx(0.1)
    assert obligation_balance(rows, elapsed_s=1800, wet_w=wet[None])["completed"] == 1
    balance = obligation_balance(rows)
    assert balance["requested"] == 3
    assert balance["completed"] == balance["pending"] == balance["running"] == 1
    assert balance["delivered_kwh"] == wet.sum() / 4000 == 0.2
    assert balance["sampled_kwh"] == pytest.approx(0.8)
    assert balance["remaining_kwh"] == pytest.approx(0.6)
    assert len(carry[0]["remaining_w"]) == 3 and len(carry[1]["remaining_w"]) == 2


def test_survey_bound_replay_private_power_and_cell_boundaries(tmp_path):
    data = ROOT / "data/local"
    evidence = load_persona_evidence(data)
    profiles = [evidence[k] for k in ("hh_0233", "hh_0547", "hh_0005")]
    ids = {p.household_id for p in profiles}
    with (data / "raw/households/hvac_flexibility_household_dataset.csv").open() as stream:
        roster = [
            {k: v for k, v in row.items() if k not in ("Home", "Address")}
            for row in csv.DictReader(stream)
            if row["household_id"] in ids
        ]
    bundle = compile_population(
        roster, tmp_path / "population", survey=[p.compiler_row() for p in profiles]
    )
    traces = simulate(bundle, n_days=2, start_date="2025-01-01")
    assert traces.metadata["5"]["deadlines"]["washer"] is None
    assert traces.metadata["547"]["deadlines"]["washer"] == 45
    assert traces.metadata["233"]["fixed"]["dishwasher_count"] == 1
    assert traces.metadata["547"]["fixed"]["dishwasher_count"] == 0
    # Force simultaneous private and shared loads to isolate the meter boundary.
    idx = traces.ids.index("547")
    traces.occupancy[idx, 0] = True
    traces.sleeping[idx, 0] = False
    traces.activities[idx, 0] = [True, True, False, False, False, False]
    traces.wet_w[idx, 0] = [100, 200, 0, 900, 500]
    traces.private_meter_w[idx, 0] = 500
    traces.private_gain_w[idx, 0] = 330
    path = tmp_path / "source"
    traces.write(path)
    with pytest.raises(ValueError, match="hash mismatch"):
        NonHVACFastBehaviorSource(Traces.read(path), expected_sha256="0" * 64)
    scenario = ScenarioConfig.model_validate(
        {
            "run_id": "fast",
            "calendar_start": "2025-01-01T00:00:00+01:00",
            "horizon_s": 1800,
            "decision_check_s": 1200,
            "physics_substep_s": 300,
            "equipment_mode": "ideal_room_tracking",
            "resident_policy": "survey_feedback_v0",
            "behavior_source": "archived_trace",
            "households": [
                {
                    "household_id": "547",
                    "C_J_K": 18e6,
                    "UA_W_K": 130,
                    "initial_temperature_C": 20,
                    "initial_target_C": 20,
                    "heating_source": "heat_pump",
                    "cop": 3,
                }
            ],
            "persons": [{"person_id": "hh_0547", "household_id": "547"}],
            "weather": {"outdoor_temperature_C": 0, "solar_gain_W": 0},
        }
    )
    wiring = {
        "source": {"kind": "nonhvac_fast", "path": str(path)},
        "events": [{"event_id": "cut", "effective_sim_s": 301, "event_type": "notice"}],
    }
    directory = tmp_path / "run"
    args = {
        "scenario": scenario,
        "wiring": wiring,
        "run_dir": directory,
        "config_dir": tmp_path,
        "repo_root": ROOT,
    }
    asyncio.run(run_closed_loop(**args, max_ticks=1))
    cp = json.loads((directory / "checkpoint.json").read_text())
    assert cp["behavior_source"]["appliance_sha256"] == traces.appliance_sha256
    status = asyncio.run(run_closed_loop(**args, resume_state=cp))
    assert status["status"] == "completed"

    def trace(name):
        return [
            json.loads(line) for line in (directory / "trace" / f"{name}.jsonl").read_text().splitlines()
        ]

    frames = trace("behavior_frames")
    assert [f["dt_s"] for f in frames] == [301, 599, 900]
    first = frames[0]["households"][0]
    assert first["occupants_present"] == 1
    assert first["non_hvac_electric_power_W"] == 500
    assert first["non_hvac_sensible_gain_W"] == 330
    assert set(first["activity_indicators"]) == set(ACTIVITIES)
    assert first["activity_indicators"]["laundry"] and first["activity_code"] == "cook"
    steps = trace("step_results")
    assert steps[0]["households"][0]["internal_and_solar_gain_W_avg"] == 420
    assert sum(s["households"][0]["non_hvac_electricity_kWh"] for s in steps[:2]) == pytest.approx(0.125)
