"""AS1 shared-DR bookkeeping: three-phase responded_dr + event binding.

AS1 shares ``_consume_decision_triggers`` / the due-reason gate with
LLMResidentPolicy; the runtime-specific surfaces exercised here are the
``pending_control_request`` -> Decision bridge binding (dr_event_id) and
``ingest_feedback`` settling pending protocol marks.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip(
    "agentsociety", reason="vendor agentsociety package not installed"
)

from urban_energy.behavior.llm import as1_runtime  # noqa: E402
from urban_energy.behavior.llm.as1_bridge import (  # noqa: E402
    pending_request_to_decision,
)
from urban_energy.behavior.llm.policy import (  # noqa: E402
    ComfortPolicyConfig,
    _PersonState,
    _consume_decision_triggers,
)
from urban_energy.contracts import (  # noqa: E402
    CONTRACT_VERSION,
    ActionOutcome,
    ActionType,
    Decision,
    DecisionStatus,
    DRSpec,
    FeedbackBatch,
    OutcomeStatus,
    PolicyKind,
)

from .test_policy import RUN, make_obs, make_person  # noqa: E402


class _FakeStatus:
    def __init__(self, data=None):
        self._data = dict(data or {})

    async def get(self, key, default_value=None):
        if key in self._data:
            return self._data[key]
        if default_value is None:
            raise KeyError(key)
        return default_value

    async def update(self, key, value):
        self._data[key] = value


def _outcome(
    decision: Decision, status: OutcomeStatus, *, tick: int = 1
) -> FeedbackBatch:
    return FeedbackBatch(
        schema_version=CONTRACT_VERSION,
        run_id=RUN,
        tick_id=tick,
        elapsed_s=tick * 300,
        snapshot_id=f"{RUN}:{tick}",
        action_outcomes=[
            ActionOutcome(
                request_id=decision.request_id,
                status=status,
                reason_code="registered",
                requested_action=decision,
            )
        ],
    )


def _protocol_decision(
    action: ActionType, event_id: str | None, request_id: str = "req-1"
) -> Decision:
    return Decision(
        request_id=request_id,
        person_id="p1",
        household_id="h1",
        action_type=action,
        dr_event_id=event_id,
        policy_kind=PolicyKind.LLM,
        decision_status=DecisionStatus.READY,
    )


def test_emit_marks_pending_intent():
    """The shared consume path AS1 decide() calls marks the event as
    '<action>:pending' — intent, never a confirmation."""
    st = _PersonState()
    person = make_person(dr_event=DRSpec(event_id="dr-1", status="offered"))
    obs = make_obs([person])
    _consume_decision_triggers(
        st, ActionType.ACCEPT_DR, person, obs, ComfortPolicyConfig())
    assert st.responded_dr == {"dr-1": "accept_dr:pending"}


def test_bridge_binds_protocol_decision_to_published_event():
    """pending_control_request -> Decision carries dr_event_id from the
    published obs event; the agent's own field is only a fallback."""
    person = make_person(
        dr_event=DRSpec(event_id="dr-1", status="offered"))
    obs = make_obs([person])
    req = {"action_type": "accept_dr", "request_id": "req-br"}
    decision = as1_runtime._bind_dr_event_id(
        pending_request_to_decision(req, obs=obs, person=person),
        req, person)
    assert decision.action_type == ActionType.ACCEPT_DR
    assert decision.dr_event_id == "dr-1"

    # obs event wins over an agent-supplied field
    req2 = {"action_type": "withdraw_dr", "request_id": "req-br2",
            "dr_event_id": "dr-other"}
    decision2 = as1_runtime._bind_dr_event_id(
        pending_request_to_decision(req2, obs=obs, person=person),
        req2, person)
    assert decision2.dr_event_id == "dr-1"

    # fallback: no published event -> the agent's own field binds
    person_no_dr = make_person()
    obs_no_dr = make_obs([person_no_dr])
    req3 = {"action_type": "withdraw_dr", "request_id": "req-br3",
            "dr_event_id": "dr-9"}
    decision3 = as1_runtime._bind_dr_event_id(
        pending_request_to_decision(req3, obs=obs_no_dr, person=person_no_dr),
        req3, person_no_dr)
    assert decision3.dr_event_id == "dr-9"

    # non-protocol decisions are untouched
    req4 = {"action_type": "hold", "request_id": "req-br4"}
    decision4 = as1_runtime._bind_dr_event_id(
        pending_request_to_decision(req4, obs=obs, person=person),
        req4, person)
    assert decision4.dr_event_id is None


def test_ingest_feedback_settles_pending_marks():
    """Protocol outcomes confirm/reject pending marks exactly like the
    LLM policy — bound by requested_action.dr_event_id with the pending
    mark as fallback."""
    policy = as1_runtime.AS1ResidentPolicy()
    try:
        status = _FakeStatus()
        policy._agents["p1"] = SimpleNamespace(
            memory=SimpleNamespace(status=status))
        st = policy._persons.setdefault("p1", _PersonState())

        st.responded_dr["dr-1"] = "accept_dr:pending"
        policy.ingest_feedback(_outcome(
            _protocol_decision(ActionType.ACCEPT_DR, "dr-1"),
            OutcomeStatus.ACCEPTED))
        assert st.responded_dr["dr-1"] == "accept_dr"

        st.responded_dr["dr-2"] = "accept_dr:pending"
        policy.ingest_feedback(_outcome(
            _protocol_decision(ActionType.ACCEPT_DR, "dr-2",
                               request_id="req-2"),
            OutcomeStatus.REJECTED, tick=2))
        assert st.responded_dr["dr-2"] == "accept_dr:rejected"

        # DUPLICATE: idempotent replay leaves the pending mark untouched
        st.responded_dr["dr-3"] = "withdraw_dr:pending"
        policy.ingest_feedback(_outcome(
            _protocol_decision(ActionType.WITHDRAW_DR, "dr-3",
                               request_id="req-3"),
            OutcomeStatus.DUPLICATE, tick=3))
        assert st.responded_dr["dr-3"] == "withdraw_dr:pending"

        # fallback: no dr_event_id on the outcome's action -> settle the
        # pending mark for the same action value
        st.responded_dr["dr-4"] = "decline_dr:pending"
        policy.ingest_feedback(_outcome(
            _protocol_decision(ActionType.DECLINE_DR, None,
                               request_id="req-4"),
            OutcomeStatus.REJECTED, tick=4))
        assert st.responded_dr["dr-4"] == "decline_dr:rejected"
    finally:
        policy.close()


def test_snapshot_roundtrip_preserves_pending_and_rejected():
    policy = as1_runtime.AS1ResidentPolicy()
    try:
        st = policy._persons.setdefault("p1", _PersonState())
        st.responded_dr["dr-1"] = "accept_dr"
        st.responded_dr["dr-2"] = "accept_dr:pending"
        st.responded_dr["dr-3"] = "accept_dr:rejected"
        snap = policy.snapshot()

        fresh = as1_runtime.AS1ResidentPolicy()
        try:
            fresh.restore(snap)
            assert fresh._persons["p1"].responded_dr == {
                "dr-1": "accept_dr",
                "dr-2": "accept_dr:pending",
                "dr-3": "accept_dr:rejected",
            }
        finally:
            fresh.close()
    finally:
        policy.close()
