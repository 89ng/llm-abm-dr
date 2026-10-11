"""Validate the fictional contract examples against the v0.1 models."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from urban_energy.contracts import (
    BehaviorFrame,
    DecisionBatch,
    FeedbackBatch,
    ObservationBatch,
    ScenarioConfig,
    StepResult,
    TransportMessageType,
    parse_transport_line,
)

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "handoff" / "examples"


def _load(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def test_scenario_validates() -> None:
    cfg = ScenarioConfig.model_validate(_load("scenario.json"))
    assert cfg.run_id == "synthetic-cold-room"
    assert cfg.households[0].C_J_K == 10_000_000.0


def test_behavior_frame_validates() -> None:
    frame = BehaviorFrame.model_validate(_load("behavior_frame.json"))
    assert frame.dt_s == 300
    assert frame.households[0].occupants_present == 1


def test_observation_validates() -> None:
    obs = ObservationBatch.model_validate(_load("observation.json"))
    assert obs.observation_delta_s == 0
    assert obs.persons[0].comfort_reference.low_C == 19.0


def test_decision_batch_validates() -> None:
    batch = DecisionBatch.model_validate(_load("decision_batch.json"))
    assert batch.decisions[0].requested_value == 20.5


def test_step_result_validates() -> None:
    step = StepResult.model_validate(_load("step_result.json"))
    hh = step.households[0]
    assert hh.capacity_limited is True
    assert step.next_state.households["h001"].room_target_C == 20.5


def test_step_result_physics_consistent() -> None:
    """The documented example is an analytic 1R1C update; verify the numbers."""
    import math

    step = StepResult.model_validate(_load("step_result.json"))
    hh = step.households[0]
    C, UA, T_out, gains, heat, dt, T0 = (
        1e7, 100.0, 0.0, 300.0, 3500.0, 300.0, 18.4)
    a = UA / C
    T_inf = (UA * T_out + gains + heat) / UA
    expected = T_inf + (T0 - T_inf) * math.exp(-a * dt)
    assert hh.temperature_end_C == pytest.approx(expected, abs=1e-6)
    # 1000 W over 3600 s is 1 kWh; here 3500 W over 300 s
    assert hh.thermal_delivered_kWh == pytest.approx(3500.0 * 300 / 3.6e6, rel=1e-9)
    assert hh.storage_change_J == pytest.approx(C * (hh.temperature_end_C - T0), rel=1e-9)


def test_feedback_validates() -> None:
    fb = FeedbackBatch.model_validate(_load("feedback.json"))
    assert fb.persons[0].comfort_state.continuous_discomfort_s == 300


def test_transport_jsonl() -> None:
    lines = [
        ln for ln in (EXAMPLES / "transport.jsonl").read_text().splitlines() if ln.strip()
    ]
    parsed = [parse_transport_line(ln) for ln in lines]
    assert parsed[0].message_type == TransportMessageType.BEHAVIOR_FRAME
    frame = parsed[0].behavior_frame()
    assert frame.households[0].household_id == "h001"
    assert parsed[1].message_type == TransportMessageType.FRAME_END
    assert parsed[1].complete is True
    assert parsed[1].expected_household_ids == ["h001"]
