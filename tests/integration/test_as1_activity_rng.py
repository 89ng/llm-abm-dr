"""R3-01 regression: AS1 activity RNG must be bound to the declared seed.

The vendored AgentSociety activity path used to draw from process-global
``random`` / ``np.random`` (societyagent consumed_time, mobility/economy/
other/energy_logger blocks, distribution sampling, work_skill choice).
This file encodes the independent-probe counterexamples as tests:

(a) ambient ``random.seed(k)`` for k in {1, 2} before identical runs ->
    identical behavior frames / activity / power traces;
(b) a different ``replicate_id`` -> different stream-derived outcome,
    while the same replicate reproduces exactly;
(c) a non-empty mid-run checkpoint restored into a FRESH policy under an
    unrelated ambient RNG state -> subsequent frames / decisions /
    physics / feedback byte-equal to the uninterrupted run;
(d) interleaving does not leak: a resident's activity timeline is
    identical whether it runs alone or alongside a second resident
    (caveat: this holds because the offline environment exposes no
    resident->resident coupling — agents share only the sim clock; if a
    future wiring lets one resident's plan state read another's outputs,
    per-agent stream isolation still holds but the *observed* timeline
    may legitimately diverge).
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
from pathlib import Path

import pytest

from urban_energy.simulation.runner import (
    load_wiring,
    make_policy,
    run_closed_loop,
)

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "configs" / "as1_activity_closed_loop.yaml"

TRACE_FILES = [
    "behavior_frames.jsonl",
    "decision_batches.jsonl",
    "observations.jsonl",
    "step_results.jsonl",
    "feedback.jsonl",
    "validated_controls.jsonl",
]


def _scenario_wiring():
    """Probe recipe: no comfort triggers; scripted cook/sleep plan.

    The ambient-RNG counterexample (cook/160W vs sleep/70W at t=600)
    lives inside a 2400 s horizon — 8 ticks keeps the suite fast.
    """
    s, w = load_wiring(CONFIG)
    s.horizon_s = 2400
    for h in s.households:
        h.initial_temperature_C = 20
        h.initial_target_C = 20
    for p in s.persons:
        p.comfort_low_C = 10
        p.comfort_high_C = 30
    w["events"] = []
    w["policy"]["llm"]["plan"] = {
        "target": "Home routine",
        "steps": [
            {"intention": "Cooking", "type": "other"},
            {"intention": "Sleep", "type": "other"},
        ],
    }
    # verbatim probe mapping: 'cooking' intentionally unmatched -> the
    # default_activity_power_W path is exercised exactly as reviewed
    w["policy"]["activity_power_W"] = {"cooking": 1000.0, "sleep": 10.0}
    return s, w


def _run(s, w, run_dir: Path, *, ambient_seed=None, max_ticks=None,
         resume=None, policy=None):
    if ambient_seed is not None:
        random.seed(ambient_seed)
    if policy is None:
        policy = make_policy(w["policy"], s, CONFIG.parent, REPO)
    status = asyncio.run(run_closed_loop(
        scenario=s, wiring=w, run_dir=run_dir, config_dir=CONFIG.parent,
        repo_root=REPO, policy=policy, max_ticks=max_ticks,
        resume_state=resume))
    return policy, status


def _frames(run_dir: Path) -> list[dict]:
    return [
        json.loads(x)
        for x in (run_dir / "trace" / "behavior_frames.jsonl")
        .read_text().splitlines()
    ]


def _activity_power(run_dir: Path) -> list:
    """(elapsed, person_activity, non_hvac_power) tuples — the review's
    frame/activity/power trace."""
    return [
        (f["elapsed_s"], f["households"][0]["person_activity"],
         f["households"][0]["non_hvac_electric_power_W"])
        for f in _frames(run_dir)
    ]


def _consumed_times(policy) -> list:
    """All stream-derived consumed_time evaluations per agent — the
    values the vendored step_execution draws from the RNG stream."""
    out = []
    for pid in sorted(policy._agents):
        data = policy._agents[pid].memory.status._data
        plans = list(data.get("plan_history") or [])
        cur = data.get("current_plan") or {}
        if cur:
            plans.append(cur)
        for plan in plans:
            for step in plan.get("steps", []) or []:
                ev = step.get("evaluation") or {}
                if "consumed_time" in ev:
                    out.append((pid, ev["consumed_time"]))
    return out


# ---------------------------------------------------------------------------
# (a) ambient random.seed() must not change the declared-seed run
# ---------------------------------------------------------------------------


def test_as1_ambient_seed_does_not_change_run(tmp_path):
    s, w = _scenario_wiring()
    traces = []
    for k in (1, 2):
        p, status = _run(s, copy.deepcopy(w), tmp_path / f"r{k}",
                         ambient_seed=k)
        assert status["status"] == "completed"
        traces.append(_activity_power(tmp_path / f"r{k}"))
        p.close()
    assert traces[0] == traces[1], (
        "ambient random.seed() leaked into the AS1 activity stream")
    assert any(a != "unknown" for _, act, _ in traces[0]
               for a in act.values()), "run must contain real activity"
    assert any(pwr not in (60.0,) for _, _, pwr in traces[0]), (
        "activity-driven non-HVAC power must be exercised")


# ---------------------------------------------------------------------------
# (b) replicate_id changes the stream; same replicate reproduces
# ---------------------------------------------------------------------------


def test_as1_replicate_id_binds_stream(tmp_path):
    s, w = _scenario_wiring()
    consumed = {}
    states = {}
    frames = {}
    for i, rep in enumerate(("r000", "r042", "r000")):
        ss = copy.deepcopy(s)
        ss.seed_spec.replicate_id = rep
        run_dir = tmp_path / f"run{i}-{rep}"
        p, status = _run(ss, copy.deepcopy(w), run_dir, ambient_seed=1)
        assert status["status"] == "completed"
        consumed.setdefault(rep, []).append(_consumed_times(p))
        states.setdefault(rep, []).append(
            {pid: json.loads(json.dumps(r.get_state()))
             for pid, r in p._agent_rngs.items()})
        frames.setdefault(rep, []).append(_activity_power(run_dir))
        p.close()

    # same replicate -> identical stream-derived outcomes AND frames
    assert consumed["r000"][0] == consumed["r000"][1]
    assert frames["r000"][0] == frames["r000"][1]
    # different replicate -> different stream-derived outcome
    assert consumed["r042"][0] != consumed["r000"][0]
    assert states["r042"][0] != states["r000"][0]
    assert consumed["r000"][0], "expected recorded activity draws"


# ---------------------------------------------------------------------------
# (c) non-empty mid-run checkpoint -> fresh policy -> byte-equal continuation
# ---------------------------------------------------------------------------


def test_as1_nonempty_resume_byte_equal(tmp_path):
    s, w = _scenario_wiring()
    full_p, st = _run(s, copy.deepcopy(w), tmp_path / "full",
                      ambient_seed=1)
    assert st["status"] == "completed"
    part_p, st = _run(s, copy.deepcopy(w), tmp_path / "part",
                      ambient_seed=1, max_ticks=5)
    cp = json.loads((tmp_path / "part" / "checkpoint.json").read_text())

    # the checkpoint is non-empty: real plan + stream memory nodes
    agents = cp["resident_policy"]["agents"]
    assert all(a["status"].get("current_plan") for a in agents.values())
    assert all(len(a["stream"]["nodes"]) > 0 for a in agents.values())
    # and it carries the new per-agent rng state
    assert all(a.get("rng") for a in agents.values())

    # resume into a FRESH policy under an unrelated ambient RNG state;
    # same run_dir: a restarted process continues the same trace
    resumed_p, st = _run(s, copy.deepcopy(w), tmp_path / "part",
                         ambient_seed=999, resume=cp)
    assert st["status"] == "completed"

    # post-resume frames/decisions/physics/feedback are byte-identical
    for name in TRACE_FILES:
        a = tmp_path / "full" / "trace" / name
        b = tmp_path / "part" / "trace" / name
        if a.exists() and b.exists():
            assert a.read_text() == b.read_text(), (
                f"{name} diverged after non-empty resume")
    full_p.close(); part_p.close(); resumed_p.close()


# ---------------------------------------------------------------------------
# (d) resident population does not leak into an individual stream
# ---------------------------------------------------------------------------


def test_as1_resident_stream_isolation(tmp_path):
    s, w = _scenario_wiring()
    p2, _ = _run(s, copy.deepcopy(w), tmp_path / "two",
                 ambient_seed=3)
    acts_two = [
        (f["elapsed_s"], f["households"][0]["person_activity"]["1"])
        for f in _frames(tmp_path / "two")
    ]

    s1 = copy.deepcopy(s)
    s1.persons = [p for p in s1.persons if p.person_id == "1"]
    s1.households = [h for h in s1.households
                     if h.household_id == "h001"]
    s1.permissions = {"1": s1.permissions["1"]}
    p1, _ = _run(s1, copy.deepcopy(w), tmp_path / "one",
                 ambient_seed=3)
    acts_one = [
        (f["elapsed_s"], f["households"][0]["person_activity"]["1"])
        for f in _frames(tmp_path / "one")
    ]

    assert acts_one == acts_two[: len(acts_one)], (
        "resident 1's activity stream changed when resident 2 ran "
        "alongside — per-agent ContextVar isolation is broken")
    p2.close(); p1.close()
