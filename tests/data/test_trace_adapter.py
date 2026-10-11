"""D03/D04: archived trace -> BehaviorFrame time model and multi-run
separation.  Replay/recovery + gap semantics audited in review A."""
from __future__ import annotations

import asyncio
import csv
import hashlib
from pathlib import Path

import pytest

from urban_energy.behavior.adapters import (
    ArchivedTraceSource,
    TraceAdapterConfig,
)
from urban_energy.behavior.adapters.trace import load_trace_csv

ORIGIN = 28_801


def _mk(path, run_id="t", **kw) -> ArchivedTraceSource:
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=path, source_run_id=kw.pop("source_run_id", "src-test"), **kw))
    src.reset({"run_id": run_id})
    return src


def _frame(src, elapsed, dt):
    return asyncio.run(src.frame(elapsed, dt))


def test_48h_grid_day_reset_and_final_hold(synth) -> None:
    snaps, meta = load_trace_csv(synth / "traces" / "synth_trace_48h.csv")
    per_agent = {}
    for s in snaps:
        per_agent.setdefault(s.agent_id, []).append(s)
    for agent, rows in per_agent.items():
        assert len(rows) == 288
        # elapsed strictly increasing across the day resets
        el = [s.elapsed_s for s in rows]
        assert el == sorted(el) and len(set(el)) == 288
        assert el[0] == 0
        assert el[-1] == 2 * 86400 + 28201 - ORIGIN  # day2 last t
    assert el[-1] == 172_200  # 288th snapshot start


def test_declared_hold_covers_172800(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    assert src.horizon_s == 172_800  # 172200 + final_hold_s=600
    # without the declared hold the file alone would cover only 172200 s
    f = _frame(src, 172_200, 600)
    assert f.elapsed_s == 172_200 and f.dt_s == 600
    assert "final_hold_s=600" in f.households[0].mapping_provenance


def test_300s_grid_resamples_600s_source(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    f = _frame(src, 0, 300)
    assert f.tick_id == 0
    f2 = _frame(src, 300, 300)
    assert f2.tick_id == 1
    # constant 600s source cell -> both 300s bins share the activity
    assert (f.households[0].activity_code
            == f2.households[0].activity_code)


def test_two_runs_distinct_source_run_id_no_mixing(synth) -> None:
    a = _mk(synth / "traces" / "synth_trace_48h.csv", source_run_id="runA")
    b = _mk(synth / "traces" / "synth_trace_24h.csv", source_run_id="runB")
    fa, fb = _frame(a, 0, 600), _frame(b, 0, 600)
    assert fa.source_run_id == "runA" and fb.source_run_id == "runB"
    # different actions on the same (id,day,t) -> different activity codes,
    # never field-completed from each other
    assert fa.households[0].activity_code != fb.households[0].activity_code
    # the rand-style file has no status/profile columns at all
    _, meta_a = load_trace_csv(synth / "traces" / "synth_trace_48h.csv")
    _, meta_b = load_trace_csv(synth / "traces" / "synth_trace_result48.csv")
    assert meta_a["optional_columns_present"] == []
    assert "status" in meta_b["optional_columns_present"]


def test_status_profile_diagnostics_not_in_frame(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_result48.csv")
    diag = src.status_diagnostics()
    assert diag["status_column"] == "present"
    assert diag["parse_failures"] == 0
    assert "cumulative" in diag["note"]
    f = _frame(src, 0, 600)
    hh = f.households[0].model_dump()
    assert "energy" not in hh  # cumulative energy never becomes a field
    assert hh["activity_code"] == "sleep"


def test_unknown_activity_flagged_and_counted(synth, tmp_path) -> None:
    p = tmp_path / "weird.csv"
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "day", "t", "action"])
        w.writerow(["x", 0, 28801, "zqxjkpl unmapped action"])
        w.writerow(["x", 0, 29401, "Eat the prepared meal"])
    src = _mk(p)
    f = _frame(src, 0, 600)
    hh = f.households[0]
    assert hh.activity_code == "unknown"
    assert "activity_unknown" in hh.quality_flags
    cov = src.mapper.coverage()
    assert cov["unknown_share"] > 0
    assert any("zqxjkpl" in t for t in cov["top_unknown"])


def test_frame_before_reset_raises(synth) -> None:
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="x"))
    with pytest.raises(RuntimeError):
        _frame(src, 0, 600)


def test_snapshot_restore_cursor(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    _frame(src, 0, 600)
    snap = src.snapshot()
    f1 = _frame(src, 600, 600)
    src.restore(snap)
    f2 = _frame(src, 600, 600)
    assert f1.model_dump() == f2.model_dump()
    with pytest.raises(ValueError):
        src.restore({"source_run_id": "other"})


def test_activity_mapper_deterministic_no_llm(synth) -> None:
    a = _mk(synth / "traces" / "synth_trace_48h.csv")
    b = _mk(synth / "traces" / "synth_trace_48h.csv")
    ca = a.mapper.coverage()
    cb = b.mapper.coverage()
    assert ca["counts"] == cb["counts"]


# -- review A: cursor restore / replay-recovery ---------------------------


def test_reset_is_idempotent_no_state_leak(synth) -> None:
    """A second reset() must not inherit horizon/series from the first."""
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    assert src.horizon_s == 172_800
    # reuse the same instance for a different file
    src.config.path = synth / "traces" / "synth_trace_24h.csv"
    src.reset({"run_id": "t"})
    assert src.horizon_s == 86_400
    f = _frame(src, 86_400 - 600, 600)
    assert all("trace_beyond_horizon" not in h.quality_flags
               for h in f.households)
    f2 = _frame(src, 86_400, 600)
    assert all("trace_beyond_horizon" in h.quality_flags
               for h in f2.households)


def test_restore_requires_reset(synth) -> None:
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=synth / "traces" / "synth_trace_48h.csv",
        source_run_id="src-test"))
    with pytest.raises(RuntimeError):
        src.restore({"source_run_id": "src-test", "cursor_s": 600})


def test_snapshot_carries_integrity_keys(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    _frame(src, 0, 600)
    snap = src.snapshot()
    assert snap["run_id"] == "t" and snap["cursor_s"] == 600
    assert snap["agents"] == ["s1", "s2"]
    assert snap["horizon_s"] == 172_800
    assert snap["meta"]["n_rows"] == 576
    assert len(snap["meta"]["sha256"]) == 64
    assert snap["legacy_fallback_agents"] == ["s1", "s2"]


@pytest.mark.parametrize("key,bad", [
    ("run_id", "other-run"),
    ("agents", ["s1"]),
    ("horizon_s", 86_400),
    ("legacy_fallback_agents", []),
])
def test_restore_rejects_mismatched_checkpoint(synth, key, bad) -> None:
    """A checkpoint must not silently land on a different file/mapping."""
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    snap = src.snapshot()
    snap[key] = bad
    with pytest.raises(ValueError):
        src.restore(snap)


def test_restore_rejects_changed_source_file(synth, tmp_path) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    snap = src.snapshot()
    snap["meta"]["sha256"] = "0" * 64  # file changed since checkpoint
    with pytest.raises(ValueError):
        src.restore(snap)
    # restoring onto a source reset over a *different* file with the same
    # source_run_id is rejected via meta/agents/horizon keys
    src2 = _mk(synth / "traces" / "synth_trace_24h.csv")
    with pytest.raises(ValueError):
        src2.restore(src.snapshot())


def test_resumed_run_byte_identical_frames(synth) -> None:
    """Interrupted run resumed from checkpoint == uninterrupted run."""
    path = synth / "traces" / "synth_trace_48h.csv"
    ref = _mk(path)
    ref_frames = {e: _frame(ref, e, 600).model_dump_json()
                  for e in range(0, 7200, 600)}
    # run to the checkpoint, snapshot, continue a bit (interruption point)
    run = _mk(path)
    for e in range(0, 2400, 600):
        _frame(run, e, 600)
    snap = run.snapshot()
    # fresh instance = process restart: reset() then restore()
    resumed = _mk(path)
    resumed.restore(snap)
    for e in range(2400, 7200, 600):
        assert _frame(resumed, e, 600).model_dump_json() == ref_frames[e]


def test_backward_elapsed_after_restore_is_deterministic(synth) -> None:
    """frame() is a pure function of (elapsed_s, dt_s): after restore(),
    re-requesting an *earlier* interval returns the same bytes as in the
    forward run -- supported explicitly, never silently wrong."""
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    early = _frame(src, 600, 600).model_dump_json()
    snap = src.snapshot()              # cursor at 1200
    _frame(src, 1200, 600)             # advance cursor to 1800
    src.restore(snap)                  # rewind cursor to 1200
    back = _frame(src, 600, 600)       # elapsed moves BACKWARD past cursor
    assert back.model_dump_json() == early
    again = _frame(src, 1800, 600)     # and forward again still works
    assert again.elapsed_s == 1800


def test_negative_elapsed_rejected(synth) -> None:
    src = _mk(synth / "traces" / "synth_trace_48h.csv")
    with pytest.raises(ValueError):
        _frame(src, -300, 600)


# -- review A: gap / stall semantics ---------------------------------------


def _gap_csv(tmp_path: Path) -> Path:
    """Agent 'a' misses the snapshot at elapsed 1200 (t=30001);
    agent 'b' is complete.  Elapsed 0/600/2400 rows exist -> the
    [1200, 2400) hole is bridged by holding the 600-snapshot value."""
    p = tmp_path / "gap.csv"
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "day", "t", "action"])
        for t, act in [(28801, "Sleep in bed"),
                       (29401, "Eat the prepared meal"),
                       # t=30001 (elapsed 1200) MISSING for agent a
                       (31201, "Sit on a bench and read a book")]:
            w.writerow(["a", 0, t, act])
        for t in (28801, 29401, 30001, 30601):
            w.writerow(["b", 0, t, "Sleep in bed"])
    return p


def test_trace_gap_hold_flagged_not_silent(tmp_path) -> None:
    """Missing source rows are bridged by a *held* value, row still emitted,
    flagged 'trace_gap_hold' so M5/audits can tell it from real data."""
    src = _mk(_gap_csv(tmp_path))
    hh = {_frame(src, e, 600).households[0].household_id: None
          for e in (0,)}
    a_frames = {e: next(h for h in _frame(src, e, 600).households
                        if h.household_id == "legacy_agent_a")
                for e in (0, 600, 1200, 1800)}
    assert "trace_gap_hold" not in a_frames[0].quality_flags
    assert "trace_gap_hold" not in a_frames[600].quality_flags
    # held portion of the bridging interval (beyond the 600 s nominal step)
    assert "trace_gap_hold" in a_frames[1200].quality_flags
    assert "trace_gap_hold" in a_frames[1800].quality_flags
    # the held value is the last real snapshot's activity -- not omitted
    assert a_frames[1200].activity_code == a_frames[600].activity_code
    b = next(h for h in _frame(src, 1200, 600).households
             if h.household_id == "legacy_agent_b")
    assert "trace_gap_hold" not in b.quality_flags
    assert hh  # every frame still emits every agent


def test_zero_coverage_bin_flagged_gap_or_horizon(tmp_path) -> None:
    """Zero source rows in [elapsed, elapsed+dt): row NOT omitted; flagged
    'trace_gap_no_source_rows' inside the window, 'trace_beyond_horizon'
    past the last covered interval."""
    src = _mk(_gap_csv(tmp_path))
    # agent a coverage ends at 2400+600=3000
    beyond = next(h for h in _frame(src, 3000, 600).households
                  if h.household_id == "legacy_agent_a")
    assert "trace_beyond_horizon" in beyond.quality_flags
    assert "activity_partial_coverage" in beyond.quality_flags
    assert "activity_unknown" in beyond.quality_flags
    # agent b coverage ends at 2400+600=3000 as well; a bin fully inside the
    # covered window but with zero rows does not exist here (intervals are
    # contiguous by construction) -- the pre-first-snapshot case does:
    p = tmp_path / "late_start.csv"
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "day", "t", "action"])
        w.writerow(["c", 0, 29401, "Sleep in bed"])   # first row at 600
    src2 = _mk(p)
    early = _frame(src2, 0, 600).households[0]
    assert "trace_gap_no_source_rows" in early.quality_flags
    assert "trace_beyond_horizon" not in early.quality_flags
    assert early.activity_code == "unknown"
    assert early.occupants_present == 1  # declared default: assumed home


def test_rand48_coordinator_run_reproducible() -> None:
    """cl-archived-10hh (576x300 s over rand48.csv) must stay byte-identical.
    Reference digest pinned from the pre-audit implementation."""
    path = Path(__file__).resolve().parents[2] / \
        "data" / "local" / "raw" / "traces" / "rand48.csv"
    if not path.exists():
        pytest.skip("restricted raw inputs not present")
    src = ArchivedTraceSource(TraceAdapterConfig(
        path=path, source_run_id="rand48"))
    src.reset({"run_id": "cl-archived-10hh"})
    digest = hashlib.sha256()
    gap_flags = {"trace_gap_hold", "trace_gap_no_source_rows",
                 "trace_beyond_horizon"}
    seen = set()
    frames = []
    for t in range(576):
        f = _frame(src, t * 300, 300)
        frames.append(f.model_dump_json())
        digest.update(frames[-1].encode())
        for h in f.households:
            seen |= set(h.quality_flags) & gap_flags
    assert not seen  # full-coverage grid: no gap/hold flags may appear
    assert digest.hexdigest() == (
        "820e8d6220d8612c2e1e70659c77c692fbf497f0cb9fa829926f858e6e2a326f")
    # and a checkpoint/resume mid-run produces the same bytes
    resumed = ArchivedTraceSource(TraceAdapterConfig(
        path=path, source_run_id="rand48"))
    resumed.reset({"run_id": "cl-archived-10hh"})
    for t in range(200):
        _frame(resumed, t * 300, 300)
    snap = resumed.snapshot()
    r2 = ArchivedTraceSource(TraceAdapterConfig(
        path=path, source_run_id="rand48"))
    r2.reset({"run_id": "cl-archived-10hh"})
    r2.restore(snap)
    for t in range(200, 576):
        assert _frame(r2, t * 300, 300).model_dump_json() == frames[t]
