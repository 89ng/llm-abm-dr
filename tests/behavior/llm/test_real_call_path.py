"""D15-4: real call-path verification — fully offline, no paid API.

1. Two residents with DIFFERENT biographies under the SAME temperature
   observation: the actual request bodies captured at the mock transport
   each contain that resident's own original background_story fragment
   (and not the other's).
2. AS1 chain evidence: the bridge status keys exist as vendor
   EnergyAgent StatusAttributes; the coordinator->checkpoint->pending
   request->contract Decision link works end-to-end on stubs.
"""
from __future__ import annotations

import inspect

import httpx
import pytest

from urban_energy.behavior.llm.as1_bridge import (
    STATUS_KEYS,
    observation_to_status_fields,
    pending_request_to_decision,
)
from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
)
from urban_energy.behavior.llm.persona import PersonaConfig
from urban_energy.behavior.llm.policy import (
    ComfortPolicyConfig,
    LLMResidentPolicy,
)
from urban_energy.contracts import ActionType, DecisionStatus

from .mock_openai import ScriptedEndpoint, chat_response, tool_call
from .test_policy import RUN, make_obs, make_person, release

BIO_ADA = (
    "Ada is a 40-year-old woman living in a two-room flat in Lausanne. "
    "She works full-time and keeps a regular schedule."
)
BIO_BRUNO = (
    "Bruno is a 61-year-old retired carpenter living alone in a farmhouse "
    "near Yverdon. He heats with wood and rises before dawn."
)

agentsociety_community = pytest.importorskip(
    "agentsociety_community",
    reason="vendor AS1 community package not installed",
)
from agentsociety_community.agents.citizens.cityagent.energyagent import (  # noqa: E402
    EnergyAgent,
)
from agentsociety_community.agents.citizens.cityagent.societyagent import (  # noqa: E402
    SocietyAgent,
)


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


def _endpoint():
    def handler(body, req):
        tc = tool_call(
            "report_resident_control",
            {"action_type": "hold", "reason": "stable"},
        )
        return chat_response(None, tool_calls=[tc])

    return ScriptedEndpoint(handler)


# ------------------------------------------------- two-resident prompt proof
@pytest.mark.anyio
async def test_two_residents_get_their_own_biographies():
    ep = _endpoint()
    client = LLMClient(
        LLMClientConfig(
            model="mock-model",
            base_url="http://mock.local/v1",
            retry=RetryPolicy(max_attempts=1),
        ),
        http_client=httpx.AsyncClient(transport=ep.transport()),
    )
    policy = LLMResidentPolicy(
        client,
        ComfortPolicyConfig(
            persona=PersonaConfig(
                texts={"p1": BIO_ADA, "p2": BIO_BRUNO},
                variant="original",
                on_missing="error",
            )
        ),
        run_id=RUN,
    )
    # consistency check passes for this population
    policy.reset({"persons": [{"person_id": "p1"}, {"person_id": "p2"}]}, None)
    try:
        # same temperature observation for both residents
        obs = make_obs(
            [
                make_person(person_id="p1"),
                make_person(person_id="p2"),
            ]
        )
        batch = await policy.decide(obs)
        assert len(batch.decisions) == 2
        assert len(ep.requests) == 2  # one real LLM request per resident

        prompts = {
            body["messages"][0]["content"].split("resident ")[1].split(" ")[0]:
                body["messages"][0]["content"]
            for body in ep.requests
        }
        assert set(prompts) == {"p1", "p2"}
        assert BIO_ADA in prompts["p1"]
        assert BIO_BRUNO not in prompts["p1"]
        assert BIO_BRUNO in prompts["p2"]
        assert BIO_ADA not in prompts["p2"]
        # same dynamic situation rendered for both
        assert "16.5" in prompts["p1"] and "16.5" in prompts["p2"]
    finally:
        await client.aclose()


# ------------------------------------------------------- AS1 chain evidence
def test_bridge_status_keys_exist_as_energy_agent_attributes():
    """Every status key the bridge writes is declared as an EnergyAgent
    MemoryAttribute — the memory slots the checkpoint reads really exist."""
    declared = {a.name for a in EnergyAgent.StatusAttributes}
    missing = set(STATUS_KEYS) - declared
    assert not missing, f"bridge writes undeclared status keys: {missing}"


def test_forward_orders_checkpoint_before_early_return():
    """Evidence that the comfort/DR hook runs before the activity
    'unfinished -> return' branch in the actual vendor code path."""
    src = inspect.getsource(SocietyAgent.forward)
    assert src.index("comfort_dr_checkpoint") < src.index(
        "check_and_update_step"
    )


@pytest.mark.anyio
async def test_checkpoint_hook_feeds_contract_decision():
    """Coordinator flags -> vendor checkpoint -> pending_control_request
    -> bridge -> contract Decision. All in-memory, no LLM."""
    from types import SimpleNamespace

    person = make_person()
    obs = make_obs([person])

    # 1) coordinator side: observation -> AS1 status fields
    fields = observation_to_status_fields(person)
    assert fields["thermal_sensation"] == "cold"  # 16.5C vs 19..25C band
    assert fields["discomfort_duration_s"] == 2400

    status = _FakeStatus(fields)
    status._data["comfort_trigger_flags"] = ["dr_arrived", "comfort_breach"]

    agent = SimpleNamespace(
        id=1,
        memory=SimpleNamespace(status=status),
        _comfort_decision_hook=None,
    )

    # 2) the injected decision hook (what the integrated runtime binds):
    #    reads comfort state, returns a pending request dict
    async def hook(a):
        st = a.memory.status
        assert await st.get("thermal_sensation") == "cold"
        return {
            "action_type": "request_local_setpoint",
            "requested_value": 21.0,
            "unit": "degC",
            "reason_code": "as1_comfort_decision",
        }

    agent._comfort_decision_hook = hook
    await SocietyAgent.comfort_dr_checkpoint(agent)

    request = status._data["pending_control_request"]
    assert request["action_type"] == "request_local_setpoint"
    assert status._data["comfort_trigger_flags"] == []
    assert status._data["comfort_decision_due"] is False

    # 3) bridge validates the pending request into a contract Decision
    decision = pending_request_to_decision(request, obs=obs, person=person)
    assert decision.action_type == ActionType.REQUEST_LOCAL_SETPOINT
    assert decision.requested_value == 21.0
    assert decision.decision_status == DecisionStatus.READY
