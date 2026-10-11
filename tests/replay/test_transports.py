"""D08: fast and paced transports deliver identical committed results."""
from __future__ import annotations

import pytest

from replay_helpers import InstantSleep, run

from urban_energy.behavior.adapters import (
    ArchivedTraceSource,
    TraceAdapterConfig,
)
from urban_energy.replay import Replayer, ReplayConfig


def _replay(synth, transport, **kw):
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="synth-48h"))
    src.reset({"run_id": "eq"})
    cfg = ReplayConfig(run_id="eq", dt_s=600, horizon_s=3600,
                       transport=transport, **kw)
    return run(Replayer(src, cfg).run())


def test_fast_and_paced_identical_commits(synth) -> None:
    fast = _replay(synth, "fast")
    sleep = InstantSleep()
    paced = _replay(synth, "paced",
                    sim_seconds_per_wall_second=600.0, sleep=sleep)
    fa = [c.frame.model_dump() for c in fast.collector.commits]
    pa = [c.frame.model_dump() for c in paced.collector.commits]
    assert fa == pa
    # pacing actually paced: one tick boundary -> sleeps were requested
    assert sleep.calls, "paced transport never waited"
    assert all(d > 0 for d in sleep.calls)
    # ...but only wall clock differs, not the physical content
    assert fast.manifest["ticks_committed"] == \
        paced.manifest["ticks_committed"]


def test_paced_bounded_queue_backpressure(synth) -> None:
    # a tiny queue still delivers everything (backpressure, not loss)
    res = _replay(synth, "paced", sim_seconds_per_wall_second=1e9,
                  queue_size=1, sleep=InstantSleep())
    assert len(res.collector.commits) == 6
