"""D09: duplicates/reorder/late are idempotent; committed history sealed;
missing input stalls the frame instead of faking data."""
from __future__ import annotations

import asyncio

import pytest

from replay_helpers import run

from urban_energy.behavior.adapters import (
    ArchivedTraceSource,
    TraceAdapterConfig,
)
from urban_energy.replay import (
    FaultSpec,
    FrameCollector,
    IngestStatus,
    Replayer,
    ReplayConfig,
    apply_faults,
)
from urban_energy.replay.transport import make_frame_lines


def _lines(synth, horizon=1800):
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="synth-48h"))
    src.reset({"run_id": "f"})
    return run(Replayer(src, ReplayConfig(
        run_id="f", dt_s=600, horizon_s=horizon)).produce())


def _collect(lines):
    col = FrameCollector("f")
    for ln in lines:
        col.ingest(ln)
    return col


def test_duplicates_are_idempotent(synth) -> None:
    lines = _lines(synth)
    res = apply_faults(lines, FaultSpec(seed=7, dup_prob=1.0))
    col = _collect(res.lines)
    assert len(col.commits) == len(_collect(lines).commits) == 3
    assert col.duplicates > 0
    assert [c.frame.model_dump() for c in col.commits] == \
        [c.frame.model_dump() for c in _collect(lines).commits]


def test_reorder_and_delay_still_commit(synth) -> None:
    lines = _lines(synth)
    # delay <= 1 tick keeps the line ahead of the next tick's commit
    res = apply_faults(lines, FaultSpec(
        seed=3, delay_prob=0.6, delay_ticks=1, reorder_window=3))
    col = _collect(res.lines)
    assert len(col.commits) == 3
    # ordering inside the commit sequence is by tick, not arrival
    assert [c.tick_id for c in col.commits] == [0, 1, 2]


def test_delay_past_commit_boundary_is_history_write(synth) -> None:
    """A line arriving after a later tick's commit is rejected, sealing the
    older tick -- documented semantics, not silent loss."""
    lines = _lines(synth)
    end1 = next(l for l in lines
                if l.tick_id == 1 and l.message_type.value == "frame_end")
    col = FrameCollector("f")
    # deliver everything except tick1's watermark -> tick1 stays open
    for ln in (l for l in lines if l is not end1):
        col.ingest(ln)
    assert col.committed_tick == 2
    # tick1's watermark finally arrives -> history write, rejected
    assert col.ingest(end1) == IngestStatus.REJECTED_COMMITTED
    assert col.rejected[-1]["reason"] == "write to already-committed tick"
    assert {c.tick_id for c in col.commits} == {0, 2}


def test_missing_frame_stalls_tick(synth) -> None:
    lines = _lines(synth)
    res = apply_faults(lines, FaultSpec(seed=1, drop_prob=0.4))
    col = _collect(res.lines)
    dropped = {e["tick_id"] for e in res.fault_log if e["fault"] == "drop"}
    committed = {c.tick_id for c in col.commits}
    # whatever was dropped can never be committed
    assert not (dropped & committed)
    assert len(col.commits) < 3


def test_late_write_to_committed_tick_rejected(synth) -> None:
    lines = _lines(synth)
    col = FrameCollector("f")
    for ln in lines:
        col.ingest(ln)
    assert col.committed_tick == 2
    # replay an old line with a fresh event_id -> history write rejected
    old = [l for l in lines if l.tick_id == 0][0]
    old2 = old.model_copy(update={"event_id": "f:tick0:late"})
    assert col.ingest(old2) == IngestStatus.REJECTED_COMMITTED
    assert col.rejected[-1]["reason"] == "write to already-committed tick"


def test_faults_deterministic_by_seed(synth) -> None:
    lines = _lines(synth)
    a = apply_faults(lines, FaultSpec(seed=11, delay_prob=0.4,
                                      dup_prob=0.3, drop_prob=0.1))
    b = apply_faults(lines, FaultSpec(seed=11, delay_prob=0.4,
                                      dup_prob=0.3, drop_prob=0.1))
    assert [l.event_id for l in a.lines] == [l.event_id for l in b.lines]
    assert a.fault_log == b.fault_log


def test_429_retry_delivers_late_and_logged(synth) -> None:
    lines = _lines(synth)
    res = apply_faults(lines, FaultSpec(seed=5, p429_prob=1.0, p429_ticks=2))
    assert any(e["fault"] == "http_429" for e in res.fault_log)
    col = _collect(res.lines)
    assert len(col.commits) == 3  # 429 retries still commit, just later


def test_breakpoint_resume(synth) -> None:
    lines = _lines(synth)
    res = apply_faults(lines, FaultSpec(seed=0, breakpoint_after=2))
    assert res.truncated
    col = _collect(res.lines)
    assert len(col.commits) == 1  # only tick 0 fully delivered
    # resume: deliver the remainder of the ORIGINAL stream
    delivered_ids = {l.event_id for l in res.lines}
    rest = [l for l in lines if l.event_id not in delivered_ids]
    for ln in rest:
        col.ingest(ln)
    assert len(col.commits) == 3


def test_end_to_end_fault_replayer(synth) -> None:
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="synth-48h"))
    src.reset({"run_id": "ff"})
    res = run(Replayer(src, ReplayConfig(
        run_id="ff", dt_s=600, horizon_s=1800, transport="fault",
        fault=FaultSpec(seed=9, dup_prob=0.3, delay_prob=0.4))).run())
    assert res.fault_log
    assert res.manifest["duplicates_seen"] >= 0
    assert len(res.collector.commits) >= 1
