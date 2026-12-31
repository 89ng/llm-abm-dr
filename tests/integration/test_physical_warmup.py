"""Physical initial conditions must be independent of the resident policy."""

import asyncio
import json
from copy import deepcopy

import pytest

from urban_energy.contracts import ScenarioConfig
from urban_energy.parameters.thermal import params_from_scenario
from urban_energy.parameters.thermal.r2c2_iso import build_iso_2r2c_params
from urban_energy.simulation.runner import run_closed_loop
from urban_energy.study.comfort_metrics import (
    TemperatureSegment,
    paired_evening_metrics,
)
from urban_energy.study.warmup import PhysicalWarmupArtifact, run_physical_warmup
from urban_energy.thermal.backend import initial_state_from_scenario

PREFIX = 14 * 86400


def config(tmp_path, alpha=1.0, mode="wcc_proportional_terminal", duration=PREFIX + 1800):
    scenario = ScenarioConfig.model_validate(
        {
            "run_id": "warm",
            "calendar_start": "2025-01-01T17:00:00+01:00",
            "horizon_s": duration,
            "decision_check_s": 900,
            "physics_substep_s": 300,
            "thermal_model": "rc_2r2c",
            "equipment_mode": mode,
            "resident_policy": "survey_feedback_v0",
            "behavior_source": "synthetic_fixture",
            "households": [
                {
                    "household_id": "0",
                    "building_id": "b",
                    "C_J_K": 18e6,
                    "UA_W_K": 130,
                    "initial_temperature_C": 19.5,
                    "initial_mass_temperature_C": 18.5,
                    "initial_target_C": 21,
                    "heating_source": "heat_pump",
                    "cop": 3.0,
                }
            ],
            "persons": [
                {
                    "person_id": "hh_0000",
                    "household_id": "0",
                    "T_pref_C": 21,
                    "comfort_low_C": 19,
                    "comfort_high_C": 22,
                }
            ],
            "weather": {"outdoor_temperature_C": -2, "solar_gain_W": 0},
        }
    )
    wiring = {
        "buildings": {"b": {"building_id": "b"}},
        "household_overrides": {
            "0": {
                "r2c2_iso": {"emitter_kind": "radiator"},
                "area_m2": 86,
                "emitter": {"ua_emitter_W_K": 215, "max_flow_kg_s": 0.09},
                "wcc": {"t_supply_ref_C": 45, "t_out_ref_C": 0},
                "terminal": {"room_feedback_alpha": alpha},
            }
        },
        "source": {"kind": "synthetic_constant", "occupants_present": 1},
        "policy": {"kind": "llm", "llm": {"mode": "invalid_if_warmup_constructs_a_policy"}},
    }
    return {"scenario": scenario, "wiring": wiring, "config_dir": tmp_path, "repo_root": tmp_path}


def trace(directory, name):
    return [json.loads(s) for s in (directory / "trace" / f"{name}.jsonl").read_text().splitlines()]


def test_explicit_and_iso_nodes_validate(tmp_path):
    kwargs = config(tmp_path)
    scenario = kwargs["scenario"]
    overrides = kwargs["wiring"]["household_overrides"]
    expected = build_iso_2r2c_params(86, 130, 18e6)
    assert params_from_scenario(scenario, household_overrides=overrides).households["0"].r2c2 == expected
    assert initial_state_from_scenario(scenario)["households"]["0"]["t_mass_C"] == 18.5
    scenario.households[0].initial_mass_temperature_C = None
    assert initial_state_from_scenario(scenario)["households"]["0"]["t_mass_C"] == 19.5
    overrides["0"].pop("r2c2_iso")
    with pytest.raises(ValueError, match="requires explicit"):
        params_from_scenario(scenario, household_overrides=overrides)
    for value in (expected, expected.model_dump()):
        overrides["0"]["r2c2"] = value
        assert (
            params_from_scenario(scenario, household_overrides=overrides).households["0"].r2c2
            == expected
        )
    overrides["0"]["r2c2"]["c_mass_J_K"] = float("inf")
    with pytest.raises(ValueError, match="c_mass_J_K"):
        params_from_scenario(scenario, household_overrides=overrides)
    overrides["0"].pop("r2c2")
    scenario.households[0].r2c2 = expected
    assert params_from_scenario(scenario, household_overrides=overrides).households["0"].r2c2 == expected


@pytest.mark.parametrize("alpha", [0.25, 1.0])
def test_matched_warmup_forks_to_fresh_policies_and_resumes(tmp_path, alpha):
    kwargs = config(tmp_path, alpha)
    warm = tmp_path / "warm"
    artifact = asyncio.run(run_physical_warmup(**kwargs, run_dir=warm))
    loaded = PhysicalWarmupArtifact.read(warm / "physical_warmup.json")
    assert loaded == artifact
    initial = loaded.state.households["0"]
    assert initial.t_air_C != initial.t_mass_C and initial.room_target_C == 21
    assert "b" in loaded.state.buildings and loaded.state.elapsed_s == PREFIX
    assert "resident_policy" not in loaded.model_dump()
    assert loaded.calendar_time == "2025-01-15T17:00:00+01:00"
    for kind in ("survey_feedback_v0", "as1", "llm"):
        folder = tmp_path / kind
        kwargs["scenario"].run_id = kind
        kwargs["wiring"]["policy"] = {"kind": kind}
        if kind != "survey_feedback_v0":
            kwargs["wiring"]["policy"].update(
                persona={"texts": {"hh_0000": "A resident at home."}, "variant": "original"},
                llm={
                    "mode": "scripted" if kind == "as1" else "mock",
                    "mock_action": {"action_type": "hold", "reason": "comfortable"},
                },
            )
        status = asyncio.run(run_closed_loop(**kwargs, run_dir=folder, physical_warmup=loaded))
        assert status["status"] == "completed" and status["steps"] == 2
        obs = trace(folder, "observations")[0]
        assert obs["previous_snapshot_id"] is None and obs["observation_delta_s"] == 0
        assert obs["calendar_time"] == loaded.calendar_time
        assert obs["persons"][0]["comfort_state"]["occupied_degree_hours"] == 0
        first = trace(folder, "comfort_segments")[0]
        assert (first["t_start_C"], first["t_mass_start_C"]) == (initial.t_air_C, initial.t_mass_C)
        assert len(trace(folder, "comfort_segments")) == 6
    assert loaded == artifact
    kwargs["scenario"].run_id = "survey_feedback_v0"
    kwargs["wiring"]["policy"] = {"kind": "survey_feedback_v0"}
    resumed = tmp_path / "resumed"
    asyncio.run(run_closed_loop(**kwargs, run_dir=resumed, physical_warmup=loaded, max_ticks=1))
    cp = json.loads((resumed / "checkpoint.json").read_text())
    asyncio.run(run_closed_loop(**kwargs, run_dir=resumed, resume_state=cp))
    assert trace(resumed, "step_results") == trace(tmp_path / "survey_feedback_v0", "step_results")
    del cp["thermal_backend"]["state"]["households"]["0"]["t_mass_C"]
    with pytest.raises(ValueError, match="t_mass_C"):
        asyncio.run(run_closed_loop(**kwargs, run_dir=resumed, resume_state=cp))
    changed = deepcopy(kwargs)
    changed["wiring"]["household_overrides"]["0"]["terminal"]["room_feedback_alpha"] = 1.25 - alpha
    with pytest.raises(ValueError, match="configuration mismatch"):
        asyncio.run(run_closed_loop(**changed, run_dir=tmp_path / "bad", physical_warmup=loaded))
    kwargs["scenario"].weather.outdoor_temperature_C = 2
    with pytest.raises(ValueError, match="weather mismatch"):
        asyncio.run(run_closed_loop(**kwargs, run_dir=tmp_path / "bad", physical_warmup=loaded))


def test_hysteresis_latch_and_control_survive_fork(tmp_path):
    kwargs = config(tmp_path, mode="wcc_hysteresis_terminal", duration=1800)
    artifact = asyncio.run(run_physical_warmup(**kwargs, run_dir=tmp_path / "warm", warmup_s=900))
    assert isinstance(artifact.state.households["0"].latch_open, bool)
    kwargs["wiring"]["policy"] = "survey_feedback_v0"
    asyncio.run(run_closed_loop(**kwargs, run_dir=tmp_path / "arm", physical_warmup=artifact))
    kwargs["wiring"]["policy"] = "scripted_feedback"
    asyncio.run(run_closed_loop(**kwargs, run_dir=tmp_path / "all"))
    assert (
        trace(tmp_path / "arm", "step_results")[0]["next_state"]
        == (trace(tmp_path / "all", "step_results")[-1]["next_state"])
    )


def test_online_and_paired_metrics_agree_across_actual_substeps(tmp_path):
    paths, observed = [], []
    for index, (alpha, dt) in enumerate(((1.0, 900), (0.25, 721))):
        kwargs = config(tmp_path, alpha, duration=6 * 3600)
        kwargs["scenario"].decision_check_s = dt
        kwargs["scenario"].households[0].initial_temperature_C = 17
        kwargs["wiring"]["policy"] = "survey_feedback_v0"
        directory = tmp_path / str(index)
        asyncio.run(run_closed_loop(**kwargs, run_dir=directory, checkpoint_interval_ticks=1000))
        segments = trace(directory, "comfort_segments")
        paths.append([TemperatureSegment.from_trace(row, "hh_0000") for row in segments])
        cp = json.loads((directory / "checkpoint.json").read_text())
        observed.append(cp["comfort_evaluator"]["internal"]["hh_0000"]["normative"])
    for name, threshold, operative in (("c19_Kh", 19, False), ("operative_c20_Kh", 20, True)):
        metrics = paired_evening_metrics(
            paths[0], paths[1], day_start_s=-17 * 3600, threshold_C=threshold, operative=operative
        )
        assert metrics.baseline_cold_Kh == pytest.approx(observed[0][name])
        assert metrics.arm_cold_Kh == pytest.approx(observed[1][name])
        assert metrics.service_Kh > 0
