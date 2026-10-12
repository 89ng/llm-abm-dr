"""LiveBudget: shared round ledger for live-smoke (M6, offline)."""
from __future__ import annotations

import time

import pytest

from urban_energy.behavior.llm.live_budget import (
    LiveBudget,
    LiveBudgetConfig,
    LiveBudgetExhausted,
)
from urban_energy.telemetry.llm.metrics import LLMCallRecord


def _rec(attempts=1, status="success", in_tok=10, out_tok=5, cached=0,
         stage="run"):
    rec = LLMCallRecord(
        request_id="r", endpoint="e", model="m", status=status,
        attempts=attempts, input_tokens=in_tok, output_tokens=out_tok,
        cached_input_tokens=cached)
    rec.tags = {"stage": stage}
    return rec


def test_gate_reserves_and_record_reconciles(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=10, state_path=str(tmp_path / "s.json")))
    b.set_stage("stage_b")
    b.gate(1, 100)  # one attempt reserved
    st = b.snapshot()
    assert st["reserved_attempts_in_flight"] == 1
    assert st["reserved_input_tokens"] == 100
    b.record(_rec(attempts=1, in_tok=90, out_tok=40, cached=5,
                  stage="stage_b"))
    st = b.snapshot()
    assert st["attempts"] == 1
    assert st["reserved_attempts_in_flight"] == 0
    assert st["input_tokens"] == 90
    assert st["output_tokens"] == 40
    assert st["cached_input_tokens"] == 5
    assert st["stage_attempts"] == {"stage_b": 1}


def test_attempt_cap_refuses_and_marks_stopped(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=2, state_path=str(tmp_path / "s.json")))
    b.gate(1, 10)
    b.record(_rec(attempts=1))
    b.gate(1, 10)
    b.record(_rec(attempts=1))
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10)
    assert ei.value.reason == "max_attempts"
    # once stopped, every later gate refuses with the recorded reason
    with pytest.raises(LiveBudgetExhausted):
        b.gate(1, 10)


def test_token_caps_are_pre_attempt_checks(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=100, max_input_tokens=50, max_output_tokens=10,
        reserved_output_tokens=8, state_path=str(tmp_path / "s.json")))
    b.gate(1, 30)  # reserves 30 in + 8 out
    b.record(_rec(in_tok=20, out_tok=8))
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 40)  # 20 + 40 > 50
    assert ei.value.reason == "max_input_tokens"


def test_failed_attempt_keeps_conservative_charge(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=10, state_path=str(tmp_path / "s.json")))
    b.gate(1, 500)
    b.record(_rec(attempts=1, status="failed", in_tok=0, out_tok=0))
    st = b.snapshot()
    # the attempt itself is consumed even though usage is unknown
    assert st["attempts"] == 1
    assert st["reserved_attempts_in_flight"] == 0


def test_wall_clock_limit(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=10, wall_seconds=0.01,
        state_path=str(tmp_path / "s.json")))
    b.gate(1, 10)
    b.record(_rec())
    time.sleep(0.02)
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10)
    assert ei.value.reason == "wall_seconds"


def test_shared_state_file_continues_across_instances(tmp_path):
    path = str(tmp_path / "round.json")
    b1 = LiveBudget(LiveBudgetConfig(max_attempts=200, state_path=path))
    b1.gate(1, 50)
    b1.record(_rec(in_tok=60, out_tok=7))
    # a second stage loads the SAME ledger — spend carries over
    b2 = LiveBudget(LiveBudgetConfig(max_attempts=200, state_path=path))
    st = b2.snapshot()
    assert st["attempts"] == 1
    assert st["input_tokens"] == 60
    assert st["output_tokens"] == 7
    # and resume NEVER gets a fresh allocation
    b2.gate(1, 10)
    b2.record(_rec(in_tok=1, out_tok=1))
    b3 = LiveBudget(LiveBudgetConfig(max_attempts=200, state_path=path))
    assert b3.snapshot()["attempts"] == 2


def test_prior_consumption_counts(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        max_attempts=2, prior_attempts=1,
        state_path=str(tmp_path / "s.json")))
    b.gate(1, 10)
    b.record(_rec())
    with pytest.raises(LiveBudgetExhausted):
        b.gate(1, 10)


def test_snapshot_restore_is_checkpoint_continuing(tmp_path):
    b = LiveBudget(LiveBudgetConfig(state_path=str(tmp_path / "s.json")))
    b.gate(1, 30)
    b.record(_rec(in_tok=40, out_tok=9))
    snap = b.snapshot()
    b2 = LiveBudget(LiveBudgetConfig(
        state_path=str(tmp_path / "other.json")))
    b2.restore(snap)
    assert b2.snapshot()["input_tokens"] == 40
    assert b2.snapshot()["attempts"] == 1


def test_reference_cost_is_separate_accounting(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        ref_input_chf_per_mtok=1.0, ref_cached_input_chf_per_mtok=0.5,
        ref_output_chf_per_mtok=2.0,
        state_path=str(tmp_path / "s.json")))
    b.gate(1, 10)
    b.record(_rec(in_tok=1_000_000, out_tok=1_000_000, cached=200_000))
    cost = b.reference_cost_chf()
    assert cost["input_chf"] == pytest.approx(0.8)
    assert cost["cached_input_chf"] == pytest.approx(0.1)
    assert cost["output_chf"] == pytest.approx(2.0)
    s = b.summary()
    assert s["reference_cost_total_chf"] == pytest.approx(2.9)
    assert "billing_note" in s
