"""Tests for LLMResidentPolicy (contract v0.1) — fully offline.

B06: a scripted API fixture feeding a cold environment + DR event produces a
request payload containing current comfort state, permissions and last
outcome, and yields a Decision the resolver can accept.

B05: a temperature event arriving mid-activity triggers a decision at the
allowed checkpoint instead of waiting for the (long) activity to end.
"""
from __future__ import annotations

import json

import httpx
import pytest

from urban_energy.behavior.llm.as1_bridge import (
    observation_to_status_fields,
    pending_request_to_decision,
)
from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
)
from urban_energy.behavior.llm.policy import (
    ComfortPolicyConfig,
    LLMResidentPolicy,
    PromptRenderError,
)
from urban_energy.contracts import (
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    ComfortReference,
    ComfortState,
    Decision,
    DecisionStatus,
    DRSpec,
    FeedbackBatch,
    ObservationBatch,
    OutcomeStatus,
    PersonObservation,
    PolicyKind,
    SimEvent,
    ValidatedAction,
    AppliedAction,
)

from .mock_openai import (
    ScriptedEndpoint,
    chat_response,
    error_response,
    tool_call,
)

RUN = "test-run"


def make_person(**over) -> PersonObservation:
    base = dict(
        person_id="p1",
        household_id="h1",
        building_id="b1",
        current_activity="at_home_leisure",
        presence=True,
        indoor_temperature_C=16.5,
        comfort_reference=ComfortReference(
            low_C=19.0, high_C=25.0, source="survey"
        ),
        comfort_state=ComfortState(
            cold_excess_K=2.5,
            continuous_discomfort_s=2400,
            occupied_degree_hours=1.2,
        ),
        requested_setpoint_C=20.0,
        control_capabilities=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            ActionType.ACCEPT_DR,
            ActionType.DECLINE_DR,
            ActionType.WITHDRAW_DR,
        ],
        control_permissions=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            ActionType.ACCEPT_DR,
            ActionType.DECLINE_DR,
            ActionType.WITHDRAW_DR,
        ],
    )
    base.update(over)
    return PersonObservation(**base)


def make_obs(
    persons, *, tick=0, elapsed=0, events=None, snapshot="snap0"
) -> ObservationBatch:
    return ObservationBatch(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=tick,
        elapsed_s=elapsed,
        snapshot_id=snapshot,
        observation_delta_s=0 if tick == 0 else 300,
        events=events or [],
        persons=persons,
    )


def make_policy(
    handler, *, cfg: ComfortPolicyConfig | None = None
) -> tuple[LLMResidentPolicy, ScriptedEndpoint, LLMClient]:
    ep = ScriptedEndpoint(handler)
    client = LLMClient(
        LLMClientConfig(
            model="mock-model",
            base_url="http://mock.local/v1",
            retry=RetryPolicy(max_attempts=3),
        ),
        http_client=httpx.AsyncClient(transport=ep.transport()),
    )
    return (
        LLMResidentPolicy(client, cfg or ComfortPolicyConfig(), run_id=RUN),
        ep,
        client,
    )


async def release(client: LLMClient) -> None:
    """Close the client and the test-owned transport injected into it
    (whoever creates a transport closes it)."""
    await client.aclose()
    if not client._http.is_closed:
        await client._http.aclose()


# ------------------------------------------------------------------- B06
@pytest.mark.anyio
async def test_cold_plus_dr_emits_resolver_acceptable_decision():
    """Cold environment + DR event -> payload carries comfort/permissions/
    last outcome, output is a contract Decision limited to permitted actions."""
    tc = tool_call(
        "report_resident_control",
        {"action_type": "decline_dr", "reason": "Too cold, cannot reduce heating"},
    )
    ep_holder = {}

    def handler(body, req):
        ep_holder["body"] = body
        return chat_response(None, tool_calls=[tc])

    policy, ep, client = make_policy(handler)
    try:
        person = make_person(
            dr_event=DRSpec(
                event_id="dr-1", status="offered",
                start_s=3600, end_s=7200, offered_delta_K=-2.0,
                reward={"chf_per_kwh": 0.5},
            ),
            previous_action_outcome=None,
        )
        obs = make_obs([person])
        sched = policy.advance(obs)
        assert sched.due_person_ids == ["p1"]
        assert "dr_offered" in sched.reason_codes["p1"]

        batch = await policy.decide(obs)
        assert len(batch.decisions) == 1
        d = batch.decisions[0]
        assert d.action_type == ActionType.DECLINE_DR
        assert d.decision_status == DecisionStatus.READY
        assert d.request_id == f"{RUN}:p1:snap0"

        # request payload assertions (B06): comfort, permissions, last outcome
        sent = ep_holder["body"]
        assert sent["tool_choice"]["function"]["name"] == "report_resident_control"
        enum = sent["tools"][0]["function"]["parameters"]["properties"][
            "action_type"
        ]["enum"]
        assert set(enum) <= {
            a.value for a in person.control_permissions
        } | {"hold"}
        prompt_text = sent["messages"][0]["content"]
        assert "16.5" in prompt_text  # indoor temperature
        assert "19.0" in prompt_text and "25.0" in prompt_text  # comfort band
        assert "2400" in prompt_text  # discomfort duration
        assert "request_local_setpoint" in prompt_text  # permissions
        assert "dr-1" in prompt_text  # DR event id present
        assert "none yet" in prompt_text  # last outcome slot rendered
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_rejected_outcome_is_reflected_in_next_prompt():
    tc = tool_call(
        "report_resident_control",
        {"action_type": "hold", "reason": "previous request was rejected"},
    )
    ep_holder = {}

    def handler(body, req):
        ep_holder["body"] = body
        return chat_response(None, tool_calls=[tc])

    policy, ep, client = make_policy(handler)
    try:
        rejected = ActionOutcome(
            request_id="req-old",
            status=OutcomeStatus.REJECTED,
            reason_code="no_permission",
            requested_action=None,  # pydantic will need it -> use minimal
        )
    except Exception:
        rejected = None
    # build a proper rejected outcome
    from urban_energy.contracts import Decision, DecisionStatus as DS, PolicyKind

    dec = Decision(
        request_id="req-old", person_id="p1", household_id="h1",
        action_type=ActionType.REQUEST_LOCAL_SETPOINT, requested_value=22.0,
        unit="degC", policy_kind=PolicyKind.LLM, decision_status=DS.READY,
    )
    rejected = ActionOutcome(
        request_id="req-old", status=OutcomeStatus.REJECTED,
        reason_code="no_permission", requested_action=dec,
    )
    person = make_person(
        comfort_state=ComfortState(continuous_discomfort_s=0),
        previous_action_outcome=rejected,
    )
    obs = make_obs([person])
    sched = policy.advance(obs)
    assert "action_rejected" in sched.reason_codes.get("p1", [])
    try:
        batch = await policy.decide(obs)
        assert batch.decisions[0].action_type == ActionType.HOLD
        prompt_text = ep_holder["body"]["messages"][0]["content"]
        assert "rejected" in prompt_text and "no_permission" in prompt_text
    finally:
        await client.aclose()


# ------------------------------------------------------------------- B05
@pytest.mark.anyio
async def test_mid_activity_temperature_event_triggers_at_checkpoint():
    """During a long activity (sleep), an inserted temperature event makes the
    person due at the next decision checkpoint — not when the activity ends."""
    tc = tool_call(
        "report_resident_control",
        {"action_type": "request_local_setpoint", "setpoint_C": 21.0,
         "reason": "It got too cold while sleeping"},
    )
    handler = lambda b, r: chat_response(None, tool_calls=[tc])
    policy, _, client = make_policy(handler)
    try:
        # checkpoint t: sleeping, comfortable -> not due
        sleeping = make_person(
            current_activity="sleep",
            comfort_state=ComfortState(continuous_discomfort_s=0),
        )
        sched = policy.advance(make_obs([sleeping], tick=0, snapshot="s0"))
        assert sched.due_person_ids == []

        # checkpoint t+300s: still sleeping, but a comfort_breach event
        # arrived mid-activity -> due at THIS checkpoint
        obs2 = make_obs(
            [sleeping],
            tick=1,
            elapsed=300,
            snapshot="s1",
            events=[
                SimEvent(
                    event_id="ev-1", event_type="comfort_breach",
                    effective_sim_s=280, person_id="p1",
                )
            ],
        )
        sched2 = policy.advance(obs2)
        assert sched2.due_person_ids == ["p1"]
        assert "event:comfort_breach" in sched2.reason_codes["p1"]
        batch = await policy.decide(obs2)
        d = batch.decisions[0]
        assert d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
        assert d.requested_value == 21.0 and d.unit == "degC"
        assert d.decision_status == DecisionStatus.READY
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_discomfort_threshold_and_cooldown():
    """Sustained discomfort triggers once; cooldown suppresses repeats."""
    tc = tool_call(
        "report_resident_control",
        {"action_type": "hold", "reason": "waiting"},
    )
    ep = ScriptedEndpoint(lambda b, r: chat_response(None, tool_calls=[tc]))
    cfg = ComfortPolicyConfig(
        discomfort_trigger_s=1800, decision_cooldown_s=900
    )
    policy, _, client = make_policy(
        lambda b, r: chat_response(None, tool_calls=[tc]), cfg=cfg
    )
    try:
        p = make_person(
            comfort_state=ComfortState(continuous_discomfort_s=1900)
        )
        sched = policy.advance(make_obs([p], snapshot="s0"))
        assert "discomfort" in sched.reason_codes.get("p1", [])
        await policy.decide(make_obs([p], snapshot="s0"))

        # next checkpoint 300s later: still uncomfortable but inside cooldown
        obs2 = make_obs([p], tick=1, elapsed=300, snapshot="s1")
        sched2 = policy.advance(obs2)
        assert "discomfort" not in sched2.reason_codes.get("p1", [])
        assert sched2.next_due_s == 900  # cooldown ends at 900

        # after cooldown elapses -> due again
        obs3 = make_obs([p], tick=3, elapsed=900, snapshot="s3")
        sched3 = policy.advance(obs3)
        assert "discomfort" in sched3.reason_codes.get("p1", [])
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_absent_person_skips_comfort_but_not_dr():
    """Comfort triggers require presence; DR offers still arrive."""
    away = make_person(
        presence=False,
        current_activity="at_work",
        comfort_state=ComfortState(continuous_discomfort_s=99999),
        dr_event=DRSpec(event_id="dr-9", status="offered"),
    )
    ep = ScriptedEndpoint()
    policy, _, client = make_policy(lambda b, r: chat_response())
    try:
        sched = policy.advance(make_obs([away]))
        reasons = sched.reason_codes.get("p1", [])
        assert "discomfort" not in reasons
        assert "dr_offered" in reasons
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_strict_render_missing_field_fails():
    """Missing required fields raise PromptRenderError — no silent rendering."""
    person = make_person(presence=None)  # contract allows None; policy requires it
    policy, _, client = make_policy(lambda b, r: chat_response())
    try:
        obs = make_obs([person])
        with pytest.raises(PromptRenderError):
            await policy.decide(obs)
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_llm_failure_yields_deferred_hold_not_crash():
    ep = ScriptedEndpoint(
        lambda b, r: httpx.Response(503, json={"error": {"message": "down"}})
    )
    policy, _, client = make_policy(ep)
    try:
        person = make_person(
            dr_event=DRSpec(event_id="dr-1", status="offered")
        )
        batch = await policy.decide(make_obs([person]))
        d = batch.decisions[0]
        assert d.decision_status == DecisionStatus.DEFERRED
        assert d.action_type == ActionType.HOLD
        assert d.reason_code.startswith("llm_error")
    finally:
        await client.aclose()


def test_snapshot_restore_roundtrip():
    policy = LLMResidentPolicy(
        LLMClient(
            LLMClientConfig(model="m", base_url="http://x/v1"),
            http_client=httpx.AsyncClient(),
        )
    )
    st = policy._state("p1")
    st.last_decision_elapsed_s = 300
    st.responded_dr["dr-1"] = "decline_dr"
    st.responded_dr["dr-2"] = "accept_dr:pending"
    st.responded_dr["dr-3"] = "accept_dr:rejected"
    st.seen_events.add("s0:event:x")
    snap = policy.snapshot()
    policy2 = LLMResidentPolicy(
        LLMClient(
            LLMClientConfig(model="m", base_url="http://x/v1"),
            http_client=httpx.AsyncClient(),
        )
    )
    policy2.restore(snap)
    st2 = policy2._state("p1")
    assert st2.last_decision_elapsed_s == 300
    assert st2.responded_dr == {
        "dr-1": "decline_dr",
        "dr-2": "accept_dr:pending",
        "dr-3": "accept_dr:rejected",
    }
    assert st2.seen_events == {"s0:event:x"}


# ------------------------------------------------------------------ bridge
def test_observation_to_status_fields_maps_comfort():
    person = make_person(
        dr_event=DRSpec(event_id="dr-1", status="offered")
    )
    fields = observation_to_status_fields(person)
    assert fields["thermal_sensation"] == "cold"  # cold_excess_K > 0
    assert fields["discomfort_duration_s"] == 2400
    assert fields["comfort_low_C"] == 19.0
    assert fields["presence"] is True
    assert fields["dr_event"]["event_id"] == "dr-1"
    assert fields["indoor_temperature_C"] == 16.5


def test_pending_request_to_decision_validates_permissions():
    obs = make_obs([make_person()])
    person = obs.persons[0]
    req = {
        "action_type": "request_local_setpoint",
        "requested_value": 21.5,
        "unit": "degC",
        "reason_code": "cold",
    }
    d = pending_request_to_decision(req, obs=obs, person=person)
    assert d.action_type == ActionType.REQUEST_LOCAL_SETPOINT
    assert d.requested_value == 21.5

    with pytest.raises(ValueError):
        pending_request_to_decision(
            {"action_type": "set_room_temperature"}, obs=obs, person=person
        )
    with pytest.raises(ValueError):
        pending_request_to_decision(
            {"action_type": "request_wcc_offset", "requested_value": -2},
            obs=obs, person=person,
        )  # not in this person's permissions


# ----------------------------------------------------- audit fixes A-1/A-2
def make_failing_policy(handler, *, cfg=None, **client_kw):
    """Policy over a mock endpoint with single-attempt retries (fast)."""
    ep = ScriptedEndpoint(handler)
    client = LLMClient(
        LLMClientConfig(
            model="mock-model",
            base_url="http://mock.local/v1",
            retry=RetryPolicy(max_attempts=1),
            **client_kw,
        ),
        http_client=httpx.AsyncClient(transport=ep.transport()),
    )
    policy = LLMResidentPolicy(
        client, cfg or ComfortPolicyConfig(), run_id=RUN
    )
    return policy, ep, client


@pytest.mark.anyio
async def test_permit_wait_deadline_yields_deterministic_deferred():
    """A-1: the request deadline bounds the permit wait — a call that
    cannot get a permit inside it becomes a DEFERRED decision with the
    deterministic reason_code 'deadline_permit_wait'."""
    policy, ep, client = make_failing_policy(
        lambda b, r: chat_response(),
        cfg=ComfortPolicyConfig(deadline_s=0.05, retry_backoff_s=60),
        max_in_flight=1,
    )
    try:
        await client._group_limiter.acquire()  # hold the only permit
        person = make_person(
            dr_event=DRSpec(event_id="dr-1", status="offered")
        )
        obs = make_obs([person])
        batch = await policy.decide(obs)
        d = batch.decisions[0]
        assert d.decision_status == DecisionStatus.DEFERRED
        assert d.action_type == ActionType.HOLD
        assert d.reason_code == "deadline_permit_wait"
        assert not ep.requests  # never reached the provider
        # A-2 also holds on this path: trigger pending, no cooldown
        st = policy._state("p1")
        assert st.last_decision_elapsed_s is None
        assert "dr-1" not in st.responded_dr
        sched = policy.advance(
            make_obs([person], tick=1, elapsed=60, snapshot="s1")
        )
        assert sched.due_person_ids == ["p1"]
        assert "dr_offered" in sched.reason_codes["p1"]
    finally:
        await client._group_limiter.release()
        await release(client)


@pytest.mark.anyio
async def test_failed_call_keeps_triggers_pending_and_no_cooldown():
    """A-2: a failed LLM call consumes nothing — the one-shot event stays
    pending and the decision cooldown does NOT start; only the short
    retry_backoff_s gates the retry, after which success consumes."""
    calls = {"n": 0}

    def handler(body, req):
        calls["n"] += 1
        if calls["n"] == 1:
            return error_response(503, "down")
        tc = tool_call(
            "report_resident_control",
            {"action_type": "hold", "reason": "ok now"},
        )
        return chat_response(None, tool_calls=[tc])

    policy, ep, client = make_failing_policy(
        handler,
        cfg=ComfortPolicyConfig(retry_backoff_s=60, decision_cooldown_s=900),
    )
    try:
        person = make_person()  # discomfort trigger present (2400s >= 1800s)
        ev = SimEvent(
            event_id="ev-9", event_type="comfort_breach",
            effective_sim_s=0, person_id="p1",
        )
        batch = await policy.decide(make_obs([person], events=[ev]))
        d = batch.decisions[0]
        assert d.decision_status == DecisionStatus.DEFERRED
        assert d.reason_code.startswith("llm_error")
        st = policy._state("p1")
        assert st.last_decision_elapsed_s is None  # cooldown NOT started
        assert "ev-9" not in st.seen_events  # one-shot still pending
        assert st.retry_not_before_elapsed_s == 60

        # inside the retry backoff: suppressed, but wake-up is scheduled
        s1 = policy.advance(
            make_obs([person], events=[ev], tick=1, elapsed=30,
                     snapshot="s1")
        )
        assert s1.due_person_ids == []
        assert s1.next_due_s == 60

        # after the backoff the SAME triggers fire again (discomfort was
        # never cooldown-suppressed and the event was never consumed)
        obs2 = make_obs([person], events=[ev], tick=2, elapsed=60,
                        snapshot="s2")
        s2 = policy.advance(obs2)
        assert s2.due_person_ids == ["p1"]
        assert "event:comfort_breach" in s2.reason_codes["p1"]
        assert "discomfort" in s2.reason_codes["p1"]
        batch2 = await policy.decide(obs2)
        assert batch2.decisions[0].decision_status == DecisionStatus.READY
        assert st.last_decision_elapsed_s == 60  # cooldown starts now
        assert "ev-9" in st.seen_events  # consumed by the produced decision

        # the consumed one-shot does not re-trigger; cooldown suppresses
        s3 = policy.advance(
            make_obs([person], events=[ev], tick=3, elapsed=120,
                     snapshot="s3")
        )
        assert s3.due_person_ids == []
        assert calls["n"] == 2  # exactly one retry hit the endpoint
    finally:
        await release(client)


@pytest.mark.anyio
async def test_failed_call_keeps_dr_offer_pending_for_retry():
    """A-2 (DR one-shot): failure does not mark responded_dr — the offer
    is re-presented after the retry backoff and consumed exactly once."""
    calls = {"n": 0}

    def handler(body, req):
        calls["n"] += 1
        if calls["n"] == 1:
            return error_response(503, "down")
        tc = tool_call(
            "report_resident_control",
            {"action_type": "accept_dr", "reason": "fine"},
        )
        return chat_response(None, tool_calls=[tc])

    policy, ep, client = make_failing_policy(
        handler, cfg=ComfortPolicyConfig(retry_backoff_s=30)
    )
    try:
        person = make_person(
            dr_event=DRSpec(
                event_id="dr-7", status="offered", start_s=0, end_s=3600
            )
        )
        b0 = await policy.decide(make_obs([person]))
        assert b0.decisions[0].decision_status == DecisionStatus.DEFERRED
        assert policy._state("p1").responded_dr == {}

        obs2 = make_obs([person], tick=2, elapsed=30, snapshot="s2")
        s2 = policy.advance(obs2)
        assert "dr_offered" in s2.reason_codes["p1"]
        b1 = await policy.decide(obs2)
        assert b1.decisions[0].decision_status == DecisionStatus.READY
        assert b1.decisions[0].action_type == ActionType.ACCEPT_DR
        # emit-time mark is a pending intent — the protocol outcome has
        # not settled it yet
        assert policy._state("p1").responded_dr == {"dr-7": "accept_dr:pending"}

        # consumed: the offer is not presented again
        s3 = policy.advance(
            make_obs([person], tick=3, elapsed=40, snapshot="s3")
        )
        assert "dr_offered" not in s3.reason_codes.get("p1", [])
    finally:
        await release(client)


def test_snapshot_restore_includes_retry_backoff_state():
    """The retry marker survives snapshot/restore (older snapshots
    without the field restore as None)."""
    policy = LLMResidentPolicy(
        LLMClient(
            LLMClientConfig(model="m", base_url="http://x/v1"),
            http_client=httpx.AsyncClient(),
        )
    )
    st = policy._state("p1")
    st.retry_not_before_elapsed_s = 60
    snap = policy.snapshot()
    policy2 = LLMResidentPolicy(
        LLMClient(
            LLMClientConfig(model="m", base_url="http://x/v1"),
            http_client=httpx.AsyncClient(),
        )
    )
    policy2.restore(snap)
    assert policy2._state("p1").retry_not_before_elapsed_s == 60
    # legacy snapshot without the field
    policy3 = LLMResidentPolicy(
        LLMClient(
            LLMClientConfig(model="m", base_url="http://x/v1"),
            http_client=httpx.AsyncClient(),
        )
    )
    policy3.restore(
        {"persons": {"p1": {"last_decision_elapsed_s": 300}}}
    )
    assert policy3._state("p1").retry_not_before_elapsed_s is None


# ------------------------------------------------------- shared DR contract
def _dr_feedback(
    outcome_status: OutcomeStatus, decision: Decision, *, elapsed: int = 300,
    tick: int = 1,
) -> FeedbackBatch:
    return FeedbackBatch(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=tick,
        elapsed_s=elapsed,
        snapshot_id=f"{RUN}:{tick}",
        action_outcomes=[
            ActionOutcome(
                request_id=decision.request_id,
                status=outcome_status,
                reason_code="registered",
                requested_action=decision,
            )
        ],
    )


@pytest.mark.anyio
async def test_dr_protocol_decision_binds_event_and_confirms_on_feedback():
    """Three-phase DR bookkeeping: emit marks '<action>:pending' and the
    Decision carries dr_event_id; the protocol ActionOutcome settles the
    mark — ACCEPTED confirms, REJECTED records ':rejected', DUPLICATE
    leaves it. Any non-empty mark suppresses the dr_offered gate."""
    tc = tool_call(
        "report_resident_control",
        {"action_type": "accept_dr", "reason": "fine"},
    )
    policy, ep, client = make_policy(
        lambda b, r: chat_response(None, tool_calls=[tc]))
    try:
        person = make_person(
            dr_event=DRSpec(event_id="dr-7", status="offered",
                            start_s=0, end_s=3600))
        batch = await policy.decide(make_obs([person]))
        d = batch.decisions[0]
        assert d.action_type == ActionType.ACCEPT_DR
        assert d.dr_event_id == "dr-7"
        st = policy._state("p1")
        assert st.responded_dr == {"dr-7": "accept_dr:pending"}

        # the pending mark alone suppresses a re-offer
        s1 = policy.advance(
            make_obs([person], tick=1, elapsed=60, snapshot="s1"))
        assert "dr_offered" not in s1.reason_codes.get("p1", [])

        # protocol confirmation settles the mark
        policy.ingest_feedback(_dr_feedback(OutcomeStatus.ACCEPTED, d))
        assert st.responded_dr["dr-7"] == "accept_dr"
    finally:
        await release(client)


@pytest.mark.anyio
async def test_rejected_dr_intent_stays_responded_not_reoffered():
    tc = tool_call(
        "report_resident_control",
        {"action_type": "accept_dr", "reason": "fine"},
    )
    policy, ep, client = make_policy(
        lambda b, r: chat_response(None, tool_calls=[tc]))
    try:
        person = make_person(
            dr_event=DRSpec(event_id="dr-7", status="offered"))
        batch = await policy.decide(make_obs([person]))
        d = batch.decisions[0]
        st = policy._state("p1")
        policy.ingest_feedback(_dr_feedback(OutcomeStatus.REJECTED, d))
        assert st.responded_dr["dr-7"] == "accept_dr:rejected"
        # rejected intents do not refire dr_offered — re-engagement is
        # via the action_rejected feedback path instead
        s = policy.advance(
            make_obs([person], tick=1, elapsed=60, snapshot="s1"))
        assert "dr_offered" not in s.reason_codes.get("p1", [])
    finally:
        await release(client)
