"""Independent hand-calculated checks for research metrics, not policy behavior."""
import json
import gzip

import pytest

from urban_energy.study.metrics import CARRIERS, extract_run, pair_metrics


def _fixture(tmp_path):
    """Three unequal intervals; the middle interval's representative is away."""
    scenario = {
        "households": [{"household_id": "h"}],
        "persons": [{"person_id": "p", "household_id": "h",
                     "comfort_low_C": 19., "comfort_high_C": 22.}],
    }
    # The cold triangle is 0.5 K * 150 s. The hot triangle is 0.5 K * 450 s.
    specs = [(0, 300, 18., 20., True, 1., 1/48, 0., 150),
             (300, 900, 20., 23., False, 2., 1/48, 0., 150),
             (900, 1800, 23., 21., None, 3., 1/48, 1/16, 600)]
    traces = {k: [] for k in ("step_results", "feedback", "behavior_frames", "observations")}
    for i, (a, b, t0, t1, presence, energy, cold, hot, discomfort) in enumerate(specs):
        cs = dict(occupied_cold_degree_hours=cold, occupied_hot_degree_hours=hot,
                  occupied_degree_hours=cold+hot, uncomfortable_occupied_s=discomfort)
        carriers = {c: 0. for c in CARRIERS}
        carriers["unknown"] = energy/2
        traces["step_results"].append(dict(
            tick_id=i, elapsed_s=a, interval_end_s=b, dt_s=b-a,
            households=[dict(household_id="h", thermal_delivered_kWh=energy,
                hvac_final_energy_kWh=carriers, non_hvac_electricity_kWh=.1,
                capacity_limited=i == 1, temperature_start_C=t0, temperature_end_C=t1,
                heating_delivered_W_avg=energy*3.6e6/(b-a), energy_balance_residual_J=0.)],
            next_state={"households": {"h": {"room_target_C": 20.}}}))
        traces["feedback"].append(dict(elapsed_s=b, persons=[dict(
            person_id="p", household_id="h", comfort_state=cs, dr_event=None)], action_outcomes=[]))
        # Household occupancy deliberately disagrees with representative presence.
        traces["behavior_frames"].append(dict(elapsed_s=a, households=[dict(
            household_id="h", household_occupied=True, occupants_present=2)]))
        traces["observations"].append(dict(elapsed_s=a, persons=[dict(
            person_id="p", household_id="h", presence=presence, requested_setpoint_C=20.)]))
    trace = tmp_path / "trace"
    trace.mkdir()
    for key, values in traces.items():
        (trace / f"{key}.jsonl").write_text("".join(json.dumps(v)+"\n" for v in values))
    return scenario, traces


def test_unequal_dt_cumulative_comfort_and_unknown_energy(tmp_path):
    scenario, _ = _fixture(tmp_path)
    got = extract_run(tmp_path, scenario, {"all": (0, 1800), "later": (300, 1800)})
    all_, later = got
    assert all_["thermal_kWh"] == pytest.approx(6.)
    assert all_["hvac_unknown_kWh"] == pytest.approx(3.)
    assert all_["hvac_electricity_kWh"] == 0.
    assert all_["occupied_h"] == pytest.approx(1/3)
    assert all_["capacity_limited_h"] == pytest.approx(1/6)
    assert all_["mean_temperature_C"] == pytest.approx(64/3)
    assert all_["occupied_cold_degree_hours"] == pytest.approx(1/48)
    assert all_["occupied_hot_degree_hours"] == pytest.approx(1/16)
    assert all_["uncomfortable_occupied_s"] == 600
    assert later["occupied_cold_degree_hours"] == 0.
    assert later["occupied_hot_degree_hours"] == pytest.approx(1/16)
    assert later["uncomfortable_occupied_s"] == 450


def test_display_density_preserves_complete_statistics(tmp_path):
    scenario, _ = _fixture(tmp_path)
    dense = extract_run(tmp_path, scenario, {"all": (0, 1800)}, display_stride=1)
    sparse = extract_run(tmp_path, scenario, {"all": (0, 1800)}, display_stride=9)
    assert dense == sparse


def test_lossless_retained_trace_can_reproduce_metrics(tmp_path):
    scenario, _ = _fixture(tmp_path)
    plain = extract_run(tmp_path, scenario, {"all": (0, 1800)})
    for path in (tmp_path / "trace").glob("*.jsonl"):
        with gzip.open(str(path)+".gz", "wb") as stream:
            stream.write(path.read_bytes())
        path.unlink()
    retained = extract_run(tmp_path, scenario, {"all": (0, 1800)})
    assert plain == retained


def test_protocol_counts_unique_person_event_and_zero_offer(tmp_path):
    scenario, traces = _fixture(tmp_path)
    req = dict(person_id="p", household_id="h", action_type="accept_dr",
               dr_event_id="event", requested_value=0., request_id="request", policy_kind="survey_feedback_v0")
    out = dict(requested_action=req, applied_action=None, status="accepted", reason_code="dr_accepted")
    traces["feedback"][0]["action_outcomes"] = [out]
    traces["feedback"][1]["action_outcomes"] = [out]
    (tmp_path / "trace/feedback.jsonl").write_text("".join(json.dumps(v)+"\n" for v in traces["feedback"]))
    row = extract_run(tmp_path, scenario, {"all": (0, 1800)})[0]
    assert row["dr_accepted"] == 1
    assert row["dr_apply_executed"] == 0


def test_window_requires_an_exact_boundary(tmp_path):
    scenario, _ = _fixture(tmp_path)
    with pytest.raises(ValueError, match="edge"):
        extract_run(tmp_path, scenario, {"cut": (100, 1800)})


def test_missing_person_endpoint_fails(tmp_path):
    scenario, traces = _fixture(tmp_path)
    traces["feedback"][-1]["persons"][0]["person_id"] = "unknown"
    (tmp_path / "trace/feedback.jsonl").write_text("".join(json.dumps(v)+"\n" for v in traces["feedback"]))
    with pytest.raises(ValueError, match="comfort|person"):
        extract_run(tmp_path, scenario, {"all": (0, 1800)})


def test_missing_interval_fails_even_when_endpoints_exist(tmp_path):
    scenario, traces = _fixture(tmp_path)
    for key, values in traces.items():
        values.pop(1)
        (tmp_path / f"trace/{key}.jsonl").write_text("".join(json.dumps(v)+"\n" for v in values))
    with pytest.raises(ValueError, match="continu|gap|interval"):
        extract_run(tmp_path, scenario, {"all": (0, 1800)})


def test_pair_keeps_absolute_levels_and_signed_difference(tmp_path):
    scenario, _ = _fixture(tmp_path)
    base = extract_run(tmp_path, scenario, {"all": (0, 1800)})
    dr = [dict(base[0], thermal_kWh=4., hvac_unknown_kWh=2., hvac_final_kWh=2.)]
    pair = pair_metrics(base, dr, metadata={"replicate": 3})[0]
    assert pair["no_dr_thermal_kWh"] == 6.
    assert pair["dr_thermal_kWh"] == 4.
    assert pair["delta_thermal_kWh"] == -2.
    assert pair["delta_hvac_electricity_kWh"] == 0.
    assert pair["replicate"] == 3
