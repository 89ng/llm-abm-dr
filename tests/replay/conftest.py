from __future__ import annotations

from pathlib import Path

import pytest

from urban_energy.contracts import ScenarioConfig

SYNTH = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "synthetic"


@pytest.fixture(scope="session")
def synth() -> Path:
    return SYNTH


@pytest.fixture
def scenario() -> ScenarioConfig:
    return ScenarioConfig.model_validate({
        "schema_version": "0.1",
        "run_id": "replay-test",
        "horizon_s": 1800,
        "decision_check_s": 300,
        "physics_substep_s": 60,
        "equipment_mode": "ideal_room_tracking",
        "behavior_source": "archived_trace",
        "resident_policy": "scripted_feedback",
        "id_namespace": "synthetic_fixture_v1",
        "permissions": {"p1": ["request_local_setpoint", "accept_dr",
                             "decline_dr", "withdraw_dr"]},
        "households": [{
            "household_id": "h1", "building_id": "b1",
            "C_J_K": 1e7, "UA_W_K": 120.0,
            "initial_temperature_C": 17.0, "initial_target_C": 20.0,
            "heating_capacity_W": 3000.0, "heating_source": "fixture",
            "cop": 1.0, "parameter_source": "synthetic"}],
        "persons": [{
            "person_id": "p1", "household_id": "h1",
            "T_pref_C": 21.0, "comfort_low_C": 19.0,
            "comfort_high_C": 24.0, "trait_source": "synthetic"}],
        "weather": {"outdoor_temperature_C": -2.0, "solar_gain_W": 0.0,
                    "source": "synthetic_constant"},
    })




