"""M6 live-smoke adapter tests — RealAS1LLM over a mock endpoint.

Fully offline: the "real RCP endpoint" is an in-process
``httpx.MockTransport``; every assertion runs on the captured request
bodies. Covers the vendored call surface under the ``original`` profile,
the allowlisted ``llm-abm-smoke`` diff, profile switching on one client,
the attempt gate, per-call ``max_attempts`` and error semantics.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from openai import APIStatusError, BadRequestError
from openai.types.chat import ChatCompletion

pytest.importorskip(
    "agentsociety.llm.llm", reason="vendor agentsociety package not installed"
)

from urban_energy.behavior.llm.as1_live import (  # noqa: E402
    COMFORT_MARKER,
    RealAS1LLM,
)
from urban_energy.behavior.llm.client import (  # noqa: E402
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
)
from urban_energy.telemetry.llm import LLMMetrics  # noqa: E402

from .mock_openai import (  # noqa: E402
    ScriptedEndpoint,
    chat_response,
    error_response,
    tool_call,
)


def make_client(endpoint: ScriptedEndpoint, **cfg_kwargs) -> LLMClient:
    cfg = LLMClientConfig(
        model="mock-model", base_url="http://mock.local/v1", **cfg_kwargs
    )
    http = httpx.AsyncClient(transport=endpoint.transport())
    return LLMClient(cfg, http_client=http)


async def release(client: LLMClient) -> None:
    """Close client AND the test-owned transport (same rule as test_client)."""
    await client.aclose()
    if not client._http.is_closed:
        await client._http.aclose()


DIALOG = [{"role": "user", "content": "ping"}]
SMOKE = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}


def make_adapter(client: LLMClient, profile: str = "original", **kw):
    return RealAS1LLM(client, api_call_profile=profile, run_id="r1", **kw)


# ------------------------------------------------------- vendored surface
@pytest.mark.anyio
async def test_original_profile_full_call_surface():
    ep = ScriptedEndpoint(lambda b, r: chat_response('{"ok": true}'))
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        dialog = [
            {"role": "system", "content": "you are terse"},
            {"role": "user", "content": "hi"},
        ]
        out = await llm.atext_request(
            dialog,
            response_format={"type": "json_object"},
            temperature=0.7,
            max_tokens=64,
            top_p=0.9,
            frequency_penalty=0.1,
            presence_penalty=0.2,
        )
        assert out == '{"ok": true}'
        body = ep.requests[0]
        assert body["messages"] == dialog  # verbatim
        assert body["response_format"] == {"type": "json_object"}
        assert body["temperature"] == 0.7
        assert body["max_tokens"] == 64
        assert body["top_p"] == 0.9
        assert body["frequency_penalty"] == 0.1
        assert body["presence_penalty"] == 0.2
        assert body["model"] == "mock-model"
    finally:
        await release(client)


@pytest.mark.anyio
async def test_omitted_optionals_verbatim_null_by_default():
    """Vendored byte-parity: unset scalar optionals serialize as JSON
    null on the wire (the vendored actor's original request form)."""
    ep = ScriptedEndpoint()
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        await llm.atext_request(DIALOG)
        body = ep.requests[0]
        for key in (
            "response_format",
            "tools",
            "tool_choice",
            "thinking",
            "chat_template_kwargs",
        ):
            assert key not in body, key
        # the four scalar optionals go out verbatim as null
        for key in (
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
        ):
            assert key in body and body[key] is None, key
        assert body["messages"] == DIALOG
    finally:
        await release(client)


@pytest.mark.anyio
async def test_omit_none_optionals_absent_not_null():
    """The allowlisted opt-out omits the four unset scalars entirely."""
    ep = ScriptedEndpoint()
    client = make_client(ep, omit_none_optionals=True)
    llm = make_adapter(client)
    try:
        await llm.atext_request(DIALOG)
        body = ep.requests[0]
        for key in (
            "response_format",
            "tools",
            "tool_choice",
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
            "thinking",
            "chat_template_kwargs",
        ):
            assert key not in body, key
        assert body["messages"] == DIALOG
    finally:
        await release(client)


@pytest.mark.anyio
async def test_tools_path_returns_chat_completion():
    tc = tool_call("report_resident_control", {"action_type": "hold"})
    ep = ScriptedEndpoint(lambda b, r: chat_response(None, tool_calls=[tc]))
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "report_resident_control",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        resp = await llm.atext_request(
            DIALOG,
            tools=tools,
            tool_choice={
                "type": "function",
                "function": {"name": "report_resident_control"},
            },
        )
        assert isinstance(resp, ChatCompletion)
        fn = resp.choices[0].message.tool_calls[0].function
        assert fn.name == "report_resident_control"
        sent = ep.requests[0]
        assert sent["tools"] == tools
        assert sent["tool_choice"]["function"]["name"] == (
            "report_resident_control"
        )
    finally:
        await release(client)


@pytest.mark.anyio
async def test_none_content_raises_value_error():
    ep = ScriptedEndpoint(lambda b, r: chat_response(None))
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        with pytest.raises(ValueError, match="No content"):
            await llm.atext_request(DIALOG)
    finally:
        await release(client)


def test_invalid_profile_rejected():
    ep = ScriptedEndpoint()
    client = make_client(ep)
    try:
        with pytest.raises(ValueError, match="api_call_profile"):
            RealAS1LLM(client, api_call_profile="not-a-profile")
    finally:
        pass


# --------------------------------------------------------- smoke profile
@pytest.mark.anyio
async def test_original_smoke_original_roundtrip_no_residual():
    """original -> smoke -> original on ONE client: the third request is
    byte-identical to the first — no residual chat_template_kwargs and no
    mutated client state."""
    ep = ScriptedEndpoint(lambda b, r: chat_response("ok"))
    client = make_client(ep)
    a1 = make_adapter(client, "original")
    a2 = make_adapter(client, "llm-abm-smoke", smoke_overrides=SMOKE)
    # overrides configured but the profile forbids them from the wire
    a3 = make_adapter(client, "original", smoke_overrides=SMOKE)
    try:
        assert await a1.atext_request(DIALOG) == "ok"
        assert await a2.atext_request(DIALOG) == "ok"
        assert await a3.atext_request(DIALOG) == "ok"

        first, smoke, third = ep.requests
        assert third == first  # clean roundtrip, nothing leaked
        assert "chat_template_kwargs" not in first
        # exactly the allowlisted diff; everything else identical
        assert smoke["chat_template_kwargs"] == {"enable_thinking": False}
        diff_keys = {
            k for k in set(smoke) | set(first) if smoke.get(k) != first.get(k)
        }
        assert diff_keys == {"chat_template_kwargs"}
        assert smoke["messages"] == first["messages"]
        # same endpoint/model across profiles; client counters only grow
        assert smoke["model"] == first["model"] == "mock-model"
        assert client.prompt_tokens_used == 36  # 3 calls x 12 tokens
        assert a2.prompt_tokens_used == 12
        assert a3.profile_overrides_active == {}
        assert a2.profile_overrides_active == SMOKE
    finally:
        await release(client)


@pytest.mark.anyio
async def test_smoke_override_deep_merge_caller_wins():
    ep = ScriptedEndpoint(lambda b, r: chat_response("ok"))
    client = make_client(ep)
    llm = make_adapter(client, "llm-abm-smoke", smoke_overrides=SMOKE)
    try:
        await llm.atext_request(
            DIALOG,
            provider_options={
                "chat_template_kwargs": {"enable_thinking": True, "x": 1}
            },
        )
        # caller leaf wins; sibling caller keys are kept; smoke leaf that
        # was overridden is absent from sent_overrides
        assert ep.requests[0]["chat_template_kwargs"] == {
            "enable_thinking": True,
            "x": 1,
        }
        assert llm._log_list[0]["sent_overrides"] == {}

        await llm.atext_request(
            DIALOG, provider_options={"custom_flag": 7})
        assert ep.requests[1]["custom_flag"] == 7
        assert ep.requests[1]["chat_template_kwargs"] == {
            "enable_thinking": False
        }
        assert llm._log_list[1]["sent_overrides"] == {
            "chat_template_kwargs": {"enable_thinking": False}
        }
    finally:
        await release(client)


def test_unknown_smoke_override_key_rejected():
    ep = ScriptedEndpoint()
    client = make_client(ep)
    with pytest.raises(ValueError, match="smoke_overrides"):
        RealAS1LLM(
            client,
            api_call_profile="llm-abm-smoke",
            smoke_overrides={"temperature": 0.0},
        )


# --------------------------------------------------------- bookkeeping
@pytest.mark.anyio
async def test_tags_stage_and_request_records():
    ep = ScriptedEndpoint(lambda b, r: chat_response("ok"))
    metrics = LLMMetrics()
    client = make_client(ep, metrics=metrics)
    llm = make_adapter(client)
    llm.current_agent = "p7"
    llm.current_tick_id = 42
    llm.current_elapsed_s = 12600
    try:
        await llm.atext_request(
            [{"role": "user", "content": f"{COMFORT_MARKER}\nchoose"}]
        )
        rec = metrics.records[0]
        assert rec.tags == {
            "run_id": "r1",
            "person": "p7",
            "tick_id": "42",
            "elapsed_s": "12600",
            "stage": "comfort",
        }
        entry = llm._log_list[0]
        assert entry["status"] == "success"
        assert entry["attempts"] == 1
        assert entry["input_tokens"] == 12
        assert entry["tags"]["stage"] == "comfort"
        assert llm.get_log_list() is llm._log_list
        # ScriptedAS1LLM parity: agent + full dialog
        assert llm.requests[0]["agent"] == "p7"
        assert llm.requests[0]["dialog"][0]["content"].startswith(
            COMFORT_MARKER
        )
    finally:
        await release(client)


@pytest.mark.anyio
async def test_stage_classification():
    ep = ScriptedEndpoint(lambda b, r: chat_response("ok"))
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        cases = [
            ("Guidance Options: pick one", "guidance"),
            ("draft the plan for today", "plan"),
            ("list execution steps", "plan"),
            ("evaluation system satisfaction update", "needs"),
            ("hello there", "agent"),
        ]
        for text, want in cases:
            await llm.atext_request([{"role": "user", "content": text}])
            assert llm._log_list[-1]["tags"]["stage"] == want, text
    finally:
        await release(client)


@pytest.mark.anyio
async def test_aclose_idempotent_and_ownership():
    ep = ScriptedEndpoint()
    client = make_client(ep)
    llm = RealAS1LLM(client, owns_client=False)
    try:
        await llm.aclose()
        await llm.aclose()  # idempotent
        assert not client._http.is_closed  # caller-owned: untouched
        owning = RealAS1LLM(client, owns_client=True)
        await owning.aclose()
    finally:
        await release(client)


def test_effective_request_config_has_no_secrets_or_prompts():
    ep = ScriptedEndpoint()
    client = make_client(ep)
    llm = make_adapter(
        client, "llm-abm-smoke", smoke_overrides=SMOKE
    )
    cfg = llm.effective_request_config()
    assert cfg["api_call_profile"] == "llm-abm-smoke"
    assert cfg["model"] == "mock-model"
    assert cfg["base_url"] == "http://mock.local/v1"
    assert cfg["applied_smoke_overrides"] == SMOKE
    assert cfg["max_attempts_default"] == client.config.retry.max_attempts
    blob = str(cfg)
    assert "api_key" not in blob and "messages" not in blob
    assert "sk-" not in blob


# ------------------------------------------------------------- attempt gate
@pytest.mark.anyio
async def test_attempt_gate_fires_once_per_attempt_1based():
    seen = []
    seq = iter([error_response(500), chat_response("ok")])
    ep = ScriptedEndpoint(lambda b, r: next(seq))
    client = make_client(
        ep,
        attempt_gate=lambda i, est, res: seen.append((i, est)),
        retry=RetryPolicy(max_attempts=3, base_backoff_s=0.001),
        deadline_s=5.0,
    )
    llm = make_adapter(client)
    try:
        assert await llm.atext_request(DIALOG) == "ok"
        assert [i for i, _ in seen] == [1, 2]
        assert all(est > 0 for _, est in seen)
    finally:
        await release(client)


@pytest.mark.anyio
async def test_attempt_gate_budget_abort_one_record():
    class TokenBudgetExceeded(RuntimeError):
        pass

    def gate(i, est, res):
        raise TokenBudgetExceeded("token budget spent")

    ep = ScriptedEndpoint()
    metrics = LLMMetrics()
    client = make_client(ep, attempt_gate=gate, metrics=metrics)
    llm = make_adapter(client)
    try:
        with pytest.raises(TokenBudgetExceeded):
            await llm.atext_request(DIALOG)
        assert len(ep.requests) == 0  # provider never touched
        assert len(metrics.records) == 1  # _emit fired exactly once
        rec = metrics.records[0]
        assert rec.status == "failed"
        assert rec.error_kind == "budget_exhausted"
        assert client._group_limiter.in_flight == 0  # permits released
    finally:
        await release(client)


# ------------------------------------------------------------ retries/errors
@pytest.mark.anyio
async def test_max_attempts_per_call_override_bounds_retries():
    ep = ScriptedEndpoint(lambda b, r: error_response(500, "always down"))
    client = make_client(
        ep, retry=RetryPolicy(max_attempts=10, base_backoff_s=0.001),
        deadline_s=10.0,
    )
    llm = make_adapter(client)
    try:
        with pytest.raises(APIStatusError):
            await llm.atext_request(DIALOG, retries=3)
        assert len(ep.requests) == 3  # per-call cap, not the config's 10
    finally:
        await release(client)


@pytest.mark.anyio
async def test_retryable_500_succeeds_within_cap():
    seq = iter([error_response(500), error_response(503), chat_response("ok")])
    ep = ScriptedEndpoint(lambda b, r: next(seq))
    client = make_client(
        ep, retry=RetryPolicy(max_attempts=4, base_backoff_s=0.001),
        deadline_s=5.0,
    )
    llm = make_adapter(client)
    try:
        assert await llm.atext_request(DIALOG) == "ok"
        assert len(ep.requests) == 3
        assert llm._log_list[0]["attempts"] == 3
    finally:
        await release(client)


@pytest.mark.anyio
async def test_non_retryable_400_single_attempt():
    ep = ScriptedEndpoint(lambda b, r: error_response(400, "bad request"))
    client = make_client(
        ep, retry=RetryPolicy(max_attempts=5, base_backoff_s=0.001)
    )
    llm = make_adapter(client)
    try:
        with pytest.raises(BadRequestError):
            await llm.atext_request(DIALOG)
        assert len(ep.requests) == 1
    finally:
        await release(client)


@pytest.mark.anyio
async def test_timeout_maps_to_deadline():
    async def slow(body, req):
        await asyncio.sleep(5)
        return chat_response()

    ep = ScriptedEndpoint(slow)
    client = make_client(ep)
    llm = make_adapter(client)
    try:
        with pytest.raises(TimeoutError):
            await llm.atext_request(DIALOG, timeout=0.05)
    finally:
        await release(client)


# ------------------------------------------------------------- marker parity
def test_comfort_marker_matches_scripted_double():
    as1_runtime = pytest.importorskip(
        "urban_energy.behavior.llm.as1_runtime",
        reason="vendor AS1 runtime deps not installed",
    )
    assert COMFORT_MARKER == as1_runtime.ScriptedAS1LLM.COMFORT_MARKER
