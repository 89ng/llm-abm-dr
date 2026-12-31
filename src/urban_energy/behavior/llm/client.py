"""Reliable async client for OpenAI-compatible endpoints (M1 ownership).

Implements the API-layer requirements of
``docs/handoff/tasks/M1_LLM_RUNTIME.md``:

1. Async-only backoff — never ``time.sleep`` inside a coroutine.
2. Explicit timeout hierarchy, all wall-clock:

   - ``connect_s/read_s/write_s/pool_s``: per-attempt HTTP timeouts on the
     shared httpx client;
   - ``attempt_timeout_s``: upper bound of one provider call (overrides read);
   - ``queue_timeout_s``: how long a request may wait for a concurrency permit;
   - ``deadline_s``: total budget for queue + attempts + backoff. The
     deadline also bounds the permit wait itself: a request whose
     remaining budget is exhausted before (or while) acquiring a permit
     fails fast with ``kind="deadline_permit_wait"`` instead of blocking.

   This removes the old ambiguity where a 300s default shadowed the 60s
   configuration value.
3. Bounded retries with full-jitter exponential backoff and Retry-After
   support. The OpenAI SDK inner retry is disabled (``max_retries=0``) so SDK
   and outer retries never multiply. Retryable: connection errors, timeouts,
   429 and 5xx. Other 4xx fail immediately.
4. Concurrency budget per quota group ``account|endpoint|model`` with an
   optional account-level hard cap. Groups share limiters through a
   process-wide registry, which is the single coordination entry point when
   several experiments share one account. The per-group limiter implements
   AIMD (additive increase on success, multiplicative decrease on 429/5xx)
   inspired by AgentSociety 2, but ``max_in_flight`` is a hard ceiling the
   adaptive limit can never exceed.
5. ``thinking`` and other provider-specific options are forwarded via
   ``extra_body`` and recorded (never the prompt); a provider 400 mentioning
   them is raised verbatim — unsupported options fail loudly.
6. Telemetry via :class:`LLMCallRecord`: queue/service/e2e latency, attempts,
   tokens and provider cache hits land in the configured sink
   (``urban_energy.telemetry.llm``).
7. Permits are released on success, failure and cancellation — no dangling
   requests or leaked permits.
8. No fallback model. Logs never contain API keys or prompt contents; full
   payloads only go to an explicitly configured ``debug_payload_dir``.

Single-process scope: the limiter registry coordinates coroutines in one
event loop / process. Multi-process deployments must set
``account_max_in_flight`` conservatively or add an external coordinator.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Union, cast

import httpx
from openai import (
    NOT_GIVEN,
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    NotGiven,
    OpenAIError,
)
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessageParam,
    ChatCompletionToolChoiceOptionParam,
    ChatCompletionToolParam,
    completion_create_params,
)

from ...telemetry.llm import LLMCallRecord

RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


class LLMQueueTimeoutError(asyncio.TimeoutError):
    """Raised when a request waited too long for a concurrency permit.

    ``kind`` names the deterministic budget that fired:

    - ``"deadline_permit_wait"``: the total request deadline bound the
      wait (or was already exhausted before acquisition);
    - ``"queue_timeout"``: the configured ``queue_timeout_s`` permit-wait
      cap bound the wait.

    Policies carry ``kind`` through to DEFERRED decisions as
    ``reason_code``.
    """

    def __init__(
        self, message: str = "", *, kind: str = "queue_timeout"
    ) -> None:
        super().__init__(message)
        self.kind = kind


class LLMDeadlineExceededError(TimeoutError):
    """Raised when the total request deadline is exhausted."""


class LLMMissingAPIKeyError(RuntimeError):
    """Endpoint mode resolved to EMPTY: no credentials for a managed
    (client-owned) transport.

    Raised at client construction — i.e. at wiring/reset time, before any
    request — so a missing key never silently degrades every call at
    runtime. Caller-injected transports (tests/mocks/pre-authenticated
    endpoints) and an explicit ``LLMClientConfig.offline=True``
    declaration are exempt.
    """


class LLMProviderParamError(ValueError):
    """Provider rejected a caller-supplied parameter (e.g. thinking)."""


def classify_error(exc: BaseException) -> tuple[bool, str]:
    """Return ``(retryable, error_kind)`` for an OpenAI/httpx exception."""
    if isinstance(
        exc, (APITimeoutError, asyncio.TimeoutError, httpx.TimeoutException)
    ):
        return True, "timeout_error"
    if isinstance(exc, APIConnectionError):
        return True, "connection_error"
    if isinstance(exc, APIStatusError):
        status = int(exc.status_code or 0)
        if status in RETRYABLE_STATUS_CODES or status >= 500:
            return True, f"http_{status}"
        return False, f"http_{status}"
    if isinstance(exc, OpenAIError):
        return False, "openai_error"
    return False, "other_error"


async def _loopback_request(request: httpx.Request) -> None:
    # The SDK requires a nonempty token at construction. Never send its
    # placeholder (or an inherited credential) to the local model server.
    if (request.url.scheme, request.url.host, request.url.port) != ("http", "127.0.0.1", 8000):
        raise ValueError("Loopback provider cannot send to another origin")
    request.headers.pop("authorization", None)


def retry_after_seconds(exc: BaseException) -> float | None:
    """Numeric Retry-After hint from an APIStatusError, if the server sent one."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    raw = (headers or {}).get("retry-after")
    try:
        return max(0.0, float(raw if raw is not None else ""))
    except (TypeError, ValueError):
        if getattr(response, "status_code", None) == 429 or getattr(exc, "status_code", None) == 429:
            message = str(exc)
            if response is not None and getattr(response, "is_stream_consumed", False):
                message += " " + response.text
            match = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s+seconds?", message, re.IGNORECASE)
            if match:
                return float(match[1])
        return None


def quota_group_key(account_id: str, base_url: str | None, model: str) -> str:
    """Quota group identifier: one budget per account/endpoint/model."""
    return f"{account_id}|{base_url or 'default'}|{model}"


class ConcurrencyLimiter:
    """AIMD in-flight limiter with a hard ceiling.

    ``max_permits`` is the hard cap (account/quota budget). The adaptive
    ``limit`` starts at ``initial`` (default = cap), grows by +1 per success
    and halves on provider pressure signals (429/5xx/timeout). The adaptive
    limit can never exceed the cap, so the account budget always holds.
    """

    def __init__(
        self,
        max_permits: int,
        *,
        initial: int | None = None,
        min_limit: int = 1,
        adaptive: bool = True,
    ) -> None:
        if max_permits < 1:
            raise ValueError("max_permits must be >= 1")
        self._max = max_permits
        self._min = max(1, min_limit)
        self._adaptive = adaptive
        init = max_permits if initial is None else initial
        self._limit = max(self._min, min(self._max, init))
        self._in_flight = 0
        self._cond = asyncio.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def max_permits(self) -> int:
        return self._max

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def enforce_ceiling(self, max_permits: int) -> None:
        """Tighten the hard cap (used when a stricter group config registers)."""
        self._max = min(self._max, max(1, max_permits))
        self._limit = min(self._limit, self._max)

    async def acquire(self, timeout_s: float | None = None) -> None:
        if timeout_s is None:
            await self._acquire()
        else:
            try:
                await asyncio.wait_for(self._acquire(), timeout=timeout_s)
            except asyncio.TimeoutError as e:
                raise LLMQueueTimeoutError(
                    f"concurrency permit wait exceeded {timeout_s}s"
                ) from e

    async def _acquire(self) -> None:
        # Registries survive successive asyncio.run() benchmark arms. A
        # condition with earlier waiters is bound to its now-closed loop.
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            if self._loop is not None and (not self._loop.is_closed() or self._in_flight):
                raise RuntimeError("A shared quota group requires a single active event loop")
            self._cond = asyncio.Condition()
            self._loop = loop
        async with self._cond:
            while self._in_flight >= self._limit:
                await self._cond.wait()
            self._in_flight += 1

    async def release(self) -> None:
        async with self._cond:
            if self._in_flight > 0:
                self._in_flight -= 1
            self._cond.notify()

    def on_success(self) -> None:
        if self._adaptive and self._limit < self._max:
            self._limit += 1

    def on_pressure(self) -> None:
        if self._adaptive:
            self._limit = max(self._min, self._limit // 2)


_REGISTRY_LOCK = threading.Lock()
_GROUP_LIMITERS: dict[str, ConcurrencyLimiter] = {}
_ACCOUNT_LIMITERS: dict[str, ConcurrencyLimiter] = {}


def get_group_limiter(
    key: str, max_in_flight: int, initial: int | None = None
) -> ConcurrencyLimiter:
    """Process-wide quota group limiter; shared across all client instances."""
    with _REGISTRY_LOCK:
        limiter = _GROUP_LIMITERS.get(key)
        if limiter is None:
            limiter = ConcurrencyLimiter(
                max_in_flight, initial=initial, adaptive=True
            )
            _GROUP_LIMITERS[key] = limiter
        else:
            limiter.enforce_ceiling(max_in_flight)
        return limiter


# Top-level chat.completions request keys owned by the client itself.
# ``extra_body``/``provider_options`` may NOT carry them — a merged
# extra_body containing any of these is rejected with ValueError BEFORE
# any wire send (blocks model/messages hijacks through either the caller
# channel or smoke overrides).
_RESERVED_EXTRA_BODY_KEYS = frozenset({
    "model", "messages", "tools", "tool_choice", "max_tokens",
    "temperature", "top_p", "stream", "response_format",
    "frequency_penalty", "presence_penalty", "n", "seed", "stop",
    "logit_bias", "user",
})

# Input-token estimator for the attempt gate. tiktoken (cl100k_base)
# counts BPE tokens of the fully serialized request content; the billed
# estimate is ``count * 1.25 + 4 * n_messages + 64`` — a deliberately
# conservative bound covering per-message role/formatting overhead and a
# different-but-comparable BPE family (Qwen shares the family). When
# tiktoken is absent the fallback is the serialized UTF-8 BYTE length —
# a strict bound: a BPE token never encodes fewer than one byte.
_TIKTOKEN_ENC: Any = None
try:
    import tiktoken

    # get_encoding may download a vocabulary on cache miss. Offline and
    # replay imports must never initiate network I/O. This is tiktoken's
    # cache filename for cl100k_base.tiktoken.
    _cache_root = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get(
        "DATA_GYM_CACHE_DIR", str(Path(tempfile.gettempdir()) / "data-gym-cache")))
    if _cache_root and (Path(_cache_root) / "9b5ad71b2ce5302211f9c61530b329a4922fc6a4").is_file():
        _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - optional dependency
    _TIKTOKEN_ENC = None


def _input_estimator_name() -> str:
    return (
        "tiktoken_cl100k_x1.25" if _TIKTOKEN_ENC is not None
        else "utf8_bytes"
    )


def _serialize_for_estimate(part: Any) -> str:
    if part is None or isinstance(part, NotGiven):
        return ""
    try:
        return json.dumps(part, default=str)
    except (TypeError, ValueError):
        return str(part)


def _estimate_input_tokens(messages: Any, *parts: Any) -> int:
    """Conservative input-token estimate for the attempt gate.

    Covers the FULL serialized request content (messages +
    response_format + tools + extra_body). Always >= 1 and an upper
    bound on the real provider-side prompt count for BPE-family
    tokenizers (see module notes).
    """
    blob = "".join(
        _serialize_for_estimate(p) for p in (messages, *parts)
    )
    n_messages = len(messages) if isinstance(messages, (list, tuple)) else 0
    if _TIKTOKEN_ENC is not None:
        n = len(_TIKTOKEN_ENC.encode(blob, disallowed_special=()))
        return max(1, math.ceil(n * 1.25) + 4 * n_messages + 64)
    # strict fallback bound: one token covers at least one UTF-8 byte
    return max(1, len(blob.encode("utf-8")) + 4 * n_messages + 64)


def _estimate_context_tokens(messages: list, tools: Any = NOT_GIVEN) -> int:
    """Estimate model-visible input. Sampler grammars and decoding options stay off-prompt."""
    content = messages if tools is None or isinstance(tools, NotGiven) else [messages, tools]
    blob = json.dumps(content, ensure_ascii=False, separators=(",", ":"), default=str)
    overhead = 4 * len(messages) + 64
    if _TIKTOKEN_ENC is not None:
        return math.ceil(len(_TIKTOKEN_ENC.encode(blob, disallowed_special=())) * 1.25) + overhead
    # Offline ASCII text usually spans several bytes per BPE token. Count every
    # non-ASCII byte separately and keep the stricter full-request bound for the ledger.
    ascii_bytes = len(blob.encode("ascii", errors="ignore"))
    non_ascii_bytes = len(blob.encode("utf-8")) - ascii_bytes
    return math.ceil(ascii_bytes / 2.5) + non_ascii_bytes + overhead


def get_account_limiter(
    account_id: str, max_in_flight: int | None
) -> ConcurrencyLimiter | None:
    """Optional account-level hard cap spanning all quota groups."""
    if max_in_flight is None:
        return None
    with _REGISTRY_LOCK:
        limiter = _ACCOUNT_LIMITERS.get(account_id)
        if limiter is None:
            limiter = ConcurrencyLimiter(max_in_flight, adaptive=False)
            _ACCOUNT_LIMITERS[account_id] = limiter
        else:
            limiter.enforce_ceiling(max_in_flight)
        return limiter


def _reset_registry_for_tests() -> None:
    with _REGISTRY_LOCK:
        _GROUP_LIMITERS.clear()
        _ACCOUNT_LIMITERS.clear()


@dataclass
class RetryPolicy:
    max_attempts: int = 5
    base_backoff_s: float = 0.5
    max_backoff_s: float = 30.0

    def backoff(self, attempt: int, retry_after: float | None = None) -> float:
        """Full-jitter exponential backoff; Retry-After is a minimum delay."""
        cap = min(self.max_backoff_s, self.base_backoff_s * (2**attempt))
        delay = random.uniform(0.0, cap)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return delay


def scientific_temperature(value: float, *, frozen_audit: bool = False) -> float:
    """The additional repeat-audit temperature is never a resident-policy setting."""
    if frozen_audit and type(value) is float and value == 0.7:
        return value
    if type(value) not in (int, float) or value not in (0.0, 0.3):
        raise ValueError("scientific temperature must be 0.0 or 0.3")
    return float(value)


@dataclass
class LLMClientConfig:
    """Configuration for :class:`LLMClient`.

    All timeouts are wall-clock seconds. ``attempt_timeout_s`` bounds one
    provider call, ``queue_timeout_s`` bounds permit waiting and
    ``deadline_s`` is the total budget — no layer silently widens another.
    """

    model: str
    api_key: str = ""
    base_url: str | None = None
    account_id: str = "default"

    # credentials: explicit ``api_key`` wins; otherwise the env var named
    # by ``api_key_env`` is consulted. An EMPTY resolution is only valid
    # for a caller-injected transport (mock/offline) or an explicit
    # ``offline=True`` declaration — LLMClient raises
    # LLMMissingAPIKeyError otherwise, at construction time.
    api_key_env: str | None = "OPENAI_API_KEY"
    offline: bool = False
    loopback: bool = False
    scientific: bool = False
    scientific_temperature: float = 0.0
    frozen_prompt_audit: bool = False
    max_input_tokens: int | None = None

    # concurrency budget
    max_in_flight: int = 200  # per quota group hard cap
    account_max_in_flight: int | None = None  # optional account-wide cap
    initial_limit: int | None = None  # AIMD start (< cap) or None = cap

    # timeout hierarchy (wall clock seconds)
    connect_timeout_s: float = 10.0
    read_timeout_s: float = 60.0
    write_timeout_s: float = 60.0
    pool_timeout_s: float = 60.0
    attempt_timeout_s: float = 60.0  # one provider call
    queue_timeout_s: float | None = None  # permit wait; None = unbounded
    deadline_s: float = 300.0  # total budget incl. retries and backoff

    retry: RetryPolicy = field(default_factory=RetryPolicy)

    # provider-specific options sent via extra_body and recorded in telemetry
    thinking: dict[str, Any] | None = None
    provider_options: dict[str, Any] = field(default_factory=dict)

    # per-attempt budget gate: callable
    # ``gate(attempt_index_1based, est_input_tokens, reserved_output_tokens)
    #   -> token`` invoked inside the attempt loop immediately before each
    # provider call (BEFORE ``rec.attempts`` is incremented — a refused
    # pre-check never counts as a sent attempt); a raised exception aborts
    # the request (status failed, error_kind "budget_exhausted" when the
    # class name contains "Budget"). ``reserved_output_tokens`` is the
    # request's own ``max_tokens`` (may be None — the budget then applies
    # its configured output ceiling).
    attempt_gate: Any = None

    # per-attempt settle hook: callable
    # ``settle(token, status, input_tokens=..., output_tokens=...,
    #   cached_input_tokens=...)`` invoked after EVERY attempt outcome,
    # where ``token`` is whatever ``attempt_gate`` returned and ``status``
    # is "ok" on HTTP success or "unknown" on exception/timeout/cancel
    # (the provider may have consumed the call). Also called on
    # CancelledError. Settle exceptions are logged and swallowed so they
    # never mask the original error.
    attempt_settle: Any = None

    # round wall clock: callable ``() -> float | None`` returning the
    # round's remaining wall-clock seconds (None = no round clock yet /
    # unbounded). Consulted to (a) clamp the request deadline before
    # permit acquire, (b) bound each attempt's wait_for timeout and abort
    # the attempt loop when <= 0 (error_kind "round_wall_exhausted"), and
    # (c) keep backoff sleeps inside the remaining round wall.
    wall_clock: Any = None

    # wire form of the four optional scalar fields (max_tokens, top_p,
    # frequency_penalty, presence_penalty): DEFAULT (False) passes them
    # verbatim — None serializes as JSON null, byte-parity with the
    # vendored actor under profile=original. True translates None to
    # NOT_GIVEN so the keys stay absent from the request body (the smoke
    # profile may opt into omission via this allowlisted flag).
    omit_none_optionals: bool = False

    # observability
    metrics: Any = None  # object with .record(LLMCallRecord)
    debug_payload_dir: str | Path | None = None  # controlled debug sink

    @property
    def quota_key(self) -> str:
        return quota_group_key(self.account_id, self.base_url, self.model)

    def resolved_api_key(self) -> str:
        """Explicit ``api_key``, else the ``api_key_env`` lookup; '' if neither."""
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""


@dataclass
class LLMResult:
    """Outcome of one ``complete()`` call."""

    content: str | None
    response: ChatCompletion | None
    usage: dict[str, int]
    stats: LLMCallRecord

    @property
    def tool_calls(self) -> list | None:
        if self.response is None:
            return None
        msg = self.response.choices[0].message
        return list(msg.tool_calls) if msg.tool_calls else None


class LLMClient:
    """Async OpenAI-compatible client with budgeted concurrency and retries.

    A single client targets exactly one model — there is deliberately no
    fallback or model rotation. Extra clients pointed at the same
    ``quota_key`` share the same limiter through the process registry.
    """

    def __init__(
        self,
        config: LLMClientConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._owns_http = http_client is None
        self._closed = False
        if config.loopback and config.base_url != "http://127.0.0.1:8000/v1":
            raise ValueError("Credential-free transport requires the exact loopback URL")
        if config.loopback and http_client is not None:
            raise ValueError("Loopback transport must be managed with proxy inheritance disabled")
        api_key = "" if config.loopback or config.offline else config.resolved_api_key()
        if not api_key and self._owns_http and not config.offline and not config.loopback:
            # EMPTY endpoint mode on a managed transport is a wiring bug:
            # fail here (construction == wiring/reset boundary) naming the
            # missing env var, rather than 401-ing every call at runtime.
            env_hint = (
                f" or the {config.api_key_env} environment variable"
                if config.api_key_env
                else ""
            )
            raise LLMMissingAPIKeyError(
                "endpoint mode resolved to EMPTY: no API key for endpoint "
                f"{config.base_url or 'openai'} (model {config.model!r}). "
                f"Set LLMClientConfig.api_key{env_hint}; for offline/mock "
                "runs inject a caller-owned httpx.AsyncClient or set "
                "LLMClientConfig.offline=True."
            )
        self._http = http_client or httpx.AsyncClient(
            trust_env=not config.loopback,
            event_hooks={"request": [_loopback_request]} if config.loopback else None,
            timeout=httpx.Timeout(
                connect=config.connect_timeout_s,
                read=config.read_timeout_s,
                write=config.write_timeout_s,
                pool=config.pool_timeout_s,
            ),
            limits=httpx.Limits(
                max_connections=max(4, config.max_in_flight),
                max_keepalive_connections=min(32, config.max_in_flight),
            ),
        )
        self._client = AsyncOpenAI(
            api_key=api_key or "EMPTY",
            base_url=config.base_url,
            http_client=cast(Any, self._http),
            max_retries=0,  # outer loop is the only retry layer
            timeout=config.attempt_timeout_s,
        )
        self._group_limiter = get_group_limiter(
            config.quota_key, config.max_in_flight, config.initial_limit
        )
        self._account_limiter = get_account_limiter(
            config.account_id, config.account_max_in_flight
        )
        self.prompt_tokens_used = 0
        self.completion_tokens_used = 0

    async def aclose(self) -> None:
        """Release owned resources; idempotent and ownership-aware.

        Whoever creates a transport closes it: an injected ``http_client``
        is caller-owned, so ``aclose()`` deliberately does NOT close it —
        ``AsyncOpenAI.close()`` would unconditionally ``aclose()`` the
        underlying httpx client, so the SDK close is skipped entirely for
        caller-owned transports (the SDK wrapper holds no other
        resources). When this client created the transport itself, the
        SDK close already shuts it down; the explicit ``aclose()`` below
        is belt-and-braces for older SDK layouts.
        """
        if self._closed:
            return
        self._closed = True
        if self._owns_http:
            await self._client.close()
            await self._http.aclose()

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    def _merge_extra_body(
        self,
        thinking: Union[dict, NotGiven],
        provider_options: Union[dict, NotGiven],
    ) -> tuple[Union[dict, NotGiven], dict]:
        sent: dict[str, Any] = {}
        if self.config.thinking:
            sent["thinking"] = self.config.thinking
        sent.update(self.config.provider_options)
        if not isinstance(thinking, NotGiven) and thinking is not None:
            sent["thinking"] = thinking
        if not isinstance(provider_options, NotGiven) and provider_options:
            sent.update(provider_options)
        blocked = _RESERVED_EXTRA_BODY_KEYS & set(sent)
        if blocked:
            raise ValueError(
                f"extra_body may not override reserved request keys "
                f"{sorted(blocked)} (model/messages/tools and scalar "
                "options are owned by the request itself)"
            )
        return (sent if sent else NOT_GIVEN), sent

    async def _acquire_permits(
        self, queue_timeout_s: float | None, deadline: float
    ) -> list:
        """Wait for account+group permits inside the request deadline.

        Each limiter wait is bounded by ``min(queue_timeout_s, remaining
        deadline)`` and the remaining budget is recomputed before every
        acquire, so two sequential permits can never overshoot the
        deadline. ``LLMQueueTimeoutError.kind`` deterministically names
        the binding budget: ``"queue_timeout"`` for the configured cap,
        ``"deadline_permit_wait"`` when the request deadline bound (or
        was already exhausted before) the wait.
        """
        acquired: list[ConcurrencyLimiter] = []
        try:
            for limiter in (self._account_limiter, self._group_limiter):
                if limiter is None:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LLMQueueTimeoutError(
                        "request deadline exhausted while waiting for a "
                        "concurrency permit",
                        kind="deadline_permit_wait",
                    )
                wait_budget = (
                    remaining
                    if queue_timeout_s is None
                    else min(queue_timeout_s, remaining)
                )
                try:
                    await limiter.acquire(wait_budget)
                except LLMQueueTimeoutError as e:
                    kind = (
                        "queue_timeout"
                        if queue_timeout_s is not None
                        and queue_timeout_s <= remaining
                        else "deadline_permit_wait"
                    )
                    raise LLMQueueTimeoutError(str(e), kind=kind) from e
                acquired.append(limiter)
            return acquired
        except BaseException:
            for limiter in reversed(acquired):
                await limiter.release()
            raise

    async def complete(
        self,
        messages: list[ChatCompletionMessageParam] | list[dict],
        *,
        response_format: Union[
            completion_create_params.ResponseFormat, NotGiven
        ] = NOT_GIVEN,
        tools: Union[list[ChatCompletionToolParam], NotGiven] = NOT_GIVEN,
        tool_choice: Union[
            ChatCompletionToolChoiceOptionParam, NotGiven
        ] = NOT_GIVEN,
        temperature: float | NotGiven = NOT_GIVEN,
        seed: int | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        thinking: Union[dict, NotGiven] = NOT_GIVEN,
        provider_options: Union[dict, NotGiven] = NOT_GIVEN,
        deadline_s: float | None = None,
        queue_timeout_s: float | None = None,
        attempt_timeout_s: float | None = None,
        max_attempts: int | None = None,
        tags: dict[str, str] | None = None,
        request_id: str | None = None,
    ) -> LLMResult:
        """One logical request: queue -> bounded attempts -> result.

        Always returns an :class:`LLMResult` carrying per-call stats; raises
        on permanent errors, exhausted retries or an expired deadline.
        Cancellation propagates and always releases held permits.
        """
        cfg = self.config
        if cfg.offline and self._owns_http:
            raise ValueError("offline mode requires a mock transport")
        if seed is not None and type(seed) is not int:
            raise ValueError("seed must be an integer")
        if isinstance(temperature, NotGiven):
            temperature = cfg.scientific_temperature if cfg.scientific else 1.0
        if cfg.scientific:
            temperature = scientific_temperature(
                temperature, frozen_audit=cfg.frozen_prompt_audit and cfg.loopback
            )
            max_tokens = 256
            top_p = frequency_penalty = presence_penalty = None
            thinking = NOT_GIVEN
            provider_options = {"chat_template_kwargs": {"enable_thinking": False}}
        req_id = request_id or uuid.uuid4().hex
        deadline = time.monotonic() + (deadline_s or cfg.deadline_s)
        wall_clock = cfg.wall_clock
        if wall_clock is not None:
            # the round wall clock bounds the whole request: clamp the
            # deadline BEFORE the permit wait so a nearly-exhausted round
            # fails fast instead of queueing past it
            wall_rem = wall_clock()
            if wall_rem is not None:
                deadline = min(
                    deadline, time.monotonic() + max(0.0, wall_rem)
                )
        queue_timeout = (
            queue_timeout_s if queue_timeout_s is not None else cfg.queue_timeout_s
        )
        attempt_timeout = attempt_timeout_s or cfg.attempt_timeout_s
        retry = cfg.retry
        # per-request attempt cap overrides the configured policy
        cap = max_attempts if max_attempts is not None else retry.max_attempts
        gate = cfg.attempt_gate
        t0 = time.monotonic()
        wall_start = time.time()

        extra_body, sent_options = self._merge_extra_body(
            thinking, provider_options
        )
        rec = LLMCallRecord(
            request_id=req_id,
            endpoint=cfg.base_url or "openai",
            model=cfg.model,
            quota_group=cfg.quota_key,
            wall_start_s=wall_start,
            provider_options_sent=dict(sent_options),
            tags=dict(tags or {}),
        )
        if (
            cfg.max_input_tokens is not None
            and _estimate_context_tokens(messages, tools) > cfg.max_input_tokens
        ):
            raise ValueError(
                f"provider input exceeds the context budget of {cfg.max_input_tokens} tokens"
            )
        est_input_tokens = 0
        if gate is not None:
            est_input_tokens = _estimate_input_tokens(messages, response_format, tools, extra_body)
            rec.input_tokens_est = est_input_tokens
            rec.estimator = _input_estimator_name()
        # Preserve explicit nulls for the historical actor parity profile.
        # Omit absent fields at the SDK boundary across OpenAI SDK versions.
        wire: dict[str, Any] = {
            "temperature": temperature, "max_tokens": max_tokens, "top_p": top_p,
            "frequency_penalty": frequency_penalty, "presence_penalty": presence_penalty,
            "response_format": response_format, "tools": tools, "tool_choice": tool_choice,
            "extra_body": extra_body,
        }
        if seed is not None:
            wire["seed"] = seed
        wire = {k: v for k, v in wire.items() if not isinstance(v, NotGiven)
                and not (v is None and (cfg.omit_none_optionals or cfg.scientific))}

        permits: list[ConcurrencyLimiter] = []
        last_error: BaseException | None = None
        result: LLMResult | None = None
        try:
            # queue phase: wait for account permit, then group permit.
            # The wait shares the request deadline — a permit that cannot
            # be granted inside the remaining budget fails fast here
            # instead of blocking past the deadline.
            try:
                permits = await self._acquire_permits(queue_timeout, deadline)
            except asyncio.CancelledError:
                rec.status = "cancelled"
                rec.error_kind = "cancelled"
                raise
            except LLMQueueTimeoutError as e:
                rec.queue_s = time.monotonic() - t0
                rec.status = "failed"
                rec.error_kind = getattr(e, "kind", None) or "queue_timeout"
                raise
            rec.queue_s = time.monotonic() - t0

            deadline_hit = False
            wall_hit = False
            for attempt in range(cap):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    deadline_hit = True
                    break
                wall_rem = wall_clock() if wall_clock is not None else None
                if wall_rem is not None and wall_rem <= 0:
                    # the round wall clock is spent — no more sends
                    deadline_hit = True
                    wall_hit = True
                    break
                gate_token = None
                if gate is not None:
                    # budget gate: runs inside the attempt loop immediately
                    # before the provider call and BEFORE rec.attempts is
                    # incremented — a refused pre-check is never a sent
                    # attempt. A raised exception aborts the whole request
                    # (never retried). The request's own max_tokens is the
                    # output bound (None => the budget's ceiling applies).
                    try:
                        gate_token = gate(
                            attempt + 1, est_input_tokens, max_tokens
                        )
                    except Exception as e:  # noqa: BLE001 - gate aborts
                        rec.status = "failed"
                        rec.error_kind = (
                            "budget_exhausted"
                            if "Budget" in type(e).__name__
                            else classify_error(e)[1]
                        )
                        raise
                rec.attempts += 1
                t_attempt = time.monotonic()
                # the attempt timeout is bounded by BOTH the request
                # deadline and the remaining round wall clock — an
                # in-flight HTTP call can never outlive either. Re-read
                # the clock AFTER the gate: gating this attempt may have
                # just started the round clock.
                attempt_budget = min(attempt_timeout, remaining)
                if wall_clock is not None:
                    wall_rem = wall_clock()
                    if wall_rem is not None:
                        if wall_rem <= 0:
                            # reserved but never sent: settle cancelled
                            # (conservative charge) and stop the loop
                            self._settle_attempt(gate_token, "cancelled")
                            deadline_hit = True
                            wall_hit = True
                            break
                        attempt_budget = min(attempt_budget, wall_rem)
                try:
                    # Client-side wait_for guarantees the attempt cannot hang
                    # past its budget even if the transport ignores per-request
                    # timeouts; the SDK timeout arg is kept for real transports.
                    response: ChatCompletion = await asyncio.wait_for(
                        self._client.chat.completions.create(
                            model=cfg.model, messages=cast(list[ChatCompletionMessageParam], messages),
                            stream=False, timeout=attempt_budget, **wire,
                        ),
                        timeout=attempt_budget,
                    )
                    rec.service_s += time.monotonic() - t_attempt
                    self._group_limiter.on_success()
                    usage = getattr(response, "usage", None)
                    att_in = att_out = att_cached = 0
                    if usage is not None:
                        att_in = int(usage.prompt_tokens or 0)
                        att_out = int(usage.completion_tokens or 0)
                        rec.input_tokens += att_in
                        rec.output_tokens += att_out
                        details = getattr(
                            usage, "prompt_tokens_details", None
                        )
                        att_cached = int(
                            getattr(details, "cached_tokens", None)
                            or getattr(usage, "cached_tokens", None)
                            or getattr(usage, "prompt_cache_hit_tokens", None)
                            or getattr(usage, "cache_read_input_tokens", None) or 0
                        )
                        rec.cached_input_tokens += att_cached
                    self._settle_attempt(
                        gate_token, "ok",
                        input_tokens=att_in if usage is not None else None,
                        output_tokens=att_out if usage is not None else None,
                        cached_input_tokens=att_cached,
                    )
                    try:
                        rec.finish_reason = response.choices[0].finish_reason
                    except (AttributeError, IndexError, TypeError):
                        rec.finish_reason = None
                    self.prompt_tokens_used += rec.input_tokens
                    self.completion_tokens_used += rec.output_tokens
                    rec.status = "success"
                    self._debug_payload(req_id, messages, response)
                    result = LLMResult(
                        content=response.choices[0].message.content,
                        response=response,
                        usage={
                            "input_tokens": rec.input_tokens,
                            "output_tokens": rec.output_tokens,
                            "cached_input_tokens": rec.cached_input_tokens,
                        },
                        stats=rec,
                    )
                    break
                except asyncio.CancelledError:
                    # the provider may still have consumed the call —
                    # settle "unknown" so the reservation stays charged
                    self._settle_attempt(gate_token, "unknown")
                    rec.status = "cancelled"
                    rec.error_kind = "cancelled"
                    raise
                except Exception as e:  # noqa: BLE001 - classified below
                    self._settle_attempt(gate_token, "unknown")
                    rec.service_s += time.monotonic() - t_attempt
                    last_error = e
                    retryable, kind = classify_error(e)
                    rec.error_kind = kind
                    if isinstance(e, APIStatusError):
                        rec.error_status = int(e.status_code or 0)
                    if not retryable:
                        self._raise_param_error_if_needed(e, sent_options)
                        rec.status = "failed"
                        raise
                    self._group_limiter.on_pressure()
                    rec.retries += 1
                    remaining = deadline - time.monotonic()
                    if attempt >= cap - 1 or remaining <= 0:
                        deadline_hit = remaining <= 0
                        break
                    sleep_s = retry.backoff(attempt, retry_after_seconds(e))
                    # backoff must never sleep past the round wall clock
                    wall_rem = (
                        wall_clock() if wall_clock is not None else None
                    )
                    if wall_rem is not None:
                        if wall_rem <= 0:
                            deadline_hit = True
                            wall_hit = True
                            break
                        sleep_s = min(sleep_s, wall_rem)
                    if sleep_s >= remaining:
                        deadline_hit = True
                        break
                    await asyncio.sleep(sleep_s)  # async backoff; cancellable

            if result is None and rec.status != "cancelled":
                rec.status = "failed"
                if last_error is not None and not deadline_hit:
                    raise last_error
                # the wall-clock budget (not the last attempt error) is
                # why this request failed — surface a deadline outcome,
                # naming the round wall clock when it is what bound us
                rec.error_kind = (
                    "round_wall_exhausted" if wall_hit
                    else "deadline_exceeded"
                )
                raise LLMDeadlineExceededError(
                    f"request {req_id} exceeded deadline "
                    f"{deadline_s or cfg.deadline_s}s"
                ) from last_error
            return result  # type: ignore[return-value]
        finally:
            for limiter in reversed(permits):
                await limiter.release()
            rec.e2e_s = time.monotonic() - t0
            rec.wall_end_s = time.time()
            self._emit(rec)

    def _settle_attempt(
        self, gate_token: Any, status: str, **usage: Any
    ) -> None:
        """Report one attempt outcome to the configured settle hook.

        Wrapped so a settle exception can never mask the original error
        or break the retry loop — a warning is logged instead.
        """
        settle = self.config.attempt_settle
        if settle is None or gate_token is None:
            return
        try:
            settle(gate_token, status, **usage)
        except Exception:  # noqa: BLE001 - settle must never mask errors
            logging.getLogger(__name__).warning(
                "attempt_settle raised for token %r (status %r)",
                gate_token, status, exc_info=True,
            )

    def _raise_param_error_if_needed(
        self, exc: BaseException, sent_options: dict
    ) -> None:
        """Fail loudly when a provider rejects a requested option."""
        if not sent_options or not isinstance(exc, APIStatusError):
            return
        if exc.status_code != 400:
            return
        body_text = str(getattr(exc, "body", "") or "") + str(exc)
        matched = [k for k in sent_options if k in body_text]
        if matched:
            raise LLMProviderParamError(
                f"provider rejected option(s) {matched} for model "
                f"{self.config.model}: {exc}"
            ) from exc

    def _emit(self, rec: LLMCallRecord) -> None:
        """Emit exactly once per logical call (finally block is the only caller)."""
        sink = self.config.metrics
        if sink is not None:
            sink.record(rec)

    def _debug_payload(
        self, request_id: str, messages: Any, response: Any
    ) -> None:
        """Write full payload to the explicitly configured debug sink only."""
        if not self.config.debug_payload_dir:
            return
        path = Path(self.config.debug_payload_dir)
        path.mkdir(parents=True, exist_ok=True)
        try:
            payload = {
                "request_id": request_id,
                "model": self.config.model,
                "messages": messages,
                "response": response.model_dump()
                if hasattr(response, "model_dump")
                else str(response),
            }
            (path / f"{request_id}.json").write_text(
                json.dumps(payload, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
        except Exception:
            pass  # debug sink must never break the request path
