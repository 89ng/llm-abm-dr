"""LiveBudget: shared round ledger for live-smoke (M6, offline).

Per-attempt ledger redesign (Codex review M6-01): every provider attempt
is gated into a durable in-flight reservation and settled by status —
``ok`` charges reported usage, every other outcome keeps the conservative
reservation permanently. The client-level tests wire a real LiveBudget
into LLMClient (attempt_gate + attempt_settle + wall_clock) over the
in-process mock endpoint and reproduce the review counterexamples.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from urban_energy.behavior.llm import client as client_mod
from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    LLMDeadlineExceededError,
    RetryPolicy,
)
from urban_energy.behavior.llm.live_budget import (
    LiveBudget,
    LiveBudgetConfig,
    LiveBudgetExhausted,
)
from urban_energy.telemetry.llm.metrics import LLMCallRecord

from .mock_openai import ScriptedEndpoint, chat_response, error_response

DIALOG = [{"role": "user", "content": "ping"}]


def _rec(attempts=1, status="success", in_tok=10, out_tok=5, cached=0,
         stage="run"):
    rec = LLMCallRecord(
        request_id="r", endpoint="e", model="m", status=status,
        attempts=attempts, input_tokens=in_tok, output_tokens=out_tok,
        cached_input_tokens=cached)
    rec.tags = {"stage": stage}
    return rec


def _budget(tmp_path, **kw):
    kw.setdefault("state_path", str(tmp_path / "s.json"))
    kw.setdefault("default_output_ceiling", 64)
    return LiveBudget(LiveBudgetConfig(**kw))


def _client(endpoint, budget: LiveBudget, **kw):
    kw.setdefault(
        "retry", RetryPolicy(max_attempts=3, base_backoff_s=0.001))
    kw.setdefault("deadline_s", 10.0)
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1",
        attempt_gate=budget.gate,
        attempt_settle=budget.settle_attempt,
        wall_clock=budget.wall_remaining_s,
        **kw)
    http = httpx.AsyncClient(transport=endpoint.transport())
    return LLMClient(cfg, http_client=http)


async def _release(client: LLMClient) -> None:
    await client.aclose()
    if not client._http.is_closed:
        await client._http.aclose()


# ------------------------------------------------------------- pure ledger
def test_gate_reserves_and_settle_ok_reconciles(tmp_path):
    b = _budget(tmp_path, max_attempts=10)
    b.set_stage("stage_b")
    tok = b.gate(1, 100)  # one attempt reserved, durable before return
    assert tok.startswith("att-")
    st = b.snapshot()
    assert st["reserved_attempts_in_flight"] == 1
    assert st["reserved_input_tokens"] == 100
    assert st["reserved_output_tokens"] == 64
    assert st["attempts"] == 0  # not sent/settled yet
    # the reservation is already on disk (durable before the id returned)
    on_disk = json.loads(
        (tmp_path / "s.json").read_text())["state"]["attempt_ledger"]
    assert on_disk[0]["status"] == "in_flight"
    b.settle_attempt(tok, "ok", input_tokens=90, output_tokens=40,
                     cached_input_tokens=5)
    st = b.snapshot()
    assert st["attempts"] == 1
    assert st["reserved_attempts_in_flight"] == 0
    assert st["input_tokens"] == 90
    assert st["output_tokens"] == 40
    assert st["cached_input_tokens"] == 5
    assert st["stage_attempts"] == {"stage_b": 1}
    assert st["stage_input_tokens"] == {"stage_b": 90}
    assert st["stage_output_tokens"] == {"stage_b": 40}


def test_attempt_ids_unique_across_reload(tmp_path):
    path = str(tmp_path / "s.json")
    b1 = LiveBudget(LiveBudgetConfig(
        max_attempts=10, default_output_ceiling=8, state_path=path))
    t1 = b1.gate(1, 10)
    b1.settle_attempt(t1, "ok", input_tokens=1, output_tokens=1)
    b2 = LiveBudget(LiveBudgetConfig(
        max_attempts=10, default_output_ceiling=8, state_path=path))
    t2 = b2.gate(1, 10)
    assert t1 != t2
    assert t2 == "att-000002"


def test_attempt_cap_refuses_and_marks_stopped(tmp_path):
    b = _budget(tmp_path, max_attempts=2)
    b.settle_attempt(b.gate(1, 10), "ok",
                     input_tokens=1, output_tokens=1)
    b.settle_attempt(b.gate(1, 10), "ok",
                     input_tokens=1, output_tokens=1)
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10)
    assert ei.value.reason == "max_attempts"
    # refused pre-checks never count as sent attempts
    assert b.snapshot()["attempts"] == 2
    # once stopped, every later gate refuses with the recorded reason
    with pytest.raises(LiveBudgetExhausted):
        b.gate(1, 10)


def test_in_flight_counts_against_attempt_cap(tmp_path):
    b = _budget(tmp_path, max_attempts=1)
    b.gate(1, 10)  # in flight, not settled
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10)
    assert ei.value.reason == "max_attempts"


def test_token_caps_are_pre_attempt_checks(tmp_path):
    b = _budget(tmp_path, max_attempts=100, max_input_tokens=50,
                max_output_tokens=100, default_output_ceiling=8)
    tok = b.gate(1, 30)  # reserves 30 in + 8 out
    b.settle_attempt(tok, "ok", input_tokens=20, output_tokens=8)
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 40)  # 20 + 40 > 50
    assert ei.value.reason == "max_input_tokens"


def test_failed_attempt_keeps_conservative_charge(tmp_path):
    """Counterexample 1: failed/cancelled/unknown attempts are billed at
    the reservation — usage can never come back as zero."""
    b = _budget(tmp_path, max_attempts=10, default_output_ceiling=128)
    for status in ("failed", "cancelled", "unknown"):
        tok = b.gate(1, 500)
        b.settle_attempt(tok, status)  # usage unknown
    st = b.snapshot()
    assert st["attempts"] == 3
    assert st["reserved_attempts_in_flight"] == 0
    assert st["input_tokens"] == 3 * 500
    assert st["output_tokens"] == 3 * 128


def test_failed_settle_ignores_reported_usage(tmp_path):
    b = _budget(tmp_path, max_attempts=10, default_output_ceiling=8)
    tok = b.gate(1, 500)
    # even if a failure path passes numbers, non-ok keeps the reservation
    b.settle_attempt(tok, "failed", input_tokens=1, output_tokens=1)
    st = b.snapshot()
    assert st["input_tokens"] == 500
    assert st["output_tokens"] == 8


def test_ok_without_reported_usage_falls_back_to_reservation(tmp_path):
    b = _budget(tmp_path, max_attempts=10, default_output_ceiling=8)
    tok = b.gate(1, 500)
    b.settle_attempt(tok, "ok")  # provider sent no usage block
    st = b.snapshot()
    assert st["input_tokens"] == 500
    assert st["output_tokens"] == 8


def test_output_bound_resolution(tmp_path):
    # caller's own max_tokens wins
    b = _budget(tmp_path, default_output_ceiling=64)
    tok = b.gate(1, 10, reserved_output_tokens=32)
    assert b.snapshot()["reserved_output_tokens"] == 32
    b.settle_attempt(tok, "ok", input_tokens=1, output_tokens=1)
    # no per-request bound -> configured ceiling
    tok = b.gate(1, 10)
    assert b.snapshot()["reserved_output_tokens"] == 64
    b.settle_attempt(tok, "ok", input_tokens=1, output_tokens=1)
    # NEITHER bound -> refused, never an unbounded send
    bare = LiveBudget(LiveBudgetConfig(
        state_path=str(tmp_path / "bare.json")))
    assert bare.config.reserved_output_tokens is None
    with pytest.raises(LiveBudgetExhausted) as ei:
        bare.gate(1, 10)
    assert ei.value.reason == "output_bound_unknown"
    # a request that carries its own bound is still fine on that budget
    bare.gate(1, 10, reserved_output_tokens=4)


def test_reservation_never_clamped_silently(tmp_path):
    """Counterexample 3: a request's own max_tokens larger than the
    remaining output budget is REFUSED, not clamped."""
    b = LiveBudget(LiveBudgetConfig(
        max_output_tokens=16, default_output_ceiling=4,
        state_path=str(tmp_path / "s.json")))
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10, reserved_output_tokens=32)
    assert ei.value.reason == "max_output_tokens"
    assert b.snapshot()["attempts"] == 0


def test_deprecated_reserved_output_tokens_feeds_ceiling(tmp_path):
    b = LiveBudget(LiveBudgetConfig(
        reserved_output_tokens=99,
        state_path=str(tmp_path / "s.json")))
    b.gate(1, 10)
    assert b.snapshot()["reserved_output_tokens"] == 99
    # default_output_ceiling wins over the deprecated field
    b2 = LiveBudget(LiveBudgetConfig(
        reserved_output_tokens=99, default_output_ceiling=7,
        state_path=str(tmp_path / "s2.json")))
    b2.gate(1, 10)
    assert b2.snapshot()["reserved_output_tokens"] == 7


def test_wall_clock_limit(tmp_path):
    b = _budget(tmp_path, max_attempts=10, wall_seconds=0.01)
    b.settle_attempt(b.gate(1, 10), "ok", input_tokens=1, output_tokens=1)
    time.sleep(0.02)
    assert b.wall_remaining_s() <= 0
    with pytest.raises(LiveBudgetExhausted) as ei:
        b.gate(1, 10)
    assert ei.value.reason == "wall_seconds"


def test_construction_never_starts_wall_clock(tmp_path):
    """Building/previewing a budget must not start the round clock."""
    b = _budget(tmp_path)
    assert b.snapshot()["wall_started_at"] is None
    assert b.wall_remaining_s() is None
    # first gate starts it, and it persists across instances
    b.gate(1, 10)
    started = b.snapshot()["wall_started_at"]
    assert started is not None
    b2 = LiveBudget(LiveBudgetConfig(
        default_output_ceiling=64,
        state_path=str(tmp_path / "s.json")))
    assert b2.snapshot()["wall_started_at"] == started
    rem = b2.wall_remaining_s()
    assert rem is not None and rem < b2.config.wall_seconds


def test_shared_state_file_continues_across_instances(tmp_path):
    path = str(tmp_path / "round.json")
    b1 = LiveBudget(LiveBudgetConfig(
        max_attempts=200, default_output_ceiling=8, state_path=path))
    b1.settle_attempt(b1.gate(1, 50), "ok",
                      input_tokens=60, output_tokens=7)
    # a second stage loads the SAME ledger — spend carries over
    b2 = LiveBudget(LiveBudgetConfig(
        max_attempts=200, default_output_ceiling=8, state_path=path))
    st = b2.snapshot()
    assert st["attempts"] == 1
    assert st["input_tokens"] == 60
    assert st["output_tokens"] == 7
    # and resume NEVER gets a fresh allocation
    b2.settle_attempt(b2.gate(1, 10), "ok",
                      input_tokens=1, output_tokens=1)
    b3 = LiveBudget(LiveBudgetConfig(
        max_attempts=200, default_output_ceiling=8, state_path=path))
    assert b3.snapshot()["attempts"] == 2


def test_crash_reload_settles_in_flight_conservatively(tmp_path):
    """Counterexample 5: a crash between gate and settle can never
    re-grant the attempt or its tokens."""
    path = str(tmp_path / "round.json")
    b1 = LiveBudget(LiveBudgetConfig(
        max_attempts=1, default_output_ceiling=128, state_path=path))
    b1.gate(1, 50)  # in-flight when the process "crashes" (no settle)
    persisted = json.loads((tmp_path / "round.json").read_text())["state"]
    assert persisted["reserved_attempts_in_flight"] == 1
    # reload: the in-flight attempt is settled at its reservation
    b2 = LiveBudget(LiveBudgetConfig(
        max_attempts=1, default_output_ceiling=128, state_path=path))
    st = b2.snapshot()
    assert st["attempts"] == 1
    assert st["input_tokens"] == 50
    assert st["output_tokens"] == 128
    assert st["reserved_attempts_in_flight"] == 0
    entry = st["attempt_ledger"][0]
    assert entry["status"] == "crashed_in_flight"
    # and the cap still binds — no fresh attempt is granted
    with pytest.raises(LiveBudgetExhausted) as ei:
        b2.gate(1, 10)
    assert ei.value.reason in ("max_attempts", "stopped")


def test_missing_state_file_is_a_fresh_round(tmp_path):
    b = _budget(tmp_path)  # file does not exist yet
    assert b.snapshot()["attempts"] == 0


def test_corrupt_state_file_raises(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(Exception):
        LiveBudget(LiveBudgetConfig(state_path=str(path)))


def test_prior_consumption_counts(tmp_path):
    b = _budget(tmp_path, max_attempts=2, prior_attempts=1)
    b.settle_attempt(b.gate(1, 10), "ok", input_tokens=1, output_tokens=1)
    with pytest.raises(LiveBudgetExhausted):
        b.gate(1, 10)


def test_snapshot_restore_merges_never_regresses(tmp_path):
    b = _budget(tmp_path)
    b.settle_attempt(b.gate(1, 30), "ok", input_tokens=40, output_tokens=9)
    snap = b.snapshot()
    b2 = LiveBudget(LiveBudgetConfig(
        default_output_ceiling=64,
        state_path=str(tmp_path / "other.json")))
    b2.restore(snap)
    assert b2.snapshot()["input_tokens"] == 40
    assert b2.snapshot()["attempts"] == 1
    # restoring a STALE (smaller) checkpoint never regresses spend
    b2.restore({"attempts": 0, "input_tokens": 1, "output_tokens": 0})
    st = b2.snapshot()
    assert st["attempts"] == 1
    assert st["input_tokens"] == 40


def test_metrics_never_settle_an_unrelated_inflight_attempt(tmp_path):
    b = _budget(tmp_path)
    tok = b.gate(1, 100)
    b.record(_rec(attempts=1, in_tok=9999, out_tok=9999))
    st = b.snapshot()
    assert st["attempts"] == 0
    assert st["reserved_input_tokens"] == 100
    assert st["reserved_attempts_in_flight"] == 1
    b.settle_attempt(tok, "ok", input_tokens=10, output_tokens=5)
    assert b.snapshot()["input_tokens"] == 10


@pytest.mark.anyio
async def test_concurrent_usage_settles_only_the_completing_attempt(tmp_path):
    n = 32
    budget = _budget(tmp_path)
    ready = asyncio.Event()
    release = asyncio.Event()

    async def reply(body, request):
        i = int(body["messages"][0]["content"])
        if len(endpoint.requests) == n:
            ready.set()
        await ready.wait()
        if i:
            await release.wait()
        return chat_response(usage={
            "prompt_tokens": 50 + i, "completion_tokens": 5 + i,
            "total_tokens": 55 + 2 * i,
            "prompt_tokens_details": {"cached_tokens": i + 1},
        })

    endpoint = ScriptedEndpoint(reply)
    client = _client(endpoint, budget, metrics=budget, max_in_flight=n,
                     account_id="concurrent-ledger", offline=True)
    tasks = [asyncio.create_task(client.complete(
        [{"role": "user", "content": str(i)}], max_tokens=64,
    )) for i in range(n)]
    try:
        await asyncio.wait_for(tasks[0], timeout=5)
        first = budget.snapshot()
        release.set()
        await asyncio.gather(*tasks)
        assert first["attempts"] == 1
        assert first["reserved_attempts_in_flight"] == n - 1
        st = budget.snapshot()
        assert st["attempts"] == n and st["reserved_attempts_in_flight"] == 0
        assert {e["status"] for e in st["attempt_ledger"]} == {"ok"}
        assert st["input_tokens"] == sum(50 + i for i in range(n))
        assert st["output_tokens"] == sum(5 + i for i in range(n))
        assert st["cached_input_tokens"] == sum(1 + i for i in range(n))
        assert st == _budget(tmp_path).snapshot()
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _release(client)


def test_ledger_retains_slow_attempt_across_history_rollover(tmp_path, monkeypatch):
    from urban_energy.behavior.llm import live_budget

    monkeypatch.setattr(live_budget, "_LEDGER_KEEP", 4)
    budget = _budget(tmp_path)
    slow = budget.gate(1, 100)
    for _ in range(20):
        budget.settle_attempt(budget.gate(1, 10), "ok", input_tokens=8, output_tokens=1)
    assert len(budget._state.attempt_ledger) == 4
    snap = budget.snapshot()
    assert snap["attempt_ledger"][0]["attempt_id"] == slow
    assert snap["attempts"] == 20 and snap["reserved_input_tokens"] == 100
    restored = LiveBudget(LiveBudgetConfig())
    restored.restore(snap)
    restored.settle_attempt(slow, "ok", input_tokens=25, output_tokens=3)
    assert restored.snapshot()["input_tokens"] == 185
    restored.settle_attempt(restored.gate(1, 10, 64), "ok", input_tokens=4, output_tokens=2)
    latest = restored.snapshot()
    restored.restore(snap)
    assert restored.snapshot() == latest
    recovered = _budget(tmp_path).snapshot()
    assert recovered["attempts"] == 21 and recovered["input_tokens"] == 260
    assert recovered["attempt_ledger"][0]["status"] == "crashed_in_flight"


def test_record_noop_when_settle_wired(tmp_path):
    """With settle wired, no in-flight remains at record time → no-op."""
    b = _budget(tmp_path)
    tok = b.gate(1, 100)
    b.settle_attempt(tok, "ok", input_tokens=10, output_tokens=5)
    st_before = b.snapshot()
    b.record(_rec(attempts=1, in_tok=9999, out_tok=9999))
    st = b.snapshot()
    assert st["attempts"] == st_before["attempts"] == 1
    assert st["input_tokens"] == st_before["input_tokens"] == 10


def test_settle_attempt_validation_and_idempotence(tmp_path):
    b = _budget(tmp_path)
    tok = b.gate(1, 10)
    b.settle_attempt(tok, "ok", input_tokens=2, output_tokens=1)
    b.settle_attempt(tok, "ok", input_tokens=999, output_tokens=999)
    assert b.snapshot()["input_tokens"] == 2  # double settle ignored
    b.settle_attempt("att-does-not-exist", "ok")  # unknown id: no-op
    with pytest.raises(ValueError):
        b.settle_attempt(tok, "bogus-status")


def test_reference_cost_is_separate_accounting(tmp_path):
    b = _budget(tmp_path, ref_input_chf_per_mtok=1.0,
                ref_cached_input_chf_per_mtok=0.5,
                ref_output_chf_per_mtok=2.0)
    b.settle_attempt(
        b.gate(1, 10), "ok",
        input_tokens=1_000_000, output_tokens=1_000_000,
        cached_input_tokens=200_000)
    cost = b.reference_cost_chf()
    assert cost["input_chf"] == pytest.approx(0.8)
    assert cost["cached_input_chf"] == pytest.approx(0.1)
    assert cost["output_chf"] == pytest.approx(2.0)
    s = b.summary()
    assert s["reference_cost_total_chf"] == pytest.approx(2.9)
    assert "billing_note" in s


# ------------------------------------------- client level (counterexamples)
@pytest.mark.anyio
async def test_three_timeouts_charge_conservatively(tmp_path):
    """Counterexample 1 end-to-end: 3 timeouts with unknown usage ->
    attempts=3 AND conservative tokens charged."""
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    b = _budget(tmp_path, default_output_ceiling=128)
    client = _client(
        ep, b, attempt_timeout_s=0.05,
        retry=RetryPolicy(max_attempts=3, base_backoff_s=0.001))
    try:
        with pytest.raises(Exception):
            await client.complete(DIALOG)
        assert len(ep.requests) == 3
        st = b.snapshot()
        est = client_mod._estimate_input_tokens(DIALOG)
        assert st["attempts"] == 3
        assert st["input_tokens"] == 3 * est
        assert st["output_tokens"] == 3 * 128
        assert st["reserved_attempts_in_flight"] == 0
        assert [e["status"] for e in st["attempt_ledger"]] == [
            "unknown"] * 3
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_fail_then_success_charges_both_attempts(tmp_path):
    """Counterexample 2: a retry that fails then succeeds accounts BOTH
    attempts — conservative for the failure, actual for the success."""
    async def flaky(body, req):
        if len(ep.requests) == 1:
            await asyncio.sleep(5)  # times out attempt 1
        return chat_response(usage={
            "prompt_tokens": 11, "completion_tokens": 7,
            "total_tokens": 18})

    ep = ScriptedEndpoint(flaky)
    b = _budget(tmp_path, default_output_ceiling=128)
    client = _client(
        ep, b, attempt_timeout_s=0.05,
        retry=RetryPolicy(max_attempts=2, base_backoff_s=0.001))
    try:
        result = await client.complete(DIALOG)
        assert result.content == "hello"
        assert len(ep.requests) == 2
        st = b.snapshot()
        est = client_mod._estimate_input_tokens(DIALOG)
        assert st["attempts"] == 2
        assert st["input_tokens"] == est + 11
        assert st["output_tokens"] == 128 + 7
        statuses = [e["status"] for e in st["attempt_ledger"]]
        assert statuses == ["unknown", "ok"]
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_request_max_tokens_over_budget_refused_pre_wire(tmp_path):
    """Counterexample 3 end-to-end: max_tokens=32 vs output cap 16 ->
    refused BEFORE the wire (0 HTTP requests)."""
    ep = ScriptedEndpoint()
    b = LiveBudget(LiveBudgetConfig(
        max_output_tokens=16, state_path=str(tmp_path / "s.json")))
    client = _client(ep, b)
    try:
        with pytest.raises(LiveBudgetExhausted) as ei:
            await client.complete(DIALOG, max_tokens=32)
        assert ei.value.reason in ("max_output_tokens", "stopped")
        assert len(ep.requests) == 0
        assert b.snapshot()["attempts"] == 0
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_no_max_tokens_uses_configured_ceiling(tmp_path):
    """Request without max_tokens reserves default_output_ceiling;
    actual usage still reconciles on ok."""
    ep = ScriptedEndpoint(lambda b, r: chat_response(usage={
        "prompt_tokens": 11, "completion_tokens": 24,
        "total_tokens": 35}))
    b = _budget(tmp_path, default_output_ceiling=64,
                max_output_tokens=1000)
    client = _client(ep, b)
    try:
        await client.complete(DIALOG)  # no max_tokens on the call
        st = b.snapshot()
        entry = st["attempt_ledger"][0]
        assert entry["reserved_output_tokens"] == 64
        assert st["output_tokens"] == 24  # actual charged, not ceiling
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_no_bound_anywhere_refused_pre_wire(tmp_path):
    """No max_tokens on the request AND no ceiling configured -> the
    unbounded generation is never sent."""
    ep = ScriptedEndpoint()
    b = LiveBudget(LiveBudgetConfig(
        state_path=str(tmp_path / "s.json")))  # no ceiling at all
    client = _client(ep, b)
    try:
        with pytest.raises(LiveBudgetExhausted) as ei:
            await client.complete(DIALOG)
        assert ei.value.reason == "output_bound_unknown"
        assert len(ep.requests) == 0
        assert b.snapshot()["attempts"] == 0
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_round_wall_clock_bounds_in_flight_request(tmp_path):
    """Counterexample 5 end-to-end: an in-flight HTTP request is bounded
    by the round wall clock, not just checked at the gate."""
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    b = _budget(tmp_path, wall_seconds=0.08)
    client = _client(
        ep, b, attempt_timeout_s=5.0, deadline_s=30.0,
        retry=RetryPolicy(max_attempts=10, base_backoff_s=0.01))
    try:
        t0 = time.monotonic()
        with pytest.raises(LLMDeadlineExceededError):
            await client.complete(DIALOG)
        assert time.monotonic() - t0 < 3.0  # bounded, not the 5s sleep
        assert len(ep.requests) == 1
        assert b.wall_remaining_s() <= 0
        with pytest.raises(LiveBudgetExhausted) as ei:
            b.gate(2, 10)
        assert ei.value.reason in ("wall_seconds", "stopped")
        # the failed in-flight attempt kept its conservative charge
        st = b.snapshot()
        assert st["attempts"] == 1
        assert st["output_tokens"] == 64
    finally:
        await _release(client)


def test_wall_remaining_shrinks_across_shared_instances(tmp_path):
    path = str(tmp_path / "round.json")
    b1 = LiveBudget(LiveBudgetConfig(
        wall_seconds=60.0, default_output_ceiling=8, state_path=path))
    b1.gate(1, 10)
    rem1 = b1.wall_remaining_s()
    time.sleep(0.05)
    # a second instance over the same state file shares the SAME clock
    b2 = LiveBudget(LiveBudgetConfig(
        wall_seconds=60.0, default_output_ceiling=8, state_path=path))
    rem2 = b2.wall_remaining_s()
    assert rem1 is not None and rem2 is not None
    assert rem2 < rem1


@pytest.mark.anyio
async def test_attempt_settle_called_once_per_provider_attempt(tmp_path):
    """Per-attempt settle fanout: fail then success -> exactly two
    settles with statuses unknown/ok."""
    settles = []

    def gate(i, est, res):
        return f"tok-{i}"

    def settle(tok, status, **kw):
        settles.append((tok, status, kw))

    seq = iter([error_response(500), chat_response()])
    ep = ScriptedEndpoint(lambda b, r: next(seq))
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1",
        attempt_gate=gate, attempt_settle=settle,
        retry=RetryPolicy(max_attempts=3, base_backoff_s=0.001))
    client = LLMClient(
        cfg, http_client=httpx.AsyncClient(transport=ep.transport()))
    try:
        await client.complete(DIALOG)
        assert [s[1] for s in settles] == ["unknown", "ok"]
        assert settles[0][0] == "tok-1" and settles[1][0] == "tok-2"
        assert settles[1][2]["input_tokens"] == 12
        assert settles[1][2]["output_tokens"] == 7
        assert settles[1][2]["cached_input_tokens"] == 3
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_settle_called_on_cancellation(tmp_path):
    settles = []
    ep = ScriptedEndpoint(lambda b, r: asyncio.sleep(5))
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1",
        attempt_gate=lambda i, e, r: "tok",
        attempt_settle=lambda tok, st, **kw: settles.append(st),
        attempt_timeout_s=60.0)
    client = LLMClient(
        cfg, http_client=httpx.AsyncClient(transport=ep.transport()))
    try:
        task = asyncio.create_task(client.complete(DIALOG))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert settles == ["unknown"]
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_gate_refusal_does_not_count_attempt(tmp_path):
    """A gate-refused pre-check must not increment rec.attempts."""
    seen = []

    def gate(i, est, res):
        seen.append(i)
        raise LiveBudgetExhausted("max_attempts")

    ep = ScriptedEndpoint()
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1",
        attempt_gate=gate)
    client = LLMClient(
        cfg, http_client=httpx.AsyncClient(transport=ep.transport()))
    try:
        with pytest.raises(LiveBudgetExhausted):
            await client.complete(DIALOG)
        assert len(ep.requests) == 0
        assert seen == [1]
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_reserved_extra_body_keys_refused_pre_wire():
    """extra_body cannot hijack reserved top-level request keys, through
    either the caller channel or configured provider_options."""
    for bad in ({"model": "evil"}, {"messages": []}, {"stream": True},
                {"max_tokens": 1}):
        ep = ScriptedEndpoint()
        client = _client_bare(ep, provider_options=bad)
        try:
            with pytest.raises(ValueError, match="reserved"):
                await client.complete(DIALOG)
            assert len(ep.requests) == 0
        finally:
            await _release(client)
    ep = ScriptedEndpoint()
    client = _client_bare(ep)
    try:
        with pytest.raises(ValueError, match="reserved"):
            await client.complete(DIALOG, provider_options={"n": 2})
        assert len(ep.requests) == 0
    finally:
        await _release(client)


def _client_bare(endpoint, **kw):
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1", **kw)
    return LLMClient(
        cfg, http_client=httpx.AsyncClient(transport=endpoint.transport()))


@pytest.mark.anyio
async def test_optional_scalars_verbatim_null_by_default():
    """Byte-parity with the vendored actor: None serializes as JSON
    null on the wire under the default config (profile=original)."""
    ep = ScriptedEndpoint()
    client = _client_bare(ep)
    try:
        await client.complete(DIALOG)
        body = ep.requests[0]
        for key in ("max_tokens", "top_p", "frequency_penalty",
                    "presence_penalty"):
            assert key in body and body[key] is None, key
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_omit_none_optionals_removes_null_keys():
    """The allowlisted opt-out translates None -> NOT_GIVEN so the four
    scalars stay absent from the request body."""
    ep = ScriptedEndpoint()
    client = _client_bare(ep, omit_none_optionals=True)
    try:
        await client.complete(DIALOG)
        body = ep.requests[0]
        for key in ("max_tokens", "top_p", "frequency_penalty",
                    "presence_penalty"):
            assert key not in body, key
        # explicit values are still sent either way
        await client.complete(
            DIALOG, max_tokens=16, top_p=0.5,
            frequency_penalty=0.1, presence_penalty=0.2)
        body = ep.requests[1]
        assert body["max_tokens"] == 16
        assert body["top_p"] == 0.5
    finally:
        await _release(client)


@pytest.mark.anyio
async def test_finish_reason_and_estimator_recorded(tmp_path):
    ep = ScriptedEndpoint(lambda b, r: chat_response(
        "ok", finish_reason="stop"))
    b = _budget(tmp_path)
    client = _client(ep, b)
    try:
        result = await client.complete(DIALOG)
        rec = result.stats
        assert rec.finish_reason == "stop"
        assert rec.input_tokens_est > 0
        assert rec.estimator == client_mod._input_estimator_name()
        # the estimate is an upper bound on reported prompt usage
        assert rec.input_tokens_est >= rec.input_tokens
    finally:
        await _release(client)


# ------------------------------------------------------------- estimator
def test_input_estimator_tiktoken_upper_bound():
    tiktoken = pytest.importorskip("tiktoken")
    if client_mod._TIKTOKEN_ENC is None:
        pytest.skip("tiktoken not importable in client module")
    msgs = [
        {"role": "system", "content": "You are a terse assistant. " * 20},
        {"role": "user", "content": "Describe home heating choices. " * 30},
    ]
    tools = [{"type": "function", "function": {
        "name": "report", "parameters": {"type": "object"}}}]
    extra = {"chat_template_kwargs": {"enable_thinking": False}}
    est = client_mod._estimate_input_tokens(
        msgs, {"type": "json_object"}, tools, extra)
    enc = tiktoken.get_encoding("cl100k_base")
    blob = "".join(
        client_mod._serialize_for_estimate(p)
        for p in (msgs, {"type": "json_object"}, tools, extra))
    actual = len(enc.encode(blob, disallowed_special=()))
    assert est >= actual
    assert client_mod._input_estimator_name() == "tiktoken_cl100k_x1.25"


def test_input_estimator_fallback_byte_bound(monkeypatch):
    """Without tiktoken the estimate is the serialized UTF-8 byte count —
    a strict bound (a BPE token never encodes fewer than one byte)."""
    monkeypatch.setattr(client_mod, "_TIKTOKEN_ENC", None)
    msgs = [{"role": "user", "content": "heating: öäü € " * 40}]
    est = client_mod._estimate_input_tokens(msgs)
    blob = client_mod._serialize_for_estimate(msgs)
    n_bytes = len(blob.encode("utf-8"))
    assert est >= n_bytes
    assert client_mod._input_estimator_name() == "utf8_bytes"
    tiktoken = pytest.importorskip("tiktoken")
    real = len(tiktoken.get_encoding("cl100k_base").encode(
        blob, disallowed_special=()))
    assert est >= real  # byte bound is stricter than the real count
