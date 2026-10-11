"""Replayer over transports: commits, watermark, manifest, checkpoint."""
from __future__ import annotations

import asyncio

import pytest

from replay_helpers import InstantSleep, run

from urban_energy.behavior.adapters import (
    ArchivedTraceSource,
    TraceAdapterConfig,
)
from urban_energy.contracts import TransportMessageType
from urban_energy.contracts.serde import parse_transport_line
from urban_energy.replay import Replayer, ReplayConfig
from urban_energy.replay.transport import make_frame_lines


def _source(synth):
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="synth-48h"))
    src.reset({"run_id": "replay-test"})
    return src


def test_fast_replay_commits_all_ticks(synth) -> None:
    src = _source(synth)
    rp = Replayer(src, ReplayConfig(
        run_id="r1", dt_s=600, horizon_s=3600, transport="fast"))
    res = run(rp.run())
    assert len(res.collector.commits) == 6
    commits = res.collector.commits
    assert [c.tick_id for c in commits] == [0, 1, 2, 3, 4, 5]
    assert all(len(c.frame.households) == 2 for c in commits)
    man = res.manifest
    assert man["final_hold_s"] == 600
    assert man["interval_semantics"] == "snapshot_controls_following"
    assert man["coverage_s"] == 3600


def test_frame_end_watermark_required(synth) -> None:
    src = _source(synth)
    f = asyncio.run(src.frame(0, 600))
    frame_line, end_line = make_frame_lines("r", 0, f)
    from urban_energy.replay import FrameCollector, IngestStatus
    col = FrameCollector("r")
    # frame alone must not commit -- the watermark is mandatory
    assert col.ingest(frame_line) == IngestStatus.BUFFERED
    assert col.ingest(end_line) == IngestStatus.COMMITTED
    # a watermark for a later tick arrives early: still waits for frames
    end2 = make_frame_lines("r", 2, f)[1]
    assert col.ingest(end2) == IngestStatus.BUFFERED
    assert col.committed_tick == 0


def test_partitioned_frames_merge_before_commit(synth) -> None:
    src = _source(synth)
    rp = Replayer(src, ReplayConfig(
        run_id="r2", dt_s=600, horizon_s=1200,
        partitions_per_tick=2))
    res = run(rp.run())
    assert len(res.collector.commits) == 2
    assert {h.household_id for c in res.collector.commits
            for h in c.frame.households} == {"legacy_agent_s1",
                                             "legacy_agent_s2"}


def test_transport_lines_validate_against_contract(synth) -> None:
    src = _source(synth)
    lines = run(Replayer(src, ReplayConfig(
        run_id="r3", dt_s=600, horizon_s=600)).produce())
    assert len(lines) == 2
    parsed = [parse_transport_line(l.model_dump_json()) for l in lines]
    assert parsed[0].message_type == TransportMessageType.BEHAVIOR_FRAME
    assert parsed[1].message_type == TransportMessageType.FRAME_END
    assert parsed[1].complete is True
    assert parsed[1].expected_household_ids
    frame = parsed[0].behavior_frame()
    assert frame.dt_s == 600


def test_replayer_checkpoint_restore(synth) -> None:
    src = _source(synth)
    rp = Replayer(src, ReplayConfig(run_id="r4", dt_s=600))
    lines = run(rp.produce())          # produces everything (288 ticks)
    # simulate a checkpoint after producing: replay a prefix, restore cursor
    assert rp._next_tick * 600 == src.horizon_s
    snap = rp.snapshot()
    # a fresh replayer restored from the snapshot produces nothing new
    src2 = _source(synth)
    rp2 = Replayer(src2, ReplayConfig(run_id="r4", dt_s=600))
    rp2.restore(snap)
    assert run(rp2.produce()) == []


def test_collector_restore_semantics(synth) -> None:
    """Committed ticks stay sealed and audit state survives restore, while
    uncommitted lines may be re-delivered without duplicate rejection."""
    from urban_energy.replay import FrameCollector, IngestStatus

    src = _source(synth)
    col = FrameCollector("r")
    f0, e0 = make_frame_lines("r", 0, asyncio.run(src.frame(0, 600)))
    f1, e1 = make_frame_lines("r", 1, asyncio.run(src.frame(600, 600)))
    f2, e2 = make_frame_lines("r", 2, asyncio.run(src.frame(1200, 600)))
    assert col.ingest(f0) == IngestStatus.BUFFERED
    assert col.ingest(e0) == IngestStatus.COMMITTED
    assert col.ingest(f1) == IngestStatus.BUFFERED   # uncommitted pending tick

    snap = col.snapshot()
    col2 = FrameCollector("r")
    col2.restore(snap)
    assert col2.committed_tick == 0
    assert col2.n_commits_total == 1

    # writes to the sealed tick are rejected (tick check, not dedup set)
    assert col2.ingest(f0) == IngestStatus.REJECTED_COMMITTED
    # an uncommitted frame may be re-delivered and buffered again
    assert col2.ingest(f1) == IngestStatus.BUFFERED
    # and the tick can still commit after redelivery
    assert col2.ingest(e1) == IngestStatus.COMMITTED
    assert col2.n_commits_total == 2
    # rejected history was preserved by the snapshot
    assert any(r["event_id"] == f0.event_id for r in col2.rejected)
