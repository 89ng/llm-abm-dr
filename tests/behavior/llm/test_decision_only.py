"""Offline decision wire, interruption, admission and bounded-concurrency contracts."""

import asyncio
import json
from datetime import date
from unittest.mock import Mock

import httpx
import pytest

from urban_energy.behavior.episodes import Episode, EpisodeMemoryStore
from urban_energy.behavior.interventions import (
    SYSTEM,
    TRANSPARENT,
    transparent_assignment,
    wording,
)
from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
    retry_after_seconds,
)
from urban_energy.behavior.llm.decision_only import DecisionOnlyResidentPolicy
from urban_energy.behavior.llm.decision_schema import (
    decision_response_format,
    parse_choice,
)
from urban_energy.behavior.llm.live_budget import LiveBudget, LiveBudgetConfig
from urban_energy.behavior.llm.provider import HOSTED, LOOPBACK, ProviderFactory
from urban_energy.contracts import ActionType as A
from urban_energy.contracts import (
    ComfortReference,
    ComfortState,
    DRSpec,
    ObservationBatch,
    PersonObservation,
    SimEvent,
)
from urban_energy.contracts.feasibility import feasible_actions
from urban_energy.simulation.llm_mock import _chat_response
from urban_energy.telemetry.llm.metrics import LLMMetrics

HOLD = '{"action_type":"hold","reason":"Keep the current target."}'
ACCEPT = (
    '{"action_type":"accept_dr","reason":"OK","requested_value":1.5,"unit":"K","dr_event_id":"offer"}'
)


def person(index=0):
    actions = [A.HOLD, A.REQUEST_LOCAL_SETPOINT, A.ACCEPT_DR, A.DECLINE_DR, A.WITHDRAW_DR]
    return PersonObservation(
        person_id=f"p{index}",
        household_id=f"h{index}",
        presence=True,
        comfort_reference=ComfortReference(low_C=19, high_C=24),
        comfort_state=ComfortState(),
        indoor_temperature_C=20,
        requested_setpoint_C=21,
        control_permissions=actions,
        control_capabilities=actions,
        dr_event=DRSpec(event_id="offer", status="offered", offered_delta_K=2),
    )


def batch(people, t=0, events=()):
    return ObservationBatch(
        schema_version="0.1",
        run_id="test",
        tick_id=t // 300,
        elapsed_s=t,
        snapshot_id=f"test:{t // 300}",
        observation_delta_s=300,
        calendar_time="2025-01-16T17:00:00+01:00",
        persons=people,
        events=list(events),
    )


def response(text, cache="cached_tokens"):
    payload = _chat_response([], "mock")
    payload["choices"][0].update(finish_reason="stop", message={"role": "assistant", "content": text})
    payload["usage"][cache] = 7
    return httpx.Response(200, json=payload)


def client_for(http, metrics):
    return LLMClient(
        LLMClientConfig(
            model="test-concurrent",
            base_url="http://mock.local/v1",
            offline=True,
            scientific=True,
            api_key_env=None,
            max_in_flight=2,
            metrics=metrics,
            retry=RetryPolicy(max_attempts=3, base_backoff_s=0),
        ),
        http_client=http,
    )


def test_bounded_concurrency_order_acknowledgement_and_hold():
    async def run():
        peak = active = 0
        requests = []

        async def handle(request):
            nonlocal active, peak
            requests.append(json.loads(request.content))
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.01 if len(requests) == 1 else 0.001)
            active -= 1
            return response(HOLD)

        stats = LLMMetrics()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            policy = DecisionOnlyResidentPolicy(client_for(http, stats))
            people = [person(i) for i in reversed(range(6))]
            people[0].local_heating_authority = False
            obs = batch(people)
            assert len(policy.advance(obs).due_person_ids) == 6 and not requests
            assert policy.advance(obs).due_person_ids == [f"p{i}" for i in range(6)]
            chosen = await policy.decide(obs)
            assert [d.person_id for d in chosen.decisions] == [f"p{i}" for i in range(6)]
            assert peak == 2 and len(requests) == 5
            assert {r.tags["person_id"] for r in stats.records} == {f"p{i}" for i in range(5)}
            assert all(r.cached_input_tokens == 7 for r in stats.records)
            for body in requests:
                assert body["temperature"] == 0 and body["max_tokens"] == 256 and body["seed"] == 0
                assert body["chat_template_kwargs"] == {"enable_thinking": False}
                assert None not in body.values()
                assert len(body["messages"]) == 2 and body["messages"][0] == {
                    "role": "system",
                    "content": SYSTEM,
                }
            assert not policy.advance(batch(people, 300)).due_person_ids
            people[1].comfort_state.continuous_discomfort_s = 1800
            assert not policy.advance(batch(people, 3300)).due_person_ids
            assert policy.advance(batch(people, 3600)).due_person_ids == ["p4"]
            people[1].presence = False
            assert not policy.advance(batch(people, 3900)).due_person_ids
            state = policy.snapshot()
            policy.reset([], {})
            policy.restore(state)
            assert not policy.advance(batch(people, 4200)).due_person_ids
            wet = SimEvent(
                event_id="c", person_id="p1", effective_sim_s=4200, event_type="wet_job_conflict"
            )
            assert not policy.advance(batch(people, 4200, [wet])).due_person_ids
            for mode in ("P1_MODE_M", "P1_MODE_F"):
                p = person(1)
                p.dr_event = None
                other = DecisionOnlyResidentPolicy(policy.client, mode=mode)
                assert other.advance(batch([p], 4200, [wet])).due_person_ids == ["p1"]

    asyncio.run(run())


@pytest.mark.parametrize("valid", [True, False])
def test_three_physical_attempts_one_schema_correction(valid):
    async def run():
        calls = []

        def handle(request):
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                return httpx.Response(503, json={"error": {"message": "busy"}})
            if len(calls) == 2:
                return response('{"action_type":"accept_dr","reason":"Yes"}', "prompt_cache_hit_tokens")
            return response(ACCEPT if valid else HOLD.replace("hold", "other"), "cache_read_input_tokens")

        stats = LLMMetrics()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            policy = DecisionOnlyResidentPolicy(client_for(http, stats))
            d = (await policy.decide(batch([person()]))).decisions[0]
            assert d.reason_code == ("retried" if valid else "failed")
            assert d.action_type == (A.ACCEPT_DR if valid else A.HOLD)
            assert len(calls) == 3 and sum(r.attempts for r in stats.records) == 3
            assert {r.request_id for r in stats.records} == {d.request_id}
            assert all(r.cached_input_tokens == 7 for r in stats.records)
            assert "validation_errors" in calls[-1]["messages"][1]["content"]
            assert len(calls[-1]["messages"]) == 2
            expected = decision_response_format(person(), feasible_actions(person()))
            assert all(call["response_format"] == expected for call in calls)

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        HOLD.replace("hold", "defer_appliance"),
        HOLD.replace("Keep the current target.", " "),
        HOLD.replace("Keep the current target.", "x" * 601),
        HOLD.replace("Keep the current target.", r"\t\n "),
        HOLD.replace("Keep", r"Keep\u0000"),
        HOLD.replace("Keep", "<think>Keep"),
        HOLD.replace("Keep", "</THINK>Keep"),
        HOLD.replace("Keep", r"\u003cthink\u003eKeep"),
        '{"action_type":"hold"}',
        HOLD.replace('"reason":', '"reason":"x","reason":'),
        ACCEPT.replace('"K"', '"degC"'),
        ACCEPT.replace("1.5", "0"),
        ACCEPT.replace("1.5", "2.1"),
        ACCEPT.replace("1.5", "NaN"),
        ACCEPT.replace("1.5", '"1.5"'),
        ACCEPT.replace("offer", "stale"),
        ACCEPT.replace('"action_type":"accept_dr",', ""),
        ACCEPT.replace('"requested_value":1.5,', ""),
        ACCEPT.replace(',"dr_event_id":"offer"', ""),
        '{"action_type":"request_local_setpoint","requested_value":20,"unit":"K","reason":"cold"}',
    ],
)
def test_no_semantic_repair(invalid):
    p = person()
    with pytest.raises(ValueError):
        parse_choice(invalid, "stop", p, feasible_actions(p))


@pytest.mark.parametrize(
    "reason",
    [
        "18.8°C < 19.0°C.\nThe target is > 20°C, so I will wait.",
        "I prefer to keep the current temperature for now. " * 6,
        "x" * 600,
    ],
)
def test_brief_reason_preserves_comparisons_and_whitespace(reason):
    p = person()
    raw = json.dumps({"action_type": "hold", "reason": reason})
    choice, repaired = parse_choice(raw, "stop", p, feasible_actions(p))
    assert not repaired and choice.reason == reason
    assert "a brief plain reason (1-2 sentences)" in SYSTEM


def test_schema_and_prompt_match_each_permitted_action():
    p = person()
    p.dr_event = DRSpec(event_id="this-evening", offered_delta_K=-1.75)
    fields = {
        A.HOLD: [],
        A.ACCEPT_DR: ["dr_event_id", "requested_value", "unit"],
        A.DECLINE_DR: ["dr_event_id"],
        A.WITHDRAW_DR: ["dr_event_id"],
        A.REQUEST_LOCAL_SETPOINT: ["requested_value", "unit"],
    }
    allowed = frozenset(fields)
    fmt = decision_response_format(p, allowed)
    assert fmt["type"] == "json_schema"
    spec = fmt["json_schema"]
    assert spec["strict"] is True and spec["name"] == "resident_decision"
    variants = spec["schema"]["anyOf"]
    assert len(variants) == len(allowed)
    policy = DecisionOnlyResidentPolicy(Mock(spec=LLMClient))
    prompt = policy.messages(batch([p]), p, allowed)[1]["content"]
    instructions = json.loads(prompt.split("Permitted actions\n")[1])
    for action, branch in zip(sorted(allowed), variants, strict=True):
        assert branch["type"] == "object" and branch["additionalProperties"] is False
        props = branch["properties"]
        assert list(props) == branch["required"] == ["action_type", *fields[action], "reason"]
        assert props["action_type"] == {"type": "string", "const": action.value}
        assert props["reason"] == {"type": "string", "minLength": 1, "maxLength": 600}
        assert instructions[action.value].split(", ")[-1] == "reason"
        if "dr_event_id" in props:
            assert props["dr_event_id"] == {"type": "string", "const": "this-evening"}
        if action == A.ACCEPT_DR:
            assert props["unit"] == {"type": "string", "const": "K"}
            assert props["requested_value"] == {
                "type": "number", "exclusiveMinimum": 0, "maximum": 1.75
            }
        if action == A.REQUEST_LOCAL_SETPOINT:
            assert props["unit"] == {"type": "string", "const": "degC"}
            assert props["requested_value"] == {"type": "number", "minimum": 5, "maximum": 30}
        single = decision_response_format(p, frozenset({action}))
        assert single["json_schema"]["schema"] == branch


@pytest.mark.parametrize("event", [None, DRSpec(event_id="", offered_delta_K=0)])
def test_schema_without_event_uses_nonempty_id_and_positive_reduction(event):
    p = person()
    p.dr_event = event
    fmt = decision_response_format(p, frozenset({A.ACCEPT_DR}))
    props = fmt["json_schema"]["schema"]["properties"]
    assert props["dr_event_id"] == {"type": "string", "minLength": 1}
    assert props["requested_value"] == {"type": "number", "exclusiveMinimum": 0}
    with pytest.raises(ValueError):
        decision_response_format(p, frozenset())
    with pytest.raises(ValueError):
        decision_response_format(p, frozenset({A.DEFER_APPLIANCE}))


def test_syntax_repair_and_framing(tmp_path):
    p = person()
    allowed = feasible_actions(p)
    assert parse_choice(HOLD[:-1] + ",}", "stop", p, allowed)[1]
    assert not parse_choice(ACCEPT, "stop", p, allowed)[1]
    with pytest.raises(ValueError):
        parse_choice(HOLD, "length", p, allowed)
    assert all(len(t.split()) == 35 for t in TRANSPARENT)
    households = list(map(str, range(64)))
    permutation = transparent_assignment(households, 10)
    assert permutation == transparent_assignment(households[::-1], 10)
    assert sorted(list(permutation.values()).count(t) for t in set(permutation.values())) == [21, 21, 22]
    assert not wording("B") and not wording("A")
    assert "heating" not in wording("A", frozenset(["washer"]))
    assert "appliances" not in wording("A", frozenset(["heating"]))
    assert "compressor" in wording("D_adaptive")
    store = EpisodeMemoryStore(tmp_path / "memory.jsonl")
    store.latest["p0"] = Episode(
        evening=date(2025, 1, 15),
        person_id="p0",
        household_id="h0",
        min_temp_C=18.5,
        min_temp_time="18:15",
    )
    policy = DecisionOnlyResidentPolicy(
        Mock(spec=LLMClient), biographies={"p0": "A fixed biography."}, usual={"h0": {"17": 21}}
    )
    policy.memory = store
    text = policy.messages(batch([p]), p, allowed)[1]["content"]
    assert "Previous evening" in text and "21.0°C" in text
    policy.memory_enabled = False
    p.indoor_temperature_C = 18
    other = policy.messages(batch([p]), p, allowed)[1]["content"]
    assert text.split("Current situation")[0] == other.split("Current situation")[0]
    assert "Previous evening" not in other and "18:15" not in other
    policy.prefixes["p0"] = "x " * 9000
    with pytest.raises(ValueError, match="3840"):
        policy.messages(batch([p]), p, allowed)


def test_provider_wire_profiles_and_explicit_gate(tmp_path):
    budget = LiveBudget(LiveBudgetConfig(state_path=str(tmp_path / "shard.json")))
    live = {"authorized": True, "budget": budget, "metrics": LLMMetrics()}
    cfg = {"mode": "endpoint", "profile": "qwen4_caas"}
    with pytest.raises(ValueError, match="authorization"):
        ProviderFactory.create(cfg, None)
    for update in (
        {"temperature": 0.7},
        {"temperature": False},
        {"temperature": "0.3"},
        {"model": HOSTED.model},
        {"base_url": "http://example.invalid"},
        {"api_key_env": "UNSET_TEST_ONLY"},
        {"max_tokens": 512},
    ):
        with pytest.raises(ValueError):
            ProviderFactory.create(dict(cfg, **update), live)
    client = ProviderFactory.create(cfg, live)
    assert client.config.base_url == LOOPBACK.base_url and client.config.api_key_env is None
    assert client.config.debug_payload_dir is None and not client._http.trust_env
    asyncio.run(client.aclose())

    class RateLimit(RuntimeError):
        status_code = 429

    exc = RateLimit("Try again in 2.5 seconds")
    assert retry_after_seconds(exc) == 2.5


@pytest.mark.anyio
async def test_decoding_profiles_on_the_wire(tmp_path, monkeypatch):
    from urban_energy.behavior.llm import client as client_module
    from urban_energy.simulation.runner import _make_live_as1_llm

    budget = LiveBudget(LiveBudgetConfig(state_path=str(tmp_path / "budget.json")))
    live = {
        "authorized": True,
        "metrics": budget,
        "budget": budget,
        "api_call_profile": "original",
        "smoke_overrides": {
            "omit_null_optionals": True,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        },
    }
    cfg = {"mode": "endpoint", "model": "mock", "base_url": "https://mock.invalid/v1"}
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return response(HOLD)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        monkeypatch.setattr(client_module, "LLMClient", lambda c: LLMClient(c, http_client=http))
        dialog = [{"role": "user", "content": "test"}]
        for profile in ("original", "llm-abm-smoke"):
            adapter = _make_live_as1_llm(cfg, dict(live, api_call_profile=profile), "test")
            await adapter.atext_request(dialog, temperature=0.85, max_tokens=43, top_p=0.9)
            body = sent[-1]
            assert (body["temperature"], body["max_tokens"], body["top_p"]) == (0.85, 43, 0.9)
            if profile == "original":
                assert "chat_template_kwargs" not in body
                assert body["presence_penalty"] is None
            else:
                assert body["chat_template_kwargs"] == {"enable_thinking": False}
                assert "presence_penalty" not in body
        client = ProviderFactory.create(dict(cfg, temperature=0.3), live)
        policy = DecisionOnlyResidentPolicy(client)
        await policy.decide(batch([person()]))
        assert sent[-1]["temperature"] == 0.3
        assert sent[-1]["max_tokens"] == 256 and sent[-1]["seed"] == 0
        assert sent[-1]["chat_template_kwargs"] == {"enable_thinking": False}
        assert None not in sent[-1].values()
        with pytest.raises(ValueError, match="temperature"):
            DecisionOnlyResidentPolicy(client, temperature=0.7)
        with pytest.raises(ValueError, match="temperature"):
            DecisionOnlyResidentPolicy(client, temperature=0).restore(policy.snapshot())


def test_exclusive_shard_budget(tmp_path):
    cfg = LiveBudgetConfig(state_path=str(tmp_path / "quota.json"), max_attempts=3)
    first = LiveBudget(cfg, exclusive=True)
    try:
        first.gate(1, 10, 256)
        with pytest.raises(ValueError, match="Another live shard"):
            LiveBudget(cfg, exclusive=True)
    finally:
        first.close()
    resumed = LiveBudget(cfg, exclusive=True)
    try:
        assert resumed.snapshot()["attempts"] == 1
        assert resumed.snapshot()["attempt_ledger"][0]["status"] == "crashed_in_flight"
    finally:
        resumed.close()


def test_vendor_free_modes_and_replay_imports():
    import os
    import subprocess
    import sys

    code = """
from urban_energy.behavior.llm.decision_only import DecisionOnlyResidentPolicy
from urban_energy.replay.decision_policy import DecisionReplayPolicy
from urban_energy.simulation.runner import make_policy
import sys
assert not {'qdrant_client','fastembed','agentsociety','ray'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-B", "-c", code], check=True, env=dict(os.environ, PYTHONPATH="src"))


def test_rejection_in_outcome_list_survives_protocol_confirmation():
    from urban_energy.contracts import ActionOutcome, Decision

    p = person()
    p.dr_event = None
    policy = DecisionOnlyResidentPolicy(Mock(spec=LLMClient))

    def outcome(action, status):
        submitted = Decision.model_validate(
            {
                "request_id": action,
                "person_id": p.person_id,
                "household_id": p.household_id,
                "action_type": action,
                "decision_status": "ready",
                "policy_kind": "llm",
            }
        )
        return ActionOutcome.model_validate(
            {"request_id": action, "requested_action": submitted, "status": status}
        )

    p.previous_action_outcomes = [
        outcome("request_local_setpoint", "rejected"),
        outcome("accept_dr", "accepted"),
    ]
    p.previous_action_outcome = p.previous_action_outcomes[-1]
    assert policy.advance(batch([p])).reason_codes == {"p0": ["control"]}
    assert policy.advance(batch([p], 300)).reason_codes == {"p0": ["control"]}


@pytest.mark.parametrize("mode", ["P1_MODE_M", "P1_MODE_F"])
@pytest.mark.anyio
async def test_distinct_interrupts_inside_discomfort_cooldown(mode):
    from urban_energy.contracts import ActionOutcome

    p = person()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response(HOLD))) as http:
        policy = DecisionOnlyResidentPolicy(client_for(http, LLMMetrics()), mode=mode)
        first = batch([p])
        assert policy.advance(first).reason_codes == {"p0": ["offer"]}
        decision = (await policy.decide(first)).decisions[0]
        p.comfort_state.continuous_discomfort_s = 2000
        for tick, status in enumerate(("rejected", "clipped"), start=1):
            p.previous_action_outcome = ActionOutcome.model_validate(
                {"request_id": decision.request_id, "requested_action": decision, "status": status}
            )
            obs = batch([p], tick * 300)
            assert policy.advance(obs).reason_codes == {"p0": ["control"]}
            assert policy.advance(obs).reason_codes == {"p0": ["control"]}
            decision = (await policy.decide(obs)).decisions[0]
            assert not policy.advance(obs).due_person_ids
        for tick in (3, 4):
            wet = SimEvent(
                event_id=f"cycle-{tick}",
                person_id=p.person_id,
                effective_sim_s=tick * 300,
                event_type="wet_job_conflict",
            )
            obs = batch([p], tick * 300, [wet, wet])
            assert policy.advance(obs).reason_codes == {"p0": ["wet_job_conflict"]}
            assert policy.advance(obs).reason_codes == {"p0": ["wet_job_conflict"]}
            await policy.decide(obs)
            snapshot = policy.snapshot()
            policy.reset([], {})
            policy.restore(snapshot)
            assert not policy.advance(obs).due_person_ids
        assert policy.advance(batch([p], 4800)).reason_codes == {"p0": ["discomfort"]}


def test_first_prompt_during_lock_describes_the_usual_dwelling():
    policy = DecisionOnlyResidentPolicy(Mock(spec=LLMClient))
    p = person()
    policy.usual_local_controls = {p.person_id: True}
    locked = p.model_copy(update={"control_permissions": [A.HOLD], "local_heating_authority": False})
    during = policy.messages(batch([locked]), locked, feasible_actions(locked))[1]["content"]
    after = policy.messages(batch([p], 7200), p, feasible_actions(p))[1]["content"]
    assert "You can adjust the room heating target." in during
    assert during.split("Current situation")[0] == after.split("Current situation")[0]
    assert json.loads(during.split("Permitted actions\n")[1]) == {"hold": "reason"}


def test_guard_trims_memory_before_resident_facts(tmp_path, monkeypatch):
    from urban_energy.behavior.llm import decision_only

    p = person()
    policy = DecisionOnlyResidentPolicy(Mock(spec=LLMClient), biographies={"p0": "Untouched resident."})
    policy.memory = EpisodeMemoryStore(tmp_path / "episodes.jsonl")
    policy.memory.latest["p0"] = Episode(
        evening=date(2025, 1, 15),
        person_id="p0",
        household_id="h0",
        min_temp_C=18.5,
        min_temp_time="18:15",
    )
    sizes = []

    def estimate(messages, *parts):
        sizes.append(len(messages[1]["content"]))
        return 4000 if "Previous evening" in messages[1]["content"] else 3800

    monkeypatch.setattr(decision_only, "_estimate_input_tokens", estimate)
    messages = policy.messages(batch([p]), p, feasible_actions(p))
    assert len(sizes) == 2 and sizes[1] < sizes[0]
    assert "Untouched resident." in messages[1]["content"]
    assert "Previous evening" not in messages[1]["content"]


@pytest.mark.anyio
@pytest.mark.parametrize("words", [520, 1370])
async def test_offline_context_retains_memory_and_reserves_full_schema(tmp_path, monkeypatch, words):
    from urban_energy.behavior.llm import client as client_module

    monkeypatch.setattr(client_module, "_TIKTOKEN_ENC", None)
    attempts = 32 * 192 * 3
    budget = LiveBudget(LiveBudgetConfig(max_attempts=attempts, max_input_tokens=attempts * 3840))
    stats = LLMMetrics()
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return response(ACCEPT)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = client_for(http, stats)
        client.config.max_input_tokens = 3840
        client.config.attempt_gate = budget.gate
        client.config.attempt_settle = budget.settle_attempt
        p = person()
        policy = DecisionOnlyResidentPolicy(client, biographies={"p0": "room " * words})
        policy.memory = EpisodeMemoryStore(tmp_path / "episodes.jsonl")
        policy.memory.latest["p0"] = Episode(
            evening=date(2025, 1, 15),
            person_id="p0",
            household_id="h0",
            min_temp_C=18.5,
            min_temp_time="18:15",
        )
        decision = (await policy.decide(batch([p]))).decisions[0]
        assert decision.action_type == A.ACCEPT_DR and decision.reason_code == "strict"
        body = sent[0]
        messages = body["messages"]
        assert "Previous evening\n" in messages[1]["content"]
        assert client_module._estimate_context_tokens(messages) <= 3840
        assert client_module._estimate_input_tokens(messages) > 3840
        fmt = decision_response_format(p, feasible_actions(p))
        assert body["response_format"] == fmt
        estimate = client_module._estimate_input_tokens(
            messages, fmt, None, {"chat_template_kwargs": {"enable_thinking": False}}
        )
        if words == 1370:
            # Counting the sampler grammar as prompt text would spill past the limit.
            assert client_module._estimate_context_tokens(messages, [fmt]) > 3840
        assert stats.records[0].estimator == "utf8_bytes"
        assert stats.records[0].input_tokens_est == estimate
        assert budget.snapshot()["attempt_ledger"][0]["est_input_tokens"] == estimate
        assert 32 * estimate < budget.config.max_input_tokens
        with pytest.raises(ValueError, match="3840"):
            await client.complete([{"role": "user", "content": "x " * 9000}])
        assert len(sent) == budget.summary()["attempts"] == 1


def test_context_estimate_counts_unicode_bytes_and_uses_local_tokenizer(monkeypatch):
    from urban_energy.behavior.llm import client as client_module

    messages = [{"role": "user", "content": "°温度"}]
    monkeypatch.setattr(client_module, "_TIKTOKEN_ENC", None)
    ascii_only = [{"role": "user", "content": ""}]
    assert (
        client_module._estimate_context_tokens(messages)
        - client_module._estimate_context_tokens(ascii_only)
    ) == len("°温度".encode())
    encoder = Mock()
    encoder.encode.return_value = list(range(12))
    monkeypatch.setattr(client_module, "_TIKTOKEN_ENC", encoder)
    assert client_module._estimate_context_tokens(messages) == 15 + 4 + 64
    encoder.encode.assert_called_once()
