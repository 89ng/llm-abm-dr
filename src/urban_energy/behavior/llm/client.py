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
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Union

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


def retry_after_seconds(exc: BaseException) -> float | None:
    """Numeric Retry-After hint from an APIStatusError, if the server sent one."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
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


def _estimate_input_tokens(*parts: Any) -> int:
    """Conservative input-token estimate for the attempt gate.

    chars/4 over the serialized messages plus tool/response-format/
    extra-body overhead — deliberately rough; the gate needs an order of
    magnitude, not a tokenizer. Always >= 1.
    """
    chars = 0
    for part in parts:
        if part is None or isinstance(part, NotGiven):
            continue
        try:
            chars += len(json.dumps(part, default=str))
        except (TypeError, ValueError):
            chars += len(str(part))
    return max(1, chars // 4)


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
    # ``gate(attempt_index_1based, est_input_tokens) -> None`` invoked inside
    # the attempt loop immediately before each provider call; a raised
    # exception aborts the request (status failed, error_kind
    # "budget_exhausted" when the class name contains "Budget").
    attempt_gate: Any = None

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
        api_key = config.resolved_api_key()
        if not api_key and self._owns_http and not config.offline:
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
            http_client=self._http,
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
        temperature: float = 1.0,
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
        req_id = request_id or uuid.uuid4().hex
        deadline = time.monotonic() + (deadline_s or cfg.deadline_s)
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
        est_input_tokens = (
            _estimate_input_tokens(
                messages, response_format, tools, extra_body
            )
            if gate is not None
            else 0
        )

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
            for attempt in range(cap):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    deadline_hit = True
                    break
                rec.attempts += 1
                t_attempt = time.monotonic()
                if gate is not None:
                    # budget gate: runs inside the attempt loop immediately
                    # before the provider call; a raised exception aborts
                    # the whole request (never retried).
                    try:
                        gate(rec.attempts, est_input_tokens)
                    except Exception as e:  # noqa: BLE001 - gate aborts
                        rec.status = "failed"
                        rec.error_kind = (
                            "budget_exhausted"
                            if "Budget" in type(e).__name__
                            else classify_error(e)[1]
                        )
                        raise
                try:
                    # Client-side wait_for guarantees the attempt cannot hang
                    # past its budget even if the transport ignores per-request
                    # timeouts; the SDK timeout arg is kept for real transports.
                    response = await asyncio.wait_for(
                        self._client.chat.completions.create(
                            model=cfg.model,
                            messages=messages,  # type: ignore[arg-type]
                            response_format=response_format,
                            tools=tools,
                            tool_choice=tool_choice,
                            temperature=temperature,
                            # None means unset for these scalar optionals:
                            # translate to NOT_GIVEN so they stay absent
                            # from the request body (the SDK would
                            # serialize explicit None as null).
                            max_tokens=(
                                NOT_GIVEN
                                if max_tokens is None
                                else max_tokens
                            ),
                            top_p=NOT_GIVEN if top_p is None else top_p,
                            frequency_penalty=(
                                NOT_GIVEN
                                if frequency_penalty is None
                                else frequency_penalty
                            ),
                            presence_penalty=(
                                NOT_GIVEN
                                if presence_penalty is None
                                else presence_penalty
                            ),
                            stream=False,
                            timeout=min(attempt_timeout, remaining),
                            extra_body=(
                                None
                                if isinstance(extra_body, NotGiven)
                                else extra_body
                            ),
                        ),
                        timeout=min(attempt_timeout, remaining),
                    )
                    rec.service_s += time.monotonic() - t_attempt
                    self._group_limiter.on_success()
                    usage = getattr(response, "usage", None)
                    if usage is not None:
                        rec.input_tokens += int(usage.prompt_tokens or 0)
                        rec.output_tokens += int(usage.completion_tokens or 0)
                        details = getattr(
                            usage, "prompt_tokens_details", None
                        )
                        if details is not None:
                            rec.cached_input_tokens += int(
                                getattr(details, "cached_tokens", None) or 0
                            )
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
                    rec.status = "cancelled"
                    rec.error_kind = "cancelled"
                    raise
                except Exception as e:  # noqa: BLE001 - classified below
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
                    if sleep_s >= remaining:
                        deadline_hit = True
                        break
                    await asyncio.sleep(sleep_s)  # async backoff; cancellable

            if result is None and rec.status != "cancelled":
                rec.status = "failed"
                if last_error is not None and not deadline_hit:
                    raise last_error
                # the wall-clock budget (not the last attempt error) is
                # why this request failed — surface a deadline outcome
                rec.error_kind = "deadline_exceeded"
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
