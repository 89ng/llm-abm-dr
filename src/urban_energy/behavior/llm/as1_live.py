"""Real-endpoint AS1 adapter: the vendored ``LLM`` surface over LLMClient.

Live-smoke transport (M6). ``RealAS1LLM`` subclasses the vendored
``agentsociety.llm.LLM`` exactly like ``ScriptedAS1LLM`` — no
``super().__init__``, so no Ray actors or vendor HTTP clients are built —
but ``atext_request`` forwards to a caller-owned :class:`LLMClient`, so the
real AS1 block chain (EnergyAgent.forward, NeedsBlock, PlanBlock, the
comfort checkpoint) runs against a real OpenAI-compatible endpoint
unchanged.

Profiles
--------
``api_call_profile="original"`` reproduces the vendored call surface:
every ``atext_request`` argument maps verbatim onto the wire request and
no smoke override can reach the provider, even when ``smoke_overrides``
is configured (``profile_overrides_active`` records the empty dict for
the manifest).

``api_call_profile="llm-abm-smoke"`` additionally injects the allowlisted
smoke diffs from ``smoke_overrides``. Only the ``"extra_body"`` key is
supported today; its contents are deep-merged into the caller's
``provider_options`` with the CALLER winning on leaf conflicts — the
profile guarantees the allowlisted diff (e.g.
``extra_body.chat_template_kwargs.enable_thinking=false``) only where the
caller did not specify the same key. The subset that actually reached the
wire is recorded per call as ``sent_overrides`` in ``_log_list``.

Ownership: the wrapped :class:`LLMClient` is caller-owned — ``aclose()``
is idempotent and deliberately does NOT close it unless constructed with
``owns_client=True``.
"""
from __future__ import annotations

import copy
from typing import Any, Union
from contextvars import ContextVar

from openai import NOT_GIVEN, NotGiven
from openai.types.chat import (
    ChatCompletionMessageParam,
    ChatCompletionToolChoiceOptionParam,
    ChatCompletionToolParam,
    completion_create_params,
)

from agentsociety.llm.llm import LLM

from .client import LLMClient, LLMResult
from .provider import _validate_smoke_overrides

API_CALL_PROFILES = ("original", "llm-abm-smoke")

# Same marker string as ScriptedAS1LLM.COMFORT_MARKER — kept local so this
# module does not pull the heavy as1_runtime import chain at load time.
COMFORT_MARKER = "AS1_COMFORT_CONTROL_DECISION"

def _deep_merge_caller_wins(base: dict, caller: dict) -> dict:
    """Recursive dict merge; caller leaves win, nested dicts merge."""
    out = copy.deepcopy(base)
    for key, value in caller.items():
        if (
            key in out
            and isinstance(out[key], dict)
            and isinstance(value, dict)
        ):
            out[key] = _deep_merge_caller_wins(out[key], value)
        else:
            out[key] = value
    return out


def _applied_subset(overrides: dict, sent: dict) -> dict:
    """Leaves of ``overrides`` that survived into ``sent`` verbatim."""
    out: dict[str, Any] = {}
    for key, value in overrides.items():
        if key not in sent:
            continue
        if isinstance(value, dict) and isinstance(sent[key], dict):
            sub = _applied_subset(value, sent[key])
            if sub:
                out[key] = sub
        elif sent[key] == value:
            out[key] = value
    return out


def _classify_stage(dialog: list) -> str:
    """Coarse AS1 prompt-stage label for telemetry attribution."""
    text = "\n".join(str(m.get("content", "")) for m in dialog)
    if COMFORT_MARKER in text:
        return "comfort"
    if "Guidance Options" in text:
        return "guidance"
    if "plan" in text or "execution steps" in text:
        return "plan"
    if "evaluation system" in text or "satisfaction" in text:
        return "needs"
    return "agent"


class RealAS1LLM(LLM):
    """Vendor-``LLM``-compatible adapter over a reliable :class:`LLMClient`.

    Signature-compatible with the vendored ``atext_request`` and exposes
    the same bookkeeping surface as ``ScriptedAS1LLM`` (``current_agent``,
    ``requests``, ``_log_list``/``get_log_list``, token counters). The
    runtime may additionally set ``current_tick`` for telemetry tags.
    """

    def __init__(
        self,
        client: LLMClient,
        *,
        api_call_profile: str = "original",
        smoke_overrides: dict | None = None,
        profile_overrides_active: dict | None = None,
        run_id: str = "run",
        owns_client: bool = False,
    ) -> None:
        # deliberately not super().__init__: no configs, no Ray actors
        if api_call_profile not in API_CALL_PROFILES:
            raise ValueError(
                f"unknown api_call_profile {api_call_profile!r}; "
                f"expected one of {API_CALL_PROFILES}"
            )
        self.client = client
        self.api_call_profile = api_call_profile
        self.run_id = run_id
        self.owns_client = owns_client
        self.smoke_overrides = _validate_smoke_overrides(
            smoke_overrides or {}
        )
        # The applied subset: smoke diffs may ONLY reach the wire under
        # the smoke profile — under "original" this stays empty even when
        # smoke_overrides is configured or explicitly passed.
        if api_call_profile == "llm-abm-smoke":
            active = (
                profile_overrides_active
                if profile_overrides_active is not None
                else self.smoke_overrides
            )
            self.profile_overrides_active = _validate_smoke_overrides(active)
            # omit_null_optionals is consumed at client-construction time
            # (runner maps it to LLMClientConfig.omit_none_optionals); it
            # stays visible here so manifests record the effective diff.
        else:
            self.profile_overrides_active = {}
        self._agent: ContextVar[str | None] = ContextVar("agent", default=None)
        self._tick: ContextVar[int | None] = ContextVar("tick", default=None)
        self._elapsed: ContextVar[int | None] = ContextVar("elapsed", default=None)
        self._stage: ContextVar[str | None] = ContextVar("stage", default=None)
        self.requests: list[dict] = []
        self._log_list: list[dict] = []
        self.prompt_tokens_used = 0
        self.completion_tokens_used = 0
        self.last_result: LLMResult | None = None  # last LLMResult (probe finish_reason/usage)
        self._closed = False

    # Preserve the legacy adapter surface, scoped to the calling task.
    current_agent = property(lambda self: self._agent.get(), lambda self, v: self._agent.set(v))
    current_tick_id = property(lambda self: self._tick.get(), lambda self, v: self._tick.set(v))
    current_elapsed_s = property(lambda self: self._elapsed.get(), lambda self, v: self._elapsed.set(v))
    current_stage = property(lambda self: self._stage.get(), lambda self, v: self._stage.set(v))

    def _merge_options(
        self, provider_options: Union[dict, NotGiven]
    ) -> tuple[Union[dict, NotGiven], dict]:
        """Merge active smoke overrides into caller provider_options.

        Returns ``(provider_options_for_client, sent_overrides)``. Caller
        leaves win on conflict; ``sent_overrides`` records which override
        leaves actually reached the wire (empty under "original").
        """
        over = self.profile_overrides_active.get("extra_body") or {}
        if not over:
            return provider_options, {}
        caller = (
            {}
            if isinstance(provider_options, NotGiven) or provider_options is None
            else dict(provider_options)
        )
        merged = _deep_merge_caller_wins(over, caller)
        return merged, _applied_subset(over, merged)

    async def atext_request(
        self,
        dialog: list[ChatCompletionMessageParam],
        response_format: Union[
            completion_create_params.ResponseFormat, NotGiven
        ] = NOT_GIVEN,
        temperature: float = 1,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        timeout: float = 300.0,
        retries: int = 10,
        tools: Union[list[ChatCompletionToolParam], NotGiven] = NOT_GIVEN,
        tool_choice: Union[
            ChatCompletionToolChoiceOptionParam, NotGiven
        ] = NOT_GIVEN,
        thinking: Union[dict, NotGiven] = NOT_GIVEN,
        provider_options: Union[dict, NotGiven] = NOT_GIVEN,
    ):
        """Vendored ``atext_request`` surface; forwards to LLMClient.

        ``timeout`` is the total request deadline (``deadline_s``),
        ``retries`` the attempt cap (``max_attempts``). Return contract is
        vendor-identical: content ``str`` without tools, the
        ``ChatCompletion`` object when tools are given.
        """
        self.requests.append(
            {
                "agent": self.current_agent,
                "dialog": [
                    {"role": m.get("role"), "content": m.get("content")}
                    for m in dialog
                ],
            }
        )
        effective_options, sent_overrides = self._merge_options(
            provider_options
        )
        # tick_id and elapsed_s are DISTINCT telemetry axes: tick 0 must
        # stay "0", and elapsed seconds must never masquerade as tick id.
        tags = {
            "run_id": self.run_id,
            "person": str(self.current_agent or ""),
            "tick_id": (
                str(self.current_tick_id)
                if self.current_tick_id is not None
                else ""
            ),
            "elapsed_s": (
                str(self.current_elapsed_s)
                if self.current_elapsed_s is not None
                else ""
            ),
            "stage": self.current_stage or _classify_stage(dialog),
        }
        result = await self.client.complete(
            dialog,
            response_format=response_format,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            thinking=thinking,
            provider_options=effective_options,
            deadline_s=timeout,
            max_attempts=retries,
            tags=tags,
        )
        self.last_result = result
        self.prompt_tokens_used += result.usage["input_tokens"]
        self.completion_tokens_used += result.usage["output_tokens"]
        self._log_list.append(
            {
                "request_id": result.stats.request_id,
                "input_tokens": result.usage["input_tokens"],
                "output_tokens": result.usage["output_tokens"],
                "attempts": result.stats.attempts,
                "status": result.stats.status,
                "tags": tags,
                "sent_overrides": sent_overrides,
            }
        )
        if isinstance(tools, NotGiven):
            if result.content is None:
                raise ValueError("No content in response")
            return result.content
        return result.response

    def effective_request_config(self) -> dict:
        """Effective call surface for the coordinator preview.

        Never contains API keys or prompt contents — safe for manifests.
        """
        cfg = self.client.config
        return {
            "api_call_profile": self.api_call_profile,
            "model": cfg.model,
            "base_url": cfg.base_url,
            "applied_smoke_overrides": copy.deepcopy(
                self.profile_overrides_active
            ),
            "max_attempts_default": cfg.retry.max_attempts,
        }

    async def aclose(self) -> None:
        """Idempotent close. The LLMClient is caller-owned: it is only
        closed when this adapter was built with ``owns_client=True``."""
        if self._closed:
            return
        self._closed = True
        if self.owns_client:
            await self.client.aclose()
