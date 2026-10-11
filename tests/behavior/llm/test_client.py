"""Offline tests for the M1 reliable LLM client.

All tests run against an in-process httpx.MockTransport — no real API.
Covers text/JSON/forced-tool_call returns, 429+Retry-After, 5xx, timeout,
cancellation and out-of-order completion; asserts in-flight never exceeds
the budget and other requests complete while one backs off (E04/E05/E06).
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from openai import APIStatusError, BadRequestError

from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    LLMDeadlineExceededError,
    LLMQueueTimeoutError,
    LLMProviderParamError,
    RetryPolicy,
    classify_error,
)
from urban_energy.telemetry.llm import LLMMetrics

from .mock_openai import ScriptedEndpoint, chat_response, error_response, tool_call


def make_client(endpoint: ScriptedEndpoint, **cfg_kwargs) -> LLMClient:
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1", **cfg_kwargs
    )
    http = httpx.AsyncClient(transport=endpoint.transport())
    return LLMClient(cfg, http_client=http)


DIALOG = [{"role": "user", "content": "ping"}]


# ---------------------------------------------------------------- happy path
@pytest.mark.anyio
async def test_text_response():
    ep = ScriptedEndpoint()
    client = make_client(ep)
    try:
        result = await client.complete(DIALOG)
        assert result.content == "hello"
        assert result.usage["input_tokens"] == 12
        assert result.usage["cached_input_tokens"] == 3
        assert ep.requests[0]["model"] == "mock-model"
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_json_response_format_passthrough():
    ep = ScriptedEndpoint(lambda b, r: chat_response('{"a": 1}'))
    client = make_client(ep)
    try:
        result = await client.complete(
            DIALOG, response_format={"type": "json_object"}
        )
        assert json.loads(result.content) == {"a": 1}
        assert ep.requests[0]["response_format"] == {"type": "json_object"}
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_forced_tool_call_returns_real_tool_calls():
    # E04: dispatcher needs real tool_calls, not a JSON string in content
    tc = tool_call("select_block", {"block_name": "mobilityblock", "reason": "x"})
    ep = ScriptedEndpoint(lambda b, r: chat_response(None, tool_calls=[tc]))
    client = make_client(ep)
    try:
        result = await client.complete(
            DIALOG,
            tools=[{"type": "function", "function": {"name": "select_block",
                    "parameters": {"type": "object", "properties": {}}}}],
            tool_choice={"type": "function", "function": {"name": "select_block"}},
        )
        assert result.tool_calls
        assert result.tool_calls[0].function.name == "select_block"
        args = json.loads(result.tool_calls[0].function.arguments)
        assert args["block_name"] == "mobilityblock"
        sent = ep.requests[0]
        assert sent["tool_choice"]["function"]["name"] == "select_block"
    finally:
        await client.aclose()


# ---------------------------------------------------------------- retries
@pytest.mark.anyio
async def test_429_retry_after_honored():
    calls = []

    async def handler(body, req):
        calls.append(time.monotonic())
        if len(calls) == 1:
            return error_response(429, "rate limited", retry_after=0.2)
        return chat_response("recovered")

    ep = ScriptedEndpoint(handler)
    client = make_client(ep, retry=RetryPolicy(max_attempts=3))
    try:
        t0 = time.monotonic()
        result = await client.complete(DIALOG)
        assert result.content == "recovered"
        # the second attempt must not fire before the Retry-After delay
        assert calls[1] - calls[0] >= 0.19
        assert result.stats.attempts == 2
        assert result.stats.error_kind == "http_429"
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_5xx_then_success():
    seq = iter([error_response(503), error_response(500), chat_response("ok")])
    ep = ScriptedEndpoint(lambda b, r: next(seq))
    client = make_client(ep, retry=RetryPolicy(max_attempts=4))
    try:
        result = await client.complete(DIALOG)
        assert result.content == "ok"
        assert result.stats.attempts == 3
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_non_retryable_400_raises_immediately():
    ep = ScriptedEndpoint(lambda b, r: error_response(400, "bad request"))
    client = make_client(ep, retry=RetryPolicy(max_attempts=5))
    try:
        with pytest.raises(BadRequestError):
            await client.complete(DIALOG)
        assert len(ep.requests) == 1  # no wasted retries on permanent errors
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_attempt_timeout_is_retryable_and_bounded():
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    client = make_client(
        ep,
        attempt_timeout_s=0.05,
        deadline_s=0.4,
        retry=RetryPolicy(max_attempts=10, base_backoff_s=0.01),
    )
    try:
        with pytest.raises(Exception):
            await client.complete(DIALOG)
        # deadline bound: far fewer than max_attempts ran
        assert len(ep.requests) < 10
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_deadline_exceeded_raises():
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    client = make_client(
        ep, attempt_timeout_s=5.0, deadline_s=0.05,
        retry=RetryPolicy(max_attempts=3),
    )
    try:
        with pytest.raises(TimeoutError):
            await client.complete(DIALOG)
    finally:
        await client.aclose()


# -------------------------------------------------------- concurrency budget
@pytest.mark.anyio
async def test_in_flight_never_exceeds_cap_and_out_of_order_completion():
    in_flight = 0
    max_seen = 0

    async def handler(body, req):
        nonlocal in_flight, max_seen
        in_flight += 1
        max_seen = max(max_seen, in_flight)
        # out-of-order: earlier requests sleep longer
        idx = body["messages"][0]["content"]
        await asyncio.sleep(0.05 if idx == "0" else 0.005)
        in_flight -= 1
        return chat_response(f"done-{idx}")

    ep = ScriptedEndpoint(handler)
    client = make_client(ep, max_in_flight=3)
    try:
        results = await asyncio.gather(
            *[
                client.complete([{"role": "user", "content": str(i)}])
                for i in range(8)
            ]
        )
        assert sorted(r.content for r in results) == sorted(
            f"done-{i}" for i in range(8)
        )
        assert max_seen <= 3  # hard cap held
        assert in_flight == 0  # no leaked permits
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_backing_off_request_does_not_block_others():
    """E05/E06: while one request sits in backoff, others still complete."""
    release = asyncio.Event()

    async def handler(body, req):
        if body["messages"][0]["content"] == "unlucky":
            if not release.is_set():
                release.set()
                return error_response(429, "slow down", retry_after=0.3)
            return chat_response("late-ok")
        return chat_response("fast")

    ep = ScriptedEndpoint(handler)
    client = make_client(ep, max_in_flight=4)
    try:
        async def unlucky():
            return await client.complete(
                [{"role": "user", "content": "unlucky"}]
            )

        async def others():
            return await asyncio.gather(
                *[
                    client.complete([{"role": "user", "content": f"fast-{i}"}])
                    for i in range(3)
                ]
            )

        t0 = time.monotonic()
        u, o = await asyncio.gather(unlucky(), others())
        assert all(r.content == "fast" for r in o)
        assert u.content == "late-ok"
        assert time.monotonic() - t0 >= 0.29  # unlucky really waited
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_queue_timeout_rejects_waiting_request():
    gate = asyncio.Event()

    async def handler(body, req):
        await gate.wait()
        return chat_response()

    ep = ScriptedEndpoint(handler)
    client = make_client(ep, max_in_flight=1, queue_timeout_s=0.05)
    try:
        first = asyncio.create_task(client.complete(DIALOG))
        await asyncio.sleep(0.01)  # let the first take the single permit
        with pytest.raises(LLMQueueTimeoutError):
            await client.complete(DIALOG)
        gate.set()
        await first
        assert client._group_limiter.in_flight == 0
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_cancellation_releases_permit():
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    client = make_client(ep, max_in_flight=2)
    try:
        task = asyncio.create_task(client.complete(DIALOG))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._group_limiter.in_flight == 0
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_account_level_hard_cap_across_clients():
    in_flight = 0
    max_seen = 0

    async def handler(body, req):
        nonlocal in_flight, max_seen
        in_flight += 1
        max_seen = max(max_seen, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return chat_response()

    ep = ScriptedEndpoint(handler)
    http = httpx.AsyncClient(transport=ep.transport())
    c1 = LLMClient(
        LLMClientConfig(
            model="m1", base_url="http://mock.local/v1", account_id="acct",
            max_in_flight=10, account_max_in_flight=2,
        ),
        http_client=http,
    )
    c2 = LLMClient(
        LLMClientConfig(
            model="m2", base_url="http://mock.local/v1", account_id="acct",
            max_in_flight=10, account_max_in_flight=2,
        ),
        http_client=http,
    )
    try:
        await asyncio.gather(*[c1.complete(DIALOG) for _ in range(3)],
                             *[c2.complete(DIALOG) for _ in range(3)])
        assert max_seen <= 2  # shared account budget spans quota groups
    finally:
        await c1.aclose()
        await c2.aclose()


# ------------------------------------------------------------- params / stats
@pytest.mark.anyio
async def test_thinking_and_provider_options_recorded_and_sent():
    captured = {}

    def handler(body, req):
        captured.update(body)
        return chat_response()

    ep = ScriptedEndpoint(handler)
    metrics = LLMMetrics()
    client = make_client(
        ep,
        metrics=metrics,
        thinking={"type": "enabled", "budget_tokens": 128},
        provider_options={"chat_template_kwargs": {"x": 1}},
    )
    try:
        result = await client.complete(DIALOG)
        assert captured["thinking"] == {"type": "enabled", "budget_tokens": 128}
        assert captured["chat_template_kwargs"] == {"x": 1}
        sent = result.stats.provider_options_sent
        assert sent["thinking"]["budget_tokens"] == 128
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_unsupported_provider_param_fails_loudly():
    def handler(body, req):
        return error_response(
            400, "model does not support parameters: ['thinking']"
        )

    ep = ScriptedEndpoint(handler)
    client = make_client(ep, thinking={"type": "enabled"})
    try:
        with pytest.raises(LLMProviderParamError):
            await client.complete(DIALOG)
        assert len(ep.requests) == 1
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_metrics_summary_populated():
    seq = iter([error_response(429, retry_after=0.01), chat_response("ok")])
    ep = ScriptedEndpoint(lambda b, r: next(seq))
    metrics = LLMMetrics()
    client = make_client(ep, metrics=metrics)
    try:
        await client.complete(DIALOG)
    finally:
        await client.aclose()
    s = metrics.summary()
    assert s["calls"] == 1 and s["success"] == 1
    assert s["attempts_total"] == 2
    assert s["input_tokens"] == 12 and s["cached_input_tokens"] == 3
    assert s["e2e_latency"]["p50_s"] is not None
    assert s["queue_latency"]["p50_s"] is not None


def test_classify_error_sync():
    req = httpx.Request("POST", "http://x/v1/chat/completions")
    resp = httpx.Response(429, request=req)
    err = APIStatusError("rate", response=resp, body=None)
    assert classify_error(err) == (True, "http_429")
    resp2 = httpx.Response(404, request=req)
    err2 = APIStatusError("nf", response=resp2, body=None)
    assert classify_error(err2) == (False, "http_404")
