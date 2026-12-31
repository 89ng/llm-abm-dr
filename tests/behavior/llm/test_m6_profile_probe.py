"""M6-02/03 regression: original wire parity, smoke allowlist, probe
capability verdicts — all against httpx.MockTransport, fake credentials.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import yaml
from openai import NOT_GIVEN, AsyncOpenAI

from urban_energy.behavior.llm.as1_live import RealAS1LLM
from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
)
from urban_energy.telemetry.llm import LLMMetrics


def _make_client(requests: list, reply=None, http=None) -> LLMClient:
    reply = reply or {"content": "READY", "tools": None}

    def transport(request):
        body = json.loads(request.content)
        requests.append(body)
        msg = {"role": "assistant", "content": reply["content"]}
        if reply.get("tools") is not None:
            msg["tool_calls"] = reply["tools"]
        return httpx.Response(
            200,
            json={
                "id": "mock-id",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [{
                    "index": 0,
                    "message": msg,
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1,
                          "total_tokens": 3},
            })

    http = http or httpx.AsyncClient(
        transport=httpx.MockTransport(transport))
    return LLMClient(
        LLMClientConfig(
            model="fixed-model",
            base_url="http://mock.local/v1",
            retry=RetryPolicy(max_attempts=1),
            metrics=LLMMetrics()),
        http_client=http)


def _run(coro):
    return asyncio.run(coro)


MSG = [{"role": "user", "content": "fixture"}]
TOOLS = [{
    "type": "function",
    "function": {"name": "hold", "parameters": {"type": "object"}},
}]


def test_original_wire_parity_with_vendor(tmp_path):
    """Original profile must reproduce the vendored actor's HTTP body —
    including explicit null scalars (M6-02)."""
    requests: list = []

    async def go():
        def record_and_reply(r):
            requests.append(json.loads(r.content))
            return httpx.Response(
                200,
                json={
                    "id": "v", "object": "chat.completion",
                    "created": 0,
                    "model": requests[-1]["model"],
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant",
                                    "content": "ok"},
                        "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1,
                              "completion_tokens": 1,
                              "total_tokens": 2}})

        raw_http = httpx.AsyncClient(
            transport=httpx.MockTransport(record_and_reply))
        raw = AsyncOpenAI(
            api_key="OFFLINE_TEST", base_url="http://mock.local/v1",
            http_client=raw_http, max_retries=0)
        # exact vendored-actor call with default arguments
        await raw.chat.completions.create(
            model="fixed-model", messages=MSG, response_format=NOT_GIVEN,
            temperature=1, max_tokens=None, top_p=None,
            frequency_penalty=None, presence_penalty=None, stream=False,
            tools=NOT_GIVEN, tool_choice=NOT_GIVEN)
        vendor_body = requests[-1]
        await raw.close()
        adapter = RealAS1LLM(
            _make_client(requests), api_call_profile="original")
        await adapter.atext_request(MSG)
        return vendor_body, requests[-1]

    vendor, original = _run(go())
    assert original == vendor


def test_original_smoke_original_wire_restored():
    """original -> smoke -> original: no residual config contamination."""
    requests: list = []

    async def go():
        client = _make_client(requests)
        a = RealAS1LLM(client, api_call_profile="original")
        await a.atext_request(MSG)
        b = RealAS1LLM(
            client, api_call_profile="llm-abm-smoke",
            smoke_overrides={"extra_body": {
                "chat_template_kwargs": {"enable_thinking": False}}})
        await b.atext_request(MSG)
        c = RealAS1LLM(client, api_call_profile="original")
        await c.atext_request(MSG)
        return requests

    bodies = _run(go())
    assert bodies[0] == bodies[2]
    assert bodies[1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in bodies[0]


@pytest.mark.parametrize("bad", [
    {"extra_body": {"model": "evil"}},
    {"extra_body": {"messages": [{"role": "user", "content": "x"}]}},
    {"extra_body": {"tools": []}},
    {"extra_body": {"chat_template_kwargs": {"other": True}}},
    {"extra_body": {"chat_template_kwargs": {"enable_thinking": "x"}}},
    {"extra_body": {"unknown_key": {}}},
    {"max_tokens": 5},
    {"model": "x"},
    {"messages": []},
    {"omit_null_optionals": "yes"},
])
def test_smoke_allowlist_rejects_unapproved_paths(bad):
    with pytest.raises(ValueError, match="smoke|approved|override"):
        RealAS1LLM(
            _make_client([]), api_call_profile="llm-abm-smoke",
            smoke_overrides=bad)


def test_smoke_extra_body_cannot_hijack_routing():
    """Even allowlisted extra_body must never reach model/messages —
    the client blocks reserved request keys before any wire send."""
    requests: list = []

    async def go():
        adapter = RealAS1LLM(
            _make_client(requests), api_call_profile="llm-abm-smoke",
            smoke_overrides={"extra_body": {
                "chat_template_kwargs": {"enable_thinking": False}}})
        with pytest.raises(ValueError):
            await adapter.atext_request(
                MSG, provider_options={"model": "hijacked"})
        with pytest.raises(ValueError):
            await adapter.atext_request(
                MSG, provider_options={
                    "messages": [{"role": "user", "content": "y"}]})
        await adapter.atext_request(MSG)

    _run(go())
    assert len(requests) == 1
    assert requests[0]["model"] == "fixed-model"
    assert requests[0]["chat_template_kwargs"] == {
        "enable_thinking": False}


def test_omit_null_optionals_is_smoke_only(tmp_path):
    """With the approved flag, the smoke profile omits null scalars;
    original keeps vendor-identical explicit nulls."""
    requests: list = []

    async def go(profile, omit):
        client = LLMClient(
            LLMClientConfig(
                model="m", base_url="http://mock.local/v1",
                retry=RetryPolicy(max_attempts=1),
                omit_none_optionals=omit),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r: (
                        requests.append(json.loads(r.content)),
                        httpx.Response(200, json={
                            "id": "x", "object": "chat.completion",
                            "created": 0, "model": "m",
                            "choices": [{
                                "index": 0,
                                "message": {"role": "assistant",
                                            "content": "ok"},
                                "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 1,
                                      "completion_tokens": 1,
                                      "total_tokens": 2}}))[1])))
        adapter = RealAS1LLM(client, api_call_profile=profile)
        await adapter.atext_request(MSG)

    _run(go("original", False))
    assert "max_tokens" in requests[-1]  # vendor sends null
    _run(go("llm-abm-smoke", True))
    assert "max_tokens" not in requests[-1]  # smoke may omit


def test_tick_zero_and_elapsed_attribution():
    """tick_id=0 must stay '0'; tick_id and elapsed_s are distinct."""
    metrics = LLMMetrics()
    requests: list = []

    def transport(r):
        requests.append(r)
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0,
            "model": "m",
            "choices": [{"index": 0,
                         "message": {"role": "assistant",
                                     "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2}})

    client = LLMClient(
        LLMClientConfig(model="m", base_url="http://mock.local/v1",
                        retry=RetryPolicy(max_attempts=1),
                        metrics=metrics),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(transport)))
    adapter = RealAS1LLM(client, run_id="r1")
    adapter.current_agent = "p1"
    adapter.current_tick_id = 0
    adapter.current_elapsed_s = 0
    _run(adapter.atext_request(MSG))
    tags = metrics.records[-1].tags
    assert tags["tick_id"] == "0"
    assert tags["elapsed_s"] == "0"
    assert tags["person"] == "p1" and tags["run_id"] == "r1"
    adapter.current_tick_id = 3
    adapter.current_elapsed_s = 900
    _run(adapter.atext_request(MSG))
    tags = metrics.records[-1].tags
    assert tags["tick_id"] == "3" and tags["elapsed_s"] == "900"


# --------------------------------------------------------------- probe


def _probe_cfg(tmp_path, **over):
    """Minimal live-probe config pointing at a mock endpoint."""
    cfg = {
        "scenario": {
            "schema_version": "0.1", "run_id": "probe-test",
            "mode": "offline",
            "calendar_start": "2025-01-31T08:00:00+01:00",
            "calendar_timezone": "Europe/Zurich",
            "id_namespace": "agentsv3", "horizon_s": 300,
            "decision_check_s": 300, "physics_substep_s": 60,
            "thermal_model": "rc_1r1c",
            "equipment_mode": "ideal_room_tracking",
            "behavior_source": "synthetic_fixture",
            "resident_policy": "llm",
            "seed_spec": {"replicate_id": "r000", "base_seed": 1,
                          "channels": ["traits"]},
            "permissions": {"1": ["request_local_setpoint"]},
            "households": [{
                "household_id": "h001", "building_id": "b001",
                "C_J_K": 1e7, "UA_W_K": 100.0,
                "initial_temperature_C": 20.0,
                "initial_target_C": 20.0,
                "heating_capacity_W": 3500.0,
                "heating_source": "heat_pump",
                "cop_model": "constant_fixture", "cop": 3.5,
                "cooling_enabled": False,
                "parameter_source": "entirely_synthetic"}],
            "persons": [{
                "person_id": "1", "household_id": "h001",
                "T_pref_C": 20.0, "comfort_low_C": 19.0,
                "comfort_high_C": 22.0,
                "trait_source": "agentsV3_scenario"}],
            "weather": {"outdoor_temperature_C": 0.0,
                        "solar_gain_W": 0.0,
                        "source": "synthetic_constant"}},
        "closed_loop": {
            "policy": {
                "kind": "as1",
                "persona": {"texts": {"1": "probe"},
                            "variant": "original",
                            "on_missing": "error"},
                "llm": {"mode": "endpoint",
                        "base_url": "https://mock.invalid/v1",
                        "model": "mock-model",
                        "api_key": "OFFLINE_TEST",
                        "api_key_env": "URBAN_ENERGY_NONEXISTENT",
                        "max_attempts": 1}},
            "source": {"kind": "synthetic_constant",
                       "occupants_present": 1,
                       "activity_code": "leisure_home",
                       "non_hvac_electric_power_W": 150.0},
            "live_smoke": {
                "stage": "stage_a_probe",
                "api_call_profile": "original",
                "budget": {
                    "state_path": str(tmp_path / "budget.json"),
                    "max_attempts": 50, "max_input_tokens": 10**6,
                    "max_output_tokens": 10**5,
                    "wall_seconds": 1800,
                    "default_output_ceiling": 256}},
        },
        "outputs_dir": str(tmp_path / "runs"),
    }
    for key, value in over.items():
        cfg["closed_loop"]["live_smoke"]["budget"][key] = value
    path = tmp_path / "probe.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return path


def _run_probe_with_mock(tmp_path, handler, **budget_over):
    """Run live_probe with LLMClient redirected at a MockTransport."""
    import urban_energy.behavior.llm.client as cm
    from urban_energy.simulation.cli import live_probe

    cfg = _probe_cfg(tmp_path, **budget_over)
    original = cm.LLMClient
    clients = []

    def factory(config):
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler))
        clients.append(http)
        return original(config, http_client=http)

    cm.LLMClient = factory
    try:
        rc = live_probe(str(cfg), "original")
    finally:
        cm.LLMClient = original
        for c in clients:
            asyncio.run(c.aclose())
    report = json.loads(
        (tmp_path / "runs" / "probe-test-probe"
         / "probe_results.json").read_text())
    return rc, report


def _is_bad_role(body) -> bool:
    return any(
        m.get("role") == "not_a_role" for m in body.get("messages", []))


def _good_handler(req):
    body = json.loads(req.content)
    if _is_bad_role(body):
        return httpx.Response(400, json={
            "error": {"message": "invalid role",
                      "type": "invalid_request_error"}})
    if body.get("tools"):
        msg = {"role": "assistant", "content": None,
               "tool_calls": [{
                   "id": "c1", "type": "function",
                   "function": {
                       "name": "request_local_setpoint",
                       "arguments": json.dumps({
                           "setpoint_C": 21.5, "reason": "probe"})}}]}
    elif body.get("response_format"):
        msg = {"role": "assistant",
               "content": json.dumps({"status": "ok", "n": 1})}
    else:
        msg = {"role": "assistant",
               "content": "READY" if body["messages"][
                   -1]["content"] != "Say OK." else "OK"}
    return httpx.Response(200, json={
        "id": "m", "object": "chat.completion", "created": 0,
        "model": body["model"],
        "choices": [{"index": 0, "message": msg,
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                  "total_tokens": 5}})


def test_probe_all_pass_with_capable_endpoint(tmp_path):
    from urban_energy.simulation.cli import _LIVE_PROBE_REQUESTS

    sent = []

    def capture(request):
        sent.append(json.loads(request.content))
        return _good_handler(request)

    rc, report = _run_probe_with_mock(tmp_path, capture)
    for body, probe in zip(sent, _LIVE_PROBE_REQUESTS, strict=True):
        kwargs = probe["kwargs"]
        assert body["max_tokens"] == kwargs["max_tokens"]
        assert body["temperature"] == kwargs["temperature"]
        assert body.get("chat_template_kwargs") == kwargs.get("provider_options", {}).get(
            "chat_template_kwargs")
    assert rc == 0, json.dumps(report["verdicts"])
    assert report["verdicts"]["plain_text"] == "pass"
    assert report["verdicts"]["json_object"] == "pass"
    assert report["verdicts"]["tool_call_forced"] == "pass"
    assert report["verdicts"]["error_400"] == "pass"
    # thinking effect is unprovable from the response surface -> unknown
    assert report["verdicts"]["thinking_channel"] == "unknown"


def test_probe_fails_on_incapable_endpoint(tmp_path):
    """Codex counterexample: NOT_READY text, non-JSON, no tool_calls —
    every content assertion must fail and rc must be nonzero."""
    seen: list = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if _is_bad_role(body):
            return httpx.Response(400, json={
                "error": {"message": "invalid role",
                          "type": "invalid_request_error"}})
        text = (
            "NOT_READY" if len(seen) == 1
            else "this is not JSON" if body.get("response_format")
            else "ordinary text without a tool call"
            if body.get("tools") else "OK")
        return httpx.Response(200, json={
            "id": "m", "object": "chat.completion", "created": 0,
            "model": body["model"],
            "choices": [{"index": 0,
                         "message": {"role": "assistant",
                                     "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2}})

    rc, report = _run_probe_with_mock(tmp_path, handler)
    assert rc == 1
    assert report["verdicts"]["plain_text"] == "fail"
    assert report["verdicts"]["json_object"] == "fail"
    assert report["verdicts"]["tool_call_forced"] == "fail"
    assert report["verdicts"]["error_400"] == "pass"


def test_probe_error_probe_rejects_wrong_category(tmp_path):
    """A timeout/5xx on the error probe is NOT a capability pass."""
    n = [0]

    def handler(req):
        n[0] += 1
        body = json.loads(req.content)
        if n[0] == 5:  # error_400 is the 5th request
            # non-retryable status outside the expected (400, 422)
            return httpx.Response(403, json={"error": {"message": "boom"}})
        if body.get("tools"):
            msg = {"role": "assistant", "content": None,
                   "tool_calls": [{
                       "id": "c", "type": "function",
                       "function": {"name": "request_local_setpoint",
                                    "arguments": '{"setpoint_C": 20}'}}]}
        elif body.get("response_format"):
            msg = {"role": "assistant", "content": '{"status":"ok","n":1}'}
        else:
            msg = {"role": "assistant", "content": "READY"}
        return httpx.Response(200, json={
            "id": "m", "object": "chat.completion", "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2}})

    rc, report = _run_probe_with_mock(tmp_path, handler)
    assert rc == 1
    assert report["verdicts"]["error_400"] == "fail"


def test_probe_budget_stop_fails_overall(tmp_path):
    """A budget stop mid-probe is reported, not hidden as success."""
    rc, report = _run_probe_with_mock(
        tmp_path, _good_handler, max_attempts=3)
    assert rc == 1
    assert report["stopped_reason"] is not None
    # 3 attempts succeeded, the 4th gate refusal is recorded, then stop
    assert len(report["results"]) == 4


def test_probe_truncation_fails(tmp_path):
    def handler(req):
        body = json.loads(req.content)
        if _is_bad_role(body):
            return httpx.Response(400, json={
                "error": {"message": "bad",
                          "type": "invalid_request_error"}})
        if body.get("tools"):
            msg = {"role": "assistant", "content": None,
                   "tool_calls": [{
                       "id": "c", "type": "function",
                       "function": {"name": "request_local_setpoint",
                                    "arguments": '{"setpoint_C": 20}'}}]}
        elif body.get("response_format"):
            msg = {"role": "assistant",
                   "content": '{"status":"ok","n":1}'}
        else:
            msg = {"role": "assistant", "content": "READY"}
        return httpx.Response(200, json={
            "id": "m", "object": "chat.completion", "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2}})

    rc, report = _run_probe_with_mock(tmp_path, handler)
    assert rc == 1
    assert report["verdicts"]["plain_text"] == "fail"
    assert report["results"][0]["evidence"]["truncated"] is True
