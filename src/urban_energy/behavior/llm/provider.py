"""Shared, explicitly authorized provider construction and wire profiles."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from . import client as client_module
from .client import LLMClient, LLMClientConfig, RetryPolicy, scientific_temperature

# Allowlisted smoke diffs, exact to field path (M6-02). ``extra_body``
# may ONLY carry ``chat_template_kwargs.enable_thinking`` — the SDK merges
# extra_body into the top-level request body, so any other key could
# hijack model/messages/tools/etc. ``omit_null_optionals`` is a dedicated
# bool switch (translated by the runner into
# ``LLMClientConfig.omit_none_optionals``) for endpoints that reject
# explicit null scalars. Every other path is rejected before any send.
_ALLOWED_SMOKE_TOP_LEVEL = frozenset({"extra_body", "omit_null_optionals"})
_ALLOWED_SMOKE_EXTRA_BODY: dict[str, dict[str, type]] = {
    "chat_template_kwargs": {"enable_thinking": bool},
}


def _validate_smoke_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    """Reject unapproved smoke override paths before construction."""
    unknown = set(overrides) - _ALLOWED_SMOKE_TOP_LEVEL
    if unknown:
        raise ValueError(
            f"smoke_overrides key(s) not approved: {sorted(unknown)}; "
            "allowed: extra_body.chat_template_kwargs.enable_thinking, "
            "omit_null_optionals"
        )
    extra = overrides.get("extra_body")
    if extra is not None:
        if not isinstance(extra, dict):
            raise ValueError("smoke_overrides['extra_body'] must be a dict")
        for key, value in extra.items():
            leaves = _ALLOWED_SMOKE_EXTRA_BODY.get(key)
            if leaves is None or not isinstance(value, dict):
                raise ValueError(f"extra_body.{key} is not an approved smoke override")
            for leaf, leaf_value in value.items():
                leaf_type = leaves.get(leaf)
                if leaf_type is None or not isinstance(leaf_value, leaf_type):
                    raise ValueError(
                        f"extra_body.{key}.{leaf} is not an approved smoke "
                        f"override (allowed leaves: {sorted(leaves)}, typed "
                        f"bool)"
                    )
    if "omit_null_optionals" in overrides and not isinstance(overrides["omit_null_optionals"], bool):
        raise ValueError("omit_null_optionals override must be a bool")
    return copy.deepcopy(overrides)


@dataclass(frozen=True)
class WireProfile:
    base_url: str
    model: str
    loopback: bool = False


HOSTED = WireProfile("https://inference.rcp.epfl.ch/v1", "Qwen/Qwen4-35B-A3B-fp8")
LOOPBACK = WireProfile("http://127.0.0.1:8000/v1", "Qwen/Qwen4-35B-A3B-FP8", True)
PROFILES = {"qwen4_aiaas": HOSTED, "qwen4_caas": LOOPBACK}


class ProviderFactory:
    """Only live entry points can supply an authorized, budgeted context."""

    @staticmethod
    def create(
        cfg: dict, live_ctx: dict | None, *, as1: bool = False, frozen_audit: bool = False
    ) -> LLMClient:
        if not live_ctx or not live_ctx.get("authorized") or cfg.get("mode") != "endpoint":
            raise ValueError("endpoint requires explicit live-smoke authorization and a budget")
        named = cfg.get("profile")
        if named and named not in PROFILES:
            raise ValueError("unknown wire profile")
        profile = PROFILES.get(named) if named else None
        url = cfg.get("base_url", profile.base_url if profile else None)
        model = cfg.get("model", profile.model if profile else None)
        if not url or not model:
            raise ValueError("endpoint requires explicit base_url and model")
        if profile and (url, model) != (profile.base_url, profile.model):
            raise ValueError("model or URL does not match wire profile")
        loopback = url == LOOPBACK.base_url
        if frozen_audit and (not loopback or as1 or cfg.get("max_attempts") != 1):
            raise ValueError("Frozen audits require single-attempt CaaS loopback decoding")
        probe = url == "https://mock.invalid/v1"
        if probe:
            pass  # Reserved non-routable test origin. Only injected transports can send.
        elif loopback:
            if model != LOOPBACK.model or cfg.get("api_key") or cfg.get("api_key_env"):
                raise ValueError("loopback requires the exact CaaS model and no credentials")
        elif url != HOSTED.base_url or (model.lower() == HOSTED.model.lower() and model != HOSTED.model):
            raise ValueError("unapproved hosted endpoint or model spelling")
        if not probe and cfg.get("api_key"):
            raise ValueError("inline credentials are forbidden")
        # AS1 and its capability probe own their per-call decoding parameters.
        # The smoke profile may additionally opt into omitting explicit nulls.
        smoke = as1 and live_ctx.get("api_call_profile") == "llm-abm-smoke"
        overrides = _validate_smoke_overrides(live_ctx.get("smoke_overrides") or {}) if smoke else {}
        temperature = 0.0 if as1 else scientific_temperature(cfg.get("temperature", 0.0))
        if not as1 and (
            cfg.get("max_tokens", 256) != 256 or cfg.get("enable_thinking", False) is not False
        ):
            raise ValueError("immutable scientific decoding profile")
        budget = live_ctx["budget"]
        if not budget.config.state_path:
            raise ValueError("An endpoint requires a durable per-shard ledger")
        limit = int(cfg.get("max_in_flight", 32 if loopback else 1))
        attempts = int(cfg.get("max_attempts", 3))
        if not 1 <= attempts <= 3 or limit < 1:
            raise ValueError("invalid attempt or concurrency limit")
        return client_module.LLMClient(
            LLMClientConfig(
                offline=probe,
                model=model,
                base_url=url,
                loopback=loopback,
                scientific=not as1,
                scientific_temperature=temperature,
                frozen_prompt_audit=frozen_audit,
                api_key_env=None if loopback else cfg.get("api_key_env") or "RCP_API_KEY",
                account_id="caas" if loopback else "aiaas",
                max_in_flight=limit,
                account_max_in_flight=int(cfg.get("account_max_in_flight", limit if loopback else 1)),
                queue_timeout_s=float(cfg.get("queue_timeout_s", 300)),
                deadline_s=float(cfg.get("deadline_s", 300)),
                attempt_timeout_s=float(cfg.get("attempt_timeout_s", 60)),
                retry=RetryPolicy(max_attempts=attempts),
                attempt_gate=budget.gate,
                attempt_settle=budget.settle_attempt,
                wall_clock=budget.wall_remaining_s,
                omit_none_optionals=not as1 or overrides.get("omit_null_optionals", False),
                max_input_tokens=3840 if model in (HOSTED.model, LOOPBACK.model) else None,
                metrics=live_ctx["metrics"],
                debug_payload_dir=live_ctx.get("debug_payload_dir"),
            )
        )
