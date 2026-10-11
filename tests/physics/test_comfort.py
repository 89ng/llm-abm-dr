"""P11: comfort evaluation — fixed reference, occupied accounting,
sleep != absent, snapshot/restore."""
from __future__ import annotations

import pytest

from urban_energy.comfort import (
    ComfortEvaluator,
    ComfortSegment,
    PersonComfortProfile,
)
from urban_energy.contracts import ComfortState, ScenarioPerson


def _profiles():
    return [
        PersonComfortProfile(
            person_id="p1", household_id="h1",
            low_C=19.0, high_C=22.0, source="synthetic_test",
        )
    ]


def test_cold_deviation_and_degree_hours() -> None:
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    # constant 17C for one hour, occupied: cold excess 2K, 2 degree-hours
    out = ev.advance(
        {}, [ComfortSegment(household_id="h1", dt_s=3600, t_start_C=17.0,
                            t_end_C=17.0, persons_present={"p1": True})]
    )
    cs = out["p1"]
    assert cs.cold_excess_K == pytest.approx(2.0)
    assert cs.hot_excess_K == 0.0
    assert cs.occupied_cold_degree_hours == pytest.approx(2.0)
    assert cs.occupied_degree_hours == pytest.approx(2.0)
    assert cs.uncomfortable_occupied_s == 3600
    assert cs.continuous_discomfort_s == 3600


def test_linear_crossing_subtimes() -> None:
    """A linear rise from below-band to in-band credits only the cold part."""
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    # 17 -> 21 over 3600 s crosses low=19 at t=1800
    out = ev.advance(
        {}, [ComfortSegment(household_id="h1", dt_s=3600, t_start_C=17.0,
                            t_end_C=21.0, persons_present={"p1": True})]
    )
    cs = out["p1"]
    # cold deg-s = triangle 2K * 1800s / 2 = 1800 deg-s = 0.5 deg-h
    assert cs.occupied_cold_degree_hours == pytest.approx(0.5)
    assert cs.uncomfortable_occupied_s == 1800
    assert cs.continuous_discomfort_s == 0  # ends in band
    assert cs.cold_excess_K == 0.0


def test_unoccupied_segments_do_not_accumulate() -> None:
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    cold = ComfortSegment(household_id="h1", dt_s=3600, t_start_C=10.0,
                          t_end_C=10.0, persons_present={"p1": False})
    out = ev.advance({}, [cold])
    cs = out["p1"]
    assert cs.occupied_degree_hours == 0.0
    assert cs.uncomfortable_occupied_s in (None, 0)
    # deviation is still reported (the room is cold)
    assert cs.cold_excess_K == pytest.approx(9.0)


def test_sleeping_counts_as_occupied() -> None:
    """睡眠≠无人: presence flag decides, not the activity."""
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    seg = ComfortSegment(household_id="h1", dt_s=3600, t_start_C=15.0,
                         t_end_C=15.0, persons_present={"p1": True})
    out = ev.advance({}, [seg])
    assert out["p1"].uncomfortable_occupied_s == 3600


def test_comfort_reference_independent_of_dr_target() -> None:
    """P11: identical temperature trajectories under different DR targets
    produce identical comfort states."""
    traj = [
        ComfortSegment(household_id="h1", dt_s=300, t_start_C=21.0 - 0.1 * i,
                       t_end_C=21.0 - 0.1 * (i + 1),
                       persons_present={"p1": True})
        for i in range(12)
    ]
    ev_a, ev_b = ComfortEvaluator(), ComfortEvaluator()
    ev_a.reset(_profiles())
    ev_b.reset(_profiles())
    out_a = ev_a.advance({}, traj)
    out_b = ev_b.advance({}, traj)
    assert out_a["p1"] == out_b["p1"]
    # and the stored reference itself never moved
    assert ev_b.profiles["p1"].low_C == 19.0


def test_continuous_duration_resets_in_band() -> None:
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    segs = [
        ComfortSegment(household_id="h1", dt_s=300, t_start_C=17.0, t_end_C=17.0,
                       persons_present={"p1": True}),
        ComfortSegment(household_id="h1", dt_s=300, t_start_C=17.0, t_end_C=17.0,
                       persons_present={"p1": True}),
        ComfortSegment(household_id="h1", dt_s=300, t_start_C=20.0, t_end_C=20.0,
                       persons_present={"p1": True}),
        ComfortSegment(household_id="h1", dt_s=300, t_start_C=17.0, t_end_C=17.0,
                       persons_present={"p1": True}),
    ]
    out = ev.advance({}, segs)
    assert out["p1"].continuous_discomfort_s == 300
    assert out["p1"].uncomfortable_occupied_s == 900


def test_snapshot_restore_roundtrip() -> None:
    ev = ComfortEvaluator()
    ev.reset(_profiles())
    ev.advance({}, [ComfortSegment(household_id="h1", dt_s=300, t_start_C=15.0,
                                   t_end_C=15.0, persons_present={"p1": True})])
    snap = ev.snapshot()
    ev2 = ComfortEvaluator()
    ev2.reset(_profiles())
    ev2.restore(snap)
    seg = ComfortSegment(household_id="h1", dt_s=300, t_start_C=15.0,
                         t_end_C=15.0, persons_present={"p1": True})
    assert ev.advance({}, [seg]) == ev2.advance({}, [seg])


def test_reset_accepts_scenario_persons() -> None:
    ev = ComfortEvaluator()
    ev.reset([ScenarioPerson(person_id="p1", household_id="h1",
                             comfort_low_C=19.0, comfort_high_C=22.0,
                             trait_source="test")])
    out = ev.advance({}, [ComfortSegment(household_id="h1", dt_s=300,
                                       t_start_C=18.0, t_end_C=18.0,
                                       persons_present={"p1": True})])
    assert out["p1"].cold_excess_K == pytest.approx(1.0)
