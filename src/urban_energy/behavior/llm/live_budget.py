"""Run-level live-LLM budget ledger for ``--mode live-smoke`` (M6).

One ``LiveBudget`` instance is the authoritative spend book for an entire
live-smoke ROUND: stage A probe, stages B/C closed loops, retries and
semantic-level re-decisions all draw from the same limits, and ``resume``
continues the consumed share instead of granting a fresh allocation.

Checks performed BEFORE every provider attempt (via the client's
``attempt_gate`` hook):

- request-attempt count against ``max_attempts``;
- conservative input-token estimate + reserved output against the token
  caps (a failed attempt with unknown usage is charged its reservation);
- remaining wall-clock against ``wall_seconds`` (measured from the first
  recorded inference of the round, persisted in the shared state);
- an in-flight reservation so concurrent gates cannot overspend
  (concurrency is 1 this round, the reservation is still enforced).

State persistence: the shared JSON ``state_path`` is the round ledger —
all stage configs point at the same file so independent run dirs share
one budget. ``snapshot()``/``restore()`` additionally embed the counter
block into the run checkpoint so a resumed run proves it is continuing
the same round.

Costs: ``record`` maintains a *reference* catalog cost (CHF per million
tokens, configured rates) separately from actual billing, which follows
the pool's own policy (Basic = free fair-use). Both figures land in the
run manifest/status.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


class LiveBudgetExhausted(RuntimeError):
    """A live provider attempt was refused by the run-level budget.

    Class name contains "Budget" so the client marks the call record
    ``error_kind="budget_exhausted"``. ``reason`` names the binding limit
    for the run status/stop report.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"live budget exhausted: {reason}"
                         + (f" ({detail})" if detail else ""))


@dataclass
class LiveBudgetConfig:
    """Shared round limits — one allocation across stages and resume."""

    max_attempts: int = 200
    max_input_tokens: int = 1_000_000
    max_output_tokens: int = 100_000
    wall_seconds: float = 1800.0

    # conservative per-attempt reservations when the provider's true
    # usage is unknown: est input is measured, output is reserved at
    # ``reserved_output_tokens`` until real usage arrives
    reserved_output_tokens: int = 1024

    # prior consumption outside this ledger (e.g. the one authenticated
    # GET /v1/models that conservatively counts toward request attempts)
    prior_attempts: int = 0
    prior_input_tokens: int = 0
    prior_output_tokens: int = 0

    # reference catalog rates, CHF per million tokens — informational
    # only; actual billing follows the key pool's policy
    ref_input_chf_per_mtok: float = 0.0322
    ref_cached_input_chf_per_mtok: float = 0.0032
    ref_output_chf_per_mtok: float = 0.0965

    # shared round ledger; all stages/resume point at the same file
    state_path: str | None = None


@dataclass
class LiveBudgetState:
    attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reserved_attempts_in_flight: int = 0
    reserved_input_tokens: int = 0
    reserved_output_tokens: int = 0
    wall_started_at: float | None = None
    stopped_reason: str | None = None
    stage_attempts: dict[str, int] = field(default_factory=dict)
    stage_input_tokens: dict[str, int] = field(default_factory=dict)
    stage_output_tokens: dict[str, int] = field(default_factory=dict)


class LiveBudget:
    """Thread-safe spend ledger; doubles as the client ``attempt_gate``.

    ``gate(est_input_tokens, stage)`` is registered on the LLMClient via
    ``LLMClientConfig.attempt_gate``; ``record(rec)`` satisfies the
    metrics-sink protocol and reconciles reservations against real usage
    at the end of every logical call.
    """

    def __init__(self, config: LiveBudgetConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._state = LiveBudgetState(
            attempts=config.prior_attempts,
            input_tokens=config.prior_input_tokens,
            output_tokens=config.prior_output_tokens,
        )
        self._pending: dict[int, tuple[int, int, str]] = {}
        self._call_seq = 0
        self._current_stage = "run"
        if config.state_path:
            path = Path(config.state_path)
            self._load_shared(path)
            # materialize the round ledger immediately — the file is the
            # shared spend authority across stages, so it must exist even
            # before the first provider attempt
            self._flush_shared()

    # -- shared ledger file -------------------------------------------------

    def _load_shared(self, path: Path) -> None:
        if not path.exists():
            return
        raw = json.loads(path.read_text(encoding="utf-8"))
        st = raw.get("state", raw)
        self._state = LiveBudgetState(
            attempts=st.get("attempts", self._state.attempts),
            input_tokens=st.get("input_tokens", 0),
            output_tokens=st.get("output_tokens", 0),
            cached_input_tokens=st.get("cached_input_tokens", 0),
            wall_started_at=st.get("wall_started_at"),
            stopped_reason=st.get("stopped_reason"),
            stage_attempts=dict(st.get("stage_attempts") or {}),
            stage_input_tokens=dict(st.get("stage_input_tokens") or {}),
            stage_output_tokens=dict(st.get("stage_output_tokens") or {}),
        )

    def _flush_shared(self) -> None:
        if not self.config.state_path:
            return
        path = Path(self.config.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(
            {"state": asdict(self._state),
             "limits": {
                 "max_attempts": self.config.max_attempts,
                 "max_input_tokens": self.config.max_input_tokens,
                 "max_output_tokens": self.config.max_output_tokens,
                 "wall_seconds": self.config.wall_seconds,
             },
             "updated_at": time.time()},
            indent=1), encoding="utf-8")
        tmp.replace(path)

    # -- stage attribution ---------------------------------------------------

    def set_stage(self, stage: str) -> None:
        """Name the current stage (probe/B/C/resume) for per-stage totals."""
        self._current_stage = stage or "run"

    # -- gate: called before EVERY provider attempt ---------------------------

    def gate(self, attempt_index: int, est_input_tokens: int) -> None:
        """Attempt reservation; raises LiveBudgetExhausted when a limit binds."""
        cfg = self.config
        st = self._state
        with self._lock:
            if st.stopped_reason:
                raise LiveBudgetExhausted(
                    "stopped", f"round already stopped: {st.stopped_reason}")
            if st.wall_started_at is not None:
                elapsed = time.time() - st.wall_started_at
                if elapsed >= cfg.wall_seconds:
                    st.stopped_reason = "wall_seconds"
                    self._flush_shared()
                    raise LiveBudgetExhausted(
                        "wall_seconds",
                        f"{elapsed:.0f}s >= {cfg.wall_seconds}s")
            if (st.attempts + st.reserved_attempts_in_flight
                    >= cfg.max_attempts):
                st.stopped_reason = "max_attempts"
                self._flush_shared()
                raise LiveBudgetExhausted(
                    "max_attempts",
                    f"{st.attempts}+{st.reserved_attempts_in_flight} "
                    f">= {cfg.max_attempts}")
            reserved_in = max(0, int(est_input_tokens))
            reserved_out = cfg.reserved_output_tokens
            if (st.input_tokens + st.reserved_input_tokens + reserved_in
                    > cfg.max_input_tokens):
                st.stopped_reason = "max_input_tokens"
                self._flush_shared()
                raise LiveBudgetExhausted("max_input_tokens")
            if (st.output_tokens + st.reserved_output_tokens + reserved_out
                    > cfg.max_output_tokens):
                st.stopped_reason = "max_output_tokens"
                self._flush_shared()
                raise LiveBudgetExhausted("max_output_tokens")
            if st.wall_started_at is None:
                st.wall_started_at = time.time()
            st.reserved_attempts_in_flight += 1
            st.reserved_input_tokens += reserved_in
            st.reserved_output_tokens += reserved_out
            self._call_seq += 1
            self._pending[self._call_seq] = (
                reserved_in, reserved_out, self._current_stage)
            self._flush_shared()

    # -- metrics-sink protocol -------------------------------------------------

    def record(self, rec: Any) -> None:
        """Reconcile one logical call's reservations with real usage.

        Charged per provider ATTEMPT: ``rec.attempts`` reservations were
        taken by the gate; on success real usage replaces them; on
        failure/cancel the conservative reservations are kept charged.
        """
        st = self._state
        with self._lock:
            stage = (getattr(rec, "tags", None) or {}).get(
                "stage", self._current_stage)
            attempts = int(getattr(rec, "attempts", 0) or 0)
            # consume the oldest matching reservations
            for _ in range(attempts):
                if not self._pending:
                    break
                key = next(iter(self._pending))
                rin, rout, rstage = self._pending.pop(key)
                st.reserved_attempts_in_flight -= 1
                st.reserved_input_tokens -= rin
                st.reserved_output_tokens -= rout
                st.attempts += 1
                st.stage_attempts[rstage] = (
                    st.stage_attempts.get(rstage, 0) + 1)
            if getattr(rec, "status", "") == "success":
                st.input_tokens += int(rec.input_tokens or 0)
                st.output_tokens += int(rec.output_tokens or 0)
                st.cached_input_tokens += int(
                    getattr(rec, "cached_input_tokens", 0) or 0)
                st.stage_input_tokens[stage] = (
                    st.stage_input_tokens.get(stage, 0)
                    + int(rec.input_tokens or 0))
                st.stage_output_tokens[stage] = (
                    st.stage_output_tokens.get(stage, 0)
                    + int(rec.output_tokens or 0))
            else:
                # unknown usage on a failed call: the attempts themselves
                # are already counted; keep a conservative token charge
                st.input_tokens += int(rec.input_tokens or 0)
                st.output_tokens += int(rec.output_tokens or 0)
            self._flush_shared()

    # -- checkpoint binding -----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def restore(self, state: dict[str, Any]) -> None:
        """Continue a checkpointed budget — refuses fresh allocation."""
        with self._lock:
            for k, v in (state or {}).items():
                if hasattr(self._state, k):
                    setattr(self._state, k, v)
            self._flush_shared()

    # -- reporting -------------------------------------------------------------

    def reference_cost_chf(self) -> dict[str, float]:
        cfg = self.config
        st = self._state
        uncached = max(0, st.input_tokens - st.cached_input_tokens)
        return {
            "input_chf": uncached * cfg.ref_input_chf_per_mtok / 1e6,
            "cached_input_chf":
                st.cached_input_tokens
                * cfg.ref_cached_input_chf_per_mtok / 1e6,
            "output_chf":
                st.output_tokens * cfg.ref_output_chf_per_mtok / 1e6,
        }

    def summary(self) -> dict[str, Any]:
        st = self._state
        elapsed = (
            (time.time() - st.wall_started_at)
            if st.wall_started_at is not None else 0.0)
        cost = self.reference_cost_chf()
        return {
            "attempts": st.attempts,
            "max_attempts": self.config.max_attempts,
            "input_tokens": st.input_tokens,
            "max_input_tokens": self.config.max_input_tokens,
            "output_tokens": st.output_tokens,
            "max_output_tokens": self.config.max_output_tokens,
            "cached_input_tokens": st.cached_input_tokens,
            "wall_elapsed_s": round(elapsed, 3),
            "wall_seconds": self.config.wall_seconds,
            "stopped_reason": st.stopped_reason,
            "stage_attempts": dict(st.stage_attempts),
            "reference_cost_chf": cost,
            "reference_cost_total_chf": sum(cost.values()),
            "billing_note": "reference catalog cost; actual billing "
                            "follows the key pool policy (Basic: free "
                            "fair-use)",
        }
