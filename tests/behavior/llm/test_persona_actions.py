"""D10 persona channel + D13 action-scope tests — fully offline.

D10: biography (English, original wording/paragraphs) is injected as a
stable prompt block; the ``revised`` variant rewrites only the existing
heating-related sentence(s) into a narrative comfort-band statement;
missing persona follows ``on_missing`` (skip | error).

D13: the permitted-action list shown to the LLM is control_permissions
intersected with the round-1 set {hold, request_local_setpoint,
accept_dr, decline_dr, withdraw_dr}; extended actions are never listed;
terminal/WCC actions only appear when the device-mode experiment
enables them via ``enable_equipment_actions``.
"""
from __future__ import annotations

import json

import httpx
import pytest

from urban_energy.behavior.llm.client import (
    LLMClient,
    LLMClientConfig,
    RetryPolicy,
)
from urban_energy.behavior.llm.persona import (
    PersonaConfig,
    load_personas,
    render_persona_block,
    revise_biography,
)
from urban_energy.behavior.llm.policy import (
    ComfortPolicyConfig,
    LLMResidentPolicy,
    PromptRenderError,
    _allowed_actions,
)
from urban_energy.contracts import ActionType

from .mock_openai import ScriptedEndpoint, chat_response, tool_call
from .test_policy import RUN, make_obs, make_person, release

BIO = (
    "Ada is a 40-year-old woman living in a two-room flat in Lausanne. "
    "She works full-time and keeps a regular schedule.\n"
    "\n"
    "In terms of habits, she cooks at home most days. "
    "She is quite flexible with heating adjustments and comfortable with "
    "temperature shifts of 3-4 degC for energy savings."
)

BIO_NO_HEATING = (
    "Ada is a 40-year-old woman living in a two-room flat in Lausanne. "
    "She works full-time and keeps a regular schedule."
)


def make_policy(handler, *, cfg=None):
    ep = ScriptedEndpoint(handler)
    client = LLMClient(
        LLMClientConfig(
            model="mock-model",
            base_url="http://mock.local/v1",
            retry=RetryPolicy(max_attempts=2),
        ),
        http_client=httpx.AsyncClient(transport=ep.transport()),
    )
    return LLMResidentPolicy(client, cfg or ComfortPolicyConfig(), run_id=RUN), ep, client


def sent_prompt(ep: ScriptedEndpoint) -> tuple[str, dict]:
    assert ep.requests, "endpoint received no request"
    body = ep.requests[0]
    return body["messages"][0]["content"], body


def hold_handler(body, req):
    tc = tool_call(
        "report_resident_control", {"action_type": "hold", "reason": "ok"}
    )
    return chat_response(None, tool_calls=[tc])


def discomfort_obs(person: object) -> object:
    """An observation whose sustained discomfort forces a decision."""
    return make_obs([person], elapsed=0)


# ------------------------------------------------------------------ D10
class TestPersonaLoading:
    def test_loads_agentsv3_layout(self, tmp_path):
        path = tmp_path / "agentsV3.json"
        path.write_text(
            json.dumps(
                [
                    {"id": 1, "name": "Ada", "background_story": BIO},
                    {"id": 2, "name": "Bo", "background_story": ""},  # skipped
                    {"id": 3, "name": "Cy"},  # no field -> skipped
                ]
            ),
            encoding="utf-8",
        )
        lib = load_personas(PersonaConfig(path=str(path)))
        assert lib.get("1") == BIO and lib.name_of("1") == "Ada"
        assert lib.get("2") is None and lib.get("3") is None

    def test_either_path_or_texts(self, tmp_path):
        with pytest.raises(ValueError):
            load_personas(
                PersonaConfig(path=str(tmp_path / "x.json"), texts={"p": "t"})
            )

    def test_missing_file_fails_at_setup(self, tmp_path):
        with pytest.raises(OSError):
            load_personas(PersonaConfig(path=str(tmp_path / "nope.json")))

    def test_non_list_file_rejected(self, tmp_path):
        path = tmp_path / "p.json"
        path.write_text(json.dumps({"id": 1}), encoding="utf-8")
        with pytest.raises(ValueError):
            load_personas(PersonaConfig(path=str(path)))


class TestReviseBiography:
    def test_replaces_heating_sentence_only(self):
        out = revise_biography(BIO, name="Ada", low_C=19.0, high_C=25.0)
        # band expressed narratively
        assert "19.0 °C and 25.0 °C" in out
        assert "generally comfortable" in out
        assert out.startswith("Ada ")
        # original heating sentence gone, other sentences untouched
        assert "3-4 degC" not in out
        assert "she cooks at home most days" in out
        # paragraph structure preserved (blank line kept)
        assert "\n\n" in out

    def test_appends_when_no_heating_sentence(self):
        out = revise_biography(
            BIO_NO_HEATING, name=None, low_C=19.0, high_C=25.0
        )
        assert out.startswith(BIO_NO_HEATING)
        assert "The resident is generally comfortable" in out

    def test_revised_is_verbatim_placeholder(self):
        """D15: the revised variant is a no-rewrite placeholder — it must
        render the original biography, never the uniform comfort sentence."""
        lib = load_personas(PersonaConfig(texts={"p1": BIO}))
        out = render_persona_block(lib, "p1", variant="revised")
        assert out == BIO
        assert "generally comfortable when the home stays" not in out

    def test_unknown_person_returns_none(self):
        lib = load_personas(PersonaConfig(texts={"p1": BIO}))
        assert render_persona_block(lib, "p2", variant="original") is None


@pytest.mark.anyio
async def test_persona_original_verbatim_in_prompt():
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(
            persona=PersonaConfig(texts={"p1": BIO}, variant="original")
        ),
    )
    try:
        await policy.decide(discomfort_obs(make_person()))
        prompt, _ = sent_prompt(ep)
        assert "Resident background:" in prompt
        assert BIO in prompt  # verbatim, unchanged wording/paragraphs
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_persona_revised_is_placeholder_verbatim():
    """D15-3: revised variant renders the ORIGINAL biography verbatim —
    the uniform comfort-band rewrite is suspended this round."""
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(
            persona=PersonaConfig(texts={"p1": BIO}, variant="revised")
        ),
    )
    try:
        await policy.decide(discomfort_obs(make_person()))
        prompt, _ = sent_prompt(ep)
        assert BIO in prompt  # original wording retained
        assert "3-4 degC" in prompt  # original heating line NOT flattened
        assert (
            "generally comfortable when the home stays" not in prompt
        )
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_persona_missing_skip_omits_block():
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(
            persona=PersonaConfig(
                texts={"other": BIO}, variant="original", on_missing="skip"
            )
        ),
    )
    try:
        await policy.decide(discomfort_obs(make_person()))
        prompt, _ = sent_prompt(ep)
        assert "Resident background" not in prompt
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_persona_missing_error_raises():
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(
            persona=PersonaConfig(
                texts={"other": BIO}, variant="original", on_missing="error"
            )
        ),
    )
    try:
        with pytest.raises(PromptRenderError):
            await policy.decide(discomfort_obs(make_person()))
        assert not ep.requests
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_persona_missing_default_is_error():
    """D15-2: formal persona mode defaults to strict — omitting
    on_missing must NOT silently skip."""
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(
            persona=PersonaConfig(texts={"other": BIO}, variant="original")
        ),
    )
    try:
        with pytest.raises(PromptRenderError):
            await policy.decide(discomfort_obs(make_person()))
        assert not ep.requests
    finally:
        await client.aclose()


# ------------------------------------------------------- D15-2 reset checks
class TestPersonaConsistencyAtReset:
    def _policy(self, texts=None, **kw):
        cfg = ComfortPolicyConfig(
            persona=PersonaConfig(texts=texts or {"p1": BIO}, **kw)
        )
        return LLMResidentPolicy(
            client=None,  # reset() never calls the LLM
            config=cfg,
            run_id=RUN,
        )

    def test_matching_ids_pass(self):
        policy = self._policy({"p1": BIO, "p2": BIO_NO_HEATING})
        policy.reset(
            {"persons": [{"person_id": "p1"}, {"person_id": "p2"}]}, None
        )

    def test_missing_id_fails_at_reset(self):
        policy = self._policy({"p1": BIO})
        with pytest.raises(PromptRenderError, match="persona id mismatch"):
            policy.reset(
                {"persons": [{"person_id": "p1"}, {"person_id": "p9"}]},
                None,
            )

    def test_extra_persona_ids_tolerated(self):
        """The persona file is the full population; a run may simulate a
        subset."""
        policy = self._policy({"p1": BIO, "p2": BIO})
        policy.reset({"persons": [{"person_id": "p1"}]}, None)

    def test_unrecognizable_profiles_fail(self):
        policy = self._policy()
        with pytest.raises(PromptRenderError):
            policy.reset({"no_persons_key": True}, None)

    def test_namespace_mismatch_fails(self):
        policy = self._policy(id_namespace="agentsV3")
        with pytest.raises(PromptRenderError, match="id_namespace"):
            policy.reset(
                {
                    "id_namespace": "other-survey",
                    "persons": [{"person_id": "p1"}],
                },
                None,
            )

    def test_namespace_match_passes(self):
        policy = self._policy(id_namespace="agentsV3")
        policy.reset(
            {
                "id_namespace": "agentsV3",
                "persons": [{"person_id": "p1"}],
            },
            None,
        )

    def test_blank_biography_fails_at_reset(self):
        """An existing record whose biography text is empty/blank is NOT a
        resolved persona — strict mode rejects it at reset(), never a
        silent default story (review R2 support item)."""
        policy = self._policy({"p1": "   \n\t "})
        with pytest.raises(PromptRenderError, match="persona"):
            policy.reset({"persons": [{"person_id": "p1"}]}, None)

    def test_skip_ablation_tolerates_missing(self):
        """on_missing='skip' is only for named no-persona ablations."""
        policy = self._policy({"p1": BIO}, on_missing="skip")
        policy.reset(
            {"persons": [{"person_id": "p1"}, {"person_id": "p9"}]}, None
        )

    def test_no_persona_config_no_check(self):
        policy = LLMResidentPolicy(client=None, config=None, run_id=RUN)
        policy.reset(None, None)


# ------------------------------------------------------------------ D13
EXTENDED = [
    ActionType.CHANGE_CLOTHING,
    ActionType.OPEN_WINDOW,
    ActionType.DEFER_APPLIANCE,
]
EQUIPMENT = [ActionType.REQUEST_WCC_OFFSET, ActionType.REQUEST_TERMINAL_OPENING]


def test_allowed_actions_filters_extended():
    p = make_person(
        control_permissions=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            ActionType.ACCEPT_DR,
            ActionType.DECLINE_DR,
            ActionType.WITHDRAW_DR,
            *EXTENDED,
            *EQUIPMENT,
        ],
        control_capabilities=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            ActionType.ACCEPT_DR,
            ActionType.DECLINE_DR,
            ActionType.WITHDRAW_DR,
        ],
    )
    got = _allowed_actions(p, ComfortPolicyConfig())
    assert set(got) == {
        "hold",
        "request_local_setpoint",
        "accept_dr",
        "decline_dr",
        "withdraw_dr",
    }


def test_dr_actions_follow_capabilities_not_permissions():
    """C-02: static permissions never expose DR protocol actions — the
    shared layer must advertise them via control_capabilities, narrowed
    to the current participation phase."""
    perms = [
        ActionType.REQUEST_LOCAL_SETPOINT,
        ActionType.ACCEPT_DR,
        ActionType.DECLINE_DR,
        ActionType.WITHDRAW_DR,
    ]
    # permissions alone (e.g. declined/withdrawn/expired event): no DR
    p = make_person(control_permissions=perms,
                    control_capabilities=[ActionType.REQUEST_LOCAL_SETPOINT])
    got = _allowed_actions(p, ComfortPolicyConfig())
    assert got == ["hold", "request_local_setpoint"]

    # offered phase: accept/decline only
    p = make_person(
        control_permissions=perms,
        control_capabilities=[ActionType.REQUEST_LOCAL_SETPOINT,
                              ActionType.ACCEPT_DR, ActionType.DECLINE_DR],
    )
    got = _allowed_actions(p, ComfortPolicyConfig())
    assert got == [
        "accept_dr", "decline_dr", "hold", "request_local_setpoint",
    ]

    # accepted/live phase: withdraw only
    p = make_person(
        control_permissions=perms,
        control_capabilities=[ActionType.REQUEST_LOCAL_SETPOINT,
                              ActionType.WITHDRAW_DR],
    )
    got = _allowed_actions(p, ComfortPolicyConfig())
    assert got == ["hold", "request_local_setpoint", "withdraw_dr"]


def test_equipment_actions_gated_by_flag():
    p = make_person(
        control_permissions=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            *EQUIPMENT,
        ]
    )
    assert _allowed_actions(p, ComfortPolicyConfig()) == [
        "hold",
        "request_local_setpoint",
    ]
    got = _allowed_actions(
        p, ComfortPolicyConfig(enable_equipment_actions=True)
    )
    assert "request_wcc_offset" in got
    assert "request_terminal_opening" in got


@pytest.mark.anyio
async def test_extended_actions_absent_from_prompt_and_schema():
    policy, ep, client = make_policy(hold_handler)
    try:
        p = make_person(control_permissions=[
            ActionType.REQUEST_LOCAL_SETPOINT,
            *EXTENDED,
            *EQUIPMENT,
        ])
        await policy.decide(discomfort_obs(p))
        prompt, body = sent_prompt(ep)
        for a in ("open_window", "change_clothing", "defer_appliance",
                  "request_wcc_offset", "request_terminal_opening"):
            assert a not in prompt
            assert a not in body["tools"][0]["function"]["parameters"][
                "properties"
            ]["action_type"]["enum"]
        # value params for gated actions are not exposed either
        props = body["tools"][0]["function"]["parameters"]["properties"]
        assert "wcc_offset_K" not in props
        assert "terminal_opening" not in props
        assert "setpoint_C" in props
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_equipment_mode_exposes_gated_actions():
    policy, ep, client = make_policy(
        hold_handler,
        cfg=ComfortPolicyConfig(enable_equipment_actions=True),
    )
    try:
        p = make_person(
            control_permissions=[
                ActionType.REQUEST_LOCAL_SETPOINT,
                *EQUIPMENT,
            ]
        )
        await policy.decide(discomfort_obs(p))
        _, body = sent_prompt(ep)
        enum = body["tools"][0]["function"]["parameters"]["properties"][
            "action_type"
        ]["enum"]
        assert "request_wcc_offset" in enum
        assert "request_terminal_opening" in enum
        # but the round-1 exclusion of extended actions still holds
        assert "open_window" not in enum
    finally:
        await client.aclose()
