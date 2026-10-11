"""D03/D04: archived trace -> BehaviorFrame time model and multi-run
separation."""
from __future__ import annotations

import asyncio
import csv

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
