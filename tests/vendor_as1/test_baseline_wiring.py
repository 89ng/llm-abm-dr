"""Offline tests for the AS1 vendor baseline-wiring fixes (m1-baseline-fixes).

Covers the community EnergyAgent chain (the actual entry point), NOT the
parallel core copy:

- FormatPrompt strict_context: missing required ${context.<key>} fails loudly
  instead of silently rendering.
- GUIDANCE_SELECTION_PROMPT declares {is_workday}.
- SocietyAgent.forward ordering: comfort_dr_checkpoint runs before
  check_and_update_step's "activity unfinished -> return" branch.
- _should_reflect honors reflection_policy (legacy_every_tick default,
  event_only, periodic).
- comfort_dr_checkpoint consumes coordinator trigger flags, calls the
  injected decision hook, stores pending_control_request.
- before_forward wires absolute (cross-day) time into context.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from agentsociety.agent import FormatPrompt
from agentsociety_community.agents.citizens.cityagent.plan_block import (
    DETAILED_PLAN_PROMPT,
    GUIDANCE_SELECTION_PROMPT,
)
from agentsociety_community.agents.citizens.cityagent.societyagent import (
    SocietyAgent,
)


class _FakeStatus:
    """Minimal async memory.status stand-in honoring AS1 get semantics."""

    def __init__(self, data: dict | None = None):
        self._data = dict(data or {})

    async def get(self, key, default_value=None):
        if key in self._data:
            return self._data[key]
        if default_value is None:
            raise KeyError(key)
        return default_value

    async def update(self, key, value):
        self._data[key] = value


def _stub_agent(**overrides):
    status = _FakeStatus(overrides.pop("status", None))
    agent = SimpleNamespace(
        id=7,
        memory=SimpleNamespace(status=status),
        params=SimpleNamespace(
            reflection_policy="legacy_every_tick",
            reflection_period=30,
        ),
        needs_block=SimpleNamespace(_need_to_do=None),
        step_count=0,
        _comfort_decision_hook=None,
    )
    agent._pending_events = lambda: SocietyAgent._pending_events(agent)
    for k, v in overrides.items():
        setattr(agent, k, v)
    return agent


# ---------------------------------------------------------------------------
# FormatPrompt strict context
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_strict_context_missing_key_fails_loudly():
    prompt = FormatPrompt(
        template="workday=${context.is_workday}", strict_context=True
    )
    with pytest.raises(KeyError, match="is_workday"):
        await prompt.format(context={})


@pytest.mark.anyio
async def test_strict_context_present_key_renders():
    prompt = FormatPrompt(
        template="workday=${context.is_workday} day=${context.current_day}",
        strict_context=True,
    )
    await prompt.format(context={"is_workday": True, "current_day": 3})
    rendered = prompt.formatted_string
    assert "workday=True" in rendered
    assert "day=3" in rendered
    assert "${context" not in rendered


@pytest.mark.anyio
async def test_non_strict_keeps_legacy_behavior():
    prompt = FormatPrompt(template="workday=${context.is_workday}")
    await prompt.format(context={})  # must not raise


def test_detail_prompt_declares_required_context_fields():
    for key in (
        "context.weather",
        "context.temperature",
        "context.plan_target",
        "context.current_position",
        "context.current_time",
        "context.max_plan_steps",
    ):
        assert "${" + key + "}" in DETAILED_PLAN_PROMPT


def test_guidance_prompt_declares_workday():
    assert "{is_workday}" in GUIDANCE_SELECTION_PROMPT


# ---------------------------------------------------------------------------
# forward() ordering: comfort checkpoint BEFORE the early-return branch
# ---------------------------------------------------------------------------


def test_comfort_checkpoint_runs_before_check_and_update_step():
    src = inspect.getsource(SocietyAgent.forward)
    i_checkpoint = src.index("comfort_dr_checkpoint")
    i_step = src.index("check_and_update_step")
    assert i_checkpoint < i_step, (
        "comfort/DR check must run before the "
        "'current activity unfinished -> return' branch"
    )


def test_comfort_checkpoint_runs_after_reflect_gate():
    src = inspect.getsource(SocietyAgent.forward)
    i_reflect = src.index("_should_reflect")
    i_checkpoint = src.index("comfort_dr_checkpoint")
    assert i_reflect < i_checkpoint


# ---------------------------------------------------------------------------
# reflection_policy
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reflection_policy_legacy_always_true():
    agent = _stub_agent()
    assert await SocietyAgent._should_reflect(agent) is True


@pytest.mark.anyio
async def test_reflection_policy_event_only():
    agent = _stub_agent()
    agent.params.reflection_policy = "event_only"
    assert await SocietyAgent._should_reflect(agent) is False
    agent.memory.status._data["comfort_trigger_flags"] = ["dr_arrived"]
    assert await SocietyAgent._should_reflect(agent) is True


@pytest.mark.anyio
async def test_reflection_policy_periodic():
    agent = _stub_agent()
    agent.params.reflection_policy = "periodic"
    agent.params.reflection_period = 5
    agent.step_count = 10
    assert await SocietyAgent._should_reflect(agent) is True
    agent.step_count = 11
    assert await SocietyAgent._should_reflect(agent) is False


# ---------------------------------------------------------------------------
# comfort_dr_checkpoint behavior
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_checkpoint_no_flags_is_noop():
    agent = _stub_agent()
    await SocietyAgent.comfort_dr_checkpoint(agent)
    assert "pending_control_request" not in agent.memory.status._data
    assert "comfort_decision_due" not in agent.memory.status._data


@pytest.mark.anyio
async def test_checkpoint_flag_without_hook_marks_due():
    agent = _stub_agent(
        status={"comfort_trigger_flags": ["persistent_oob"]},
    )
    await SocietyAgent.comfort_dr_checkpoint(agent)
    assert agent.memory.status._data["comfort_decision_due"] is True
    # flags remain for the integrated coordinator to observe
    assert agent.memory.status._data["comfort_trigger_flags"] == [
        "persistent_oob"
    ]


@pytest.mark.anyio
async def test_checkpoint_hook_emits_pending_request():
    agent = _stub_agent(
        status={"comfort_trigger_flags": ["dr_arrived"]},
    )

    async def hook(a):
        return {
            "action_type": "accept_dr",
            "reason_code": "as1_comfort_decision",
        }

    agent._comfort_decision_hook = hook
    await SocietyAgent.comfort_dr_checkpoint(agent)
    data = agent.memory.status._data
    assert data["pending_control_request"]["action_type"] == "accept_dr"
    assert data["comfort_trigger_flags"] == []
    assert data["comfort_decision_due"] is False


@pytest.mark.anyio
async def test_checkpoint_sync_hook_supported():
    agent = _stub_agent(
        status={"comfort_trigger_flags": ["arrived_home"]},
    )
    agent._comfort_decision_hook = lambda a: {"action_type": "hold"}
    await SocietyAgent.comfort_dr_checkpoint(agent)
    assert (
        agent.memory.status._data["pending_control_request"]["action_type"]
        == "hold"
    )


@pytest.mark.anyio
async def test_checkpoint_swallows_hook_errors():
    agent = _stub_agent(status={"comfort_trigger_flags": ["dr_arrived"]})

    def bad_hook(a):
        raise RuntimeError("boom")

    agent._comfort_decision_hook = bad_hook
    await SocietyAgent.comfort_dr_checkpoint(agent)  # must not raise


# ---------------------------------------------------------------------------
# before_forward absolute-time wiring (source-level, avoids heavy init)
# ---------------------------------------------------------------------------


def test_before_forward_wires_absolute_time():
    src = inspect.getsource(SocietyAgent.before_forward)
    assert "current_day" in src
    assert "Day {" in src or "Day " in src
