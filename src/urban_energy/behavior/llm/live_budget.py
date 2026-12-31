"""Run-level live-LLM budget ledger for ``--mode live-smoke`` (M6).

One ``LiveBudget`` instance is the authoritative spend book for an entire
live-smoke ROUND: stage A probe, stages B/C closed loops, retries and
semantic-level re-decisions all draw from the same limits, and ``resume``
continues the consumed share instead of granting a fresh allocation.

Per-attempt ledger
------------------
Accounting is organized around ATTEMPT records, not logical calls. The
client's ``attempt_gate`` hook calls :meth:`LiveBudget.gate` immediately
before every provider send; the gate runs the pre-checks and durably
persists an ``in_flight`` ledger entry (durable reservation) BEFORE
returning a stable attempt id. The client's ``attempt_settle`` hook then
calls :meth:`LiveBudget.settle_attempt` with the outcome:

- ``status="ok"`` charges the provider-reported usage (falling back to
  the reservation when usage is missing — a send without accountable
  usage is still billable);
- ``status in {"failed","cancelled","unknown"}`` keeps the CONSERVATIVE
  charge (est input + reserved output) permanently: the provider may
  have consumed the call even when the client never saw a response.

Checks performed by ``gate`` BEFORE every provider attempt:

- request-attempt count against ``max_attempts`` (sent + in-flight);
- conservative input-token estimate + the reserved output bound against
  the token caps;
- remaining wall-clock against ``wall_seconds`` (measured from the first
  gated attempt of the round, persisted in the shared state so reloads
  and stage switches do not restart the clock);
- the output bound itself: ``reserved_output_tokens`` is the request's
  actual ``max_tokens`` when the caller supplies one; otherwise the
  configured ``default_output_ceiling`` applies (a declared bound that
  also covers reasoning tokens the service bills as output). When
  NEITHER exists the request is refused with
  ``LiveBudgetExhausted("output_bound_unknown")`` — an unbounded
  generation is never sent. A reservation is never silently clamped: if
  it exceeds the remaining output budget the attempt is refused.

Crash semantics: the shared JSON ``state_path`` is the round ledger —
all stage configs point at the same file so independent run dirs share
one budget, persisted atomically (tmp + replace) after every mutation.
On load, any persisted ``in_flight`` attempt is settled CONSERVATIVELY
as ``crashed_in_flight`` (reservation becomes the charge), so a crash
between send and settle can never re-grant attempts or tokens. A corrupt
state file raises — a fresh full budget is never silently issued.
``snapshot()``/``restore()`` embed the counter block into the run
checkpoint so a resumed run proves it is continuing the same round;
``restore`` merges with ``max()`` on counters — never regresses spend.

Costs: the ledger tracks *token accountability*; ``reference_cost_chf``
maintains a *reference* catalog cost (CHF per million tokens, configured
rates) separately from actual billing, which follows the pool's own
policy (Basic = free fair-use). Both figures land in the run
manifest/status.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ...telemetry.llm.metrics import LLMMetricsSink

# History bound in memory and on disk. Live reservations are never evicted.
_LEDGER_KEEP = 500
# diagnostic metrics records kept in memory (never persisted)
_SINK_RECORDS_KEEP = 200

_SETTLE_STATUSES = frozenset(
    {"ok", "failed", "cancelled", "unknown", "crashed_in_flight"}
)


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
    """Shared round limits — one allocation across stages and resume.

    Budget layering (M6): attempt and wall-clock limits are HARD gates;
    token limits are HARD only when ``enforce_tokens`` is set — the agreed
    first-round RCP Basic smoke treats 1M-input/100k-output as MONITORING
    thresholds (``enforce_tokens: false``) while keeping the 200-attempt /
    1800 s envelope enforced. Formal multi-agent experiments declare their
    own independent limits — they never inherit the smoke envelope — and
    may pass ``max_attempts=None`` / ``wall_seconds=None`` for unlimited.
    """

    max_attempts: int | None = 200
    max_input_tokens: int = 1_000_000
    max_output_tokens: int = 100_000
    wall_seconds: float | None = 1800.0

    # False => token thresholds are monitoring-only: the ledger still
    # tracks/reserves them and reports crossings, but the gate never
    # refuses on token grounds. Attempt/wall limits and the unbounded-
    # generation refusal are unaffected.
    enforce_tokens: bool = True

    # declared output bound used when a request carries no max_tokens of
    # its own — a LOCAL ledger reservation estimate, never injected into
    # the wire request and NOT a provider-side cap; must cover reasoning
    # tokens too (services bill them as output). None + no per-request
    # bound => the gate refuses with "output_bound_unknown" (unbounded
    # generation is never sent).
    default_output_ceiling: int | None = None

    # DEPRECATED: former fixed per-attempt output reservation. Still
    # accepted (wiring/config compat) and feeds the effective output
    # ceiling when ``default_output_ceiling`` is unset.
    reserved_output_tokens: int | None = None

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

    def effective_output_ceiling(self) -> int | None:
        """Fallback output bound when a request carries no max_tokens."""
        if self.default_output_ceiling is not None:
            return self.default_output_ceiling
        return self.reserved_output_tokens


@dataclass
class LiveBudgetState:
    attempts: int = 0  # SENT attempts (incl. prior); gate refusals excluded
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
    attempt_seq: int = 0  # persisted id counter — unique across reloads
    attempt_ledger: list[dict[str, Any]] = field(default_factory=list)


class LiveBudget(LLMMetricsSink):
    """Thread-safe per-attempt spend ledger; the client budget hooks.

    ``gate`` is registered as ``LLMClientConfig.attempt_gate``,
    ``settle_attempt`` as ``attempt_settle`` and ``wall_remaining_s`` as
    ``wall_clock``. ``record(rec)`` satisfies the metrics-sink protocol
    (``metrics=budget`` fanout) but deliberately does NOT move counters —
    settlement is the authority; the record is only kept for diagnostics.
    """

    def __init__(self, config: LiveBudgetConfig, *, exclusive: bool = False) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._state = LiveBudgetState(
            attempts=config.prior_attempts,
            input_tokens=config.prior_input_tokens,
            output_tokens=config.prior_output_tokens,
        )
        self._sink_records: list[Any] = []
        self._current_stage = "run"
        self._lease = None
        if config.state_path:
            path = Path(config.state_path)
            if exclusive:
                import fcntl

                path.parent.mkdir(parents=True, exist_ok=True)
                self._lease = path.with_suffix(path.suffix + ".lock").open("a")
                try:
                    fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    self.close()
                    raise ValueError("Another live shard owns this budget ledger") from exc
            self._load_shared(path)
            # materialize the round ledger immediately — the file is the
            # shared spend authority across stages, so it must exist even
            # before the first provider attempt
            self._flush_shared()

    def close(self) -> None:
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    # -- shared ledger file -------------------------------------------------

    def _load_shared(self, path: Path) -> None:
        if not path.exists():
            return  # first start of the round: fresh allocation
        raw = json.loads(path.read_text(encoding="utf-8"))  # raises on corrupt
        st = raw.get("state", raw)
        self._state = LiveBudgetState(
            attempts=int(st.get("attempts", self._state.attempts)),
            input_tokens=int(st.get("input_tokens", 0)),
            output_tokens=int(st.get("output_tokens", 0)),
            cached_input_tokens=int(st.get("cached_input_tokens", 0)),
            wall_started_at=st.get("wall_started_at"),
            stopped_reason=st.get("stopped_reason"),
            stage_attempts=dict(st.get("stage_attempts") or {}),
            stage_input_tokens=dict(st.get("stage_input_tokens") or {}),
            stage_output_tokens=dict(st.get("stage_output_tokens") or {}),
            attempt_seq=int(st.get("attempt_seq", 0)),
            attempt_ledger=[
                dict(e) for e in (st.get("attempt_ledger") or [])
            ],
        )
        # crash recovery: attempts persisted as in_flight were possibly
        # consumed by the provider — settle them CONSERVATIVELY so a
        # crash can never re-grant attempts or tokens
        for entry in self._state.attempt_ledger:
            if entry.get("status") == "in_flight":
                self._settle_entry(entry, "crashed_in_flight")
        self._recompute_reservations()

    def _flush_shared(self) -> None:
        """Bound history after every mutation, even for memory-only budgets."""
        ledger = self._state.attempt_ledger
        excess = len(ledger) - _LEDGER_KEEP
        if excess > 0:
            # A slow request can predate the entire retained history. Slicing
            # the tail would lose its settlement handle and crash reservation.
            keep = []
            for entry in ledger:
                if excess and entry["status"] != "in_flight":
                    excess -= 1
                else:
                    keep.append(entry)
            self._state.attempt_ledger = keep
        if not self.config.state_path:
            return
        path = Path(self.config.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        # Under the ledger lock JSON can serialize the state directly. Avoid
        # recursively copying the entire history twice per provider send.
        tmp.write_text(json.dumps(
            {"state": vars(self._state),
             "limits": {
                 "max_attempts": self.config.max_attempts,
                 "max_input_tokens": self.config.max_input_tokens,
                 "max_output_tokens": self.config.max_output_tokens,
                 "wall_seconds": self.config.wall_seconds,
             },
             "updated_at": time.time()},
            separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)

    # -- ledger internals ----------------------------------------------------

    def _recompute_reservations(self) -> None:
        """Reserved counters = sum over still-in-flight ledger entries."""
        st = self._state
        st.reserved_attempts_in_flight = 0
        st.reserved_input_tokens = 0
        st.reserved_output_tokens = 0
        for entry in st.attempt_ledger:
            if entry.get("status") != "in_flight":
                continue
            st.reserved_attempts_in_flight += 1
            st.reserved_input_tokens += int(
                entry.get("est_input_tokens", 0))
            st.reserved_output_tokens += int(
                entry.get("reserved_output_tokens", 0))

    def _settle_entry(
        self,
        entry: dict[str, Any],
        status: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int = 0,
    ) -> None:
        """Charge one in-flight attempt and move it to its final status.

        ``ok`` charges reported usage (reservation as fallback when the
        provider did not report); every other status keeps the
        conservative reservation as the permanent charge.
        """
        st = self._state
        res_in = int(entry.get("est_input_tokens", 0))
        res_out = int(entry.get("reserved_output_tokens", 0))
        if status == "ok":
            charge_in = res_in if input_tokens is None else int(input_tokens)
            charge_out = (
                res_out if output_tokens is None else int(output_tokens))
            cached = int(cached_input_tokens or 0)
        else:
            # unknown usage is billed at the reservation — a failed or
            # cancelled send may still have been consumed provider-side
            charge_in, charge_out, cached = res_in, res_out, 0
        entry["status"] = status
        entry["settled_at"] = time.time()
        entry["input_tokens"] = charge_in
        entry["output_tokens"] = charge_out
        entry["cached_input_tokens"] = cached
        st.attempts += 1
        st.input_tokens += charge_in
        st.output_tokens += charge_out
        st.cached_input_tokens += cached
        stage = entry.get("stage") or self._current_stage
        st.stage_attempts[stage] = st.stage_attempts.get(stage, 0) + 1
        st.stage_input_tokens[stage] = (
            st.stage_input_tokens.get(stage, 0) + charge_in)
        st.stage_output_tokens[stage] = (
            st.stage_output_tokens.get(stage, 0) + charge_out)

    def _find_entry(self, attempt_id: str) -> dict[str, Any] | None:
        for entry in reversed(self._state.attempt_ledger):
            if entry.get("attempt_id") == attempt_id:
                return entry
        return None

    def _refuse(self, reason: str, detail: str = "") -> None:
        """Exhaustion refusal: the round is stopped and persisted."""
        self._state.stopped_reason = reason
        self._flush_shared()
        raise LiveBudgetExhausted(reason, detail)

    # -- stage attribution ---------------------------------------------------

    def set_stage(self, stage: str) -> None:
        """Name the current stage (probe/B/C/resume) for per-stage totals."""
        self._current_stage = stage or "run"

    # -- gate: called before EVERY provider attempt ---------------------------

    def gate(
        self,
        attempt_index: int,
        est_input_tokens: int,
        reserved_output_tokens: int | None = None,
    ) -> str:
        """Pre-check + durable reservation; returns a stable attempt id.

        Raises :class:`LiveBudgetExhausted` on refusal — refused
        pre-checks never count as sent attempts and never touch the wire.
        On success the attempt is persisted ``in_flight`` BEFORE the id
        returns, so a crash cannot re-grant it.
        """
        cfg = self.config
        st = self._state
        with self._lock:
            if st.stopped_reason:
                raise LiveBudgetExhausted(
                    "stopped", f"round already stopped: {st.stopped_reason}")
            if st.wall_started_at is not None and cfg.wall_seconds \
                    is not None:
                elapsed = time.time() - st.wall_started_at
                if elapsed >= cfg.wall_seconds:
                    self._refuse(
                        "wall_seconds",
                        f"{elapsed:.0f}s >= {cfg.wall_seconds}s")
            # the output bound: the request's own max_tokens wins, else
            # the configured ceiling; NEITHER => never send unbounded.
            # (Request/config error — does not stop the round.)
            bound = reserved_output_tokens
            if bound is None:
                bound = cfg.effective_output_ceiling()
            if bound is None:
                raise LiveBudgetExhausted(
                    "output_bound_unknown",
                    "request has no max_tokens and "
                    "LiveBudgetConfig.default_output_ceiling is unset")
            bound = int(bound)
            if bound < 0:
                raise LiveBudgetExhausted(
                    "output_bound_unknown",
                    f"negative output bound {bound}")
            if (cfg.max_attempts is not None
                    and st.attempts + st.reserved_attempts_in_flight
                    >= cfg.max_attempts):
                self._refuse(
                    "max_attempts",
                    f"{st.attempts}+{st.reserved_attempts_in_flight} "
                    f">= {cfg.max_attempts}")
            reserved_in = max(0, int(est_input_tokens))
            if cfg.enforce_tokens:
                if (st.input_tokens + st.reserved_input_tokens
                        + reserved_in > cfg.max_input_tokens):
                    self._refuse("max_input_tokens")
                # the reservation must FIT — never clamp the caller's bound
                if (st.output_tokens + st.reserved_output_tokens + bound
                        > cfg.max_output_tokens):
                    remaining = cfg.max_output_tokens - st.output_tokens - st.reserved_output_tokens
                    self._refuse(
                        "max_output_tokens", f"reserved {bound} > remaining {remaining}")
            if st.wall_started_at is None:
                st.wall_started_at = time.time()
            st.attempt_seq += 1
            attempt_id = f"att-{st.attempt_seq:06d}"
            st.attempt_ledger.append({
                "attempt_id": attempt_id,
                "attempt_index": int(attempt_index),
                "stage": self._current_stage,
                "status": "in_flight",
                "est_input_tokens": reserved_in,
                "reserved_output_tokens": bound,
                "token_limits_mode": (
                    "enforce" if cfg.enforce_tokens else "monitor"),
                "gated_at": time.time(),
            })
            st.reserved_attempts_in_flight += 1
            st.reserved_input_tokens += reserved_in
            st.reserved_output_tokens += bound
            self._flush_shared()
            return attempt_id

    # -- settle: called after EVERY attempt outcome ----------------------------

    def settle_attempt(
        self,
        attempt_id: str,
        status: str,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int = 0,
    ) -> None:
        """Settle a gated attempt; settlement is the accounting authority.

        ``status`` is ``"ok"`` (charge reported usage, reservation as
        fallback), or ``"failed"``/``"cancelled"``/``"unknown"`` (keep the
        conservative reservation as the permanent charge). Unknown
        attempt ids and double settles are ignored (idempotent).
        """
        if status not in _SETTLE_STATUSES:
            raise ValueError(f"unknown settle status {status!r}")
        with self._lock:
            entry = self._find_entry(attempt_id)
            if entry is None or entry.get("status") != "in_flight":
                return
            self._settle_entry(
                entry, status,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
            )
            self._recompute_reservations()
            self._flush_shared()

    # -- round wall clock ------------------------------------------------------

    def wall_remaining_s(self) -> float | None:
        """Wall-clock seconds left; ``None`` until the first gated attempt.

        ``wall_started_at`` is persisted in the shared state, so reloads
        and stage switches share — and never reset — the round clock.
        """
        with self._lock:
            if (self._state.wall_started_at is None
                    or self.config.wall_seconds is None):
                return None
            return self.config.wall_seconds - (
                time.time() - self._state.wall_started_at)

    # -- metrics-sink protocol -------------------------------------------------

    def record(self, rec: Any) -> None:
        """Keep logical-call diagnostics. Only attempt hooks and crash recovery settle usage."""
        with self._lock:
            self._sink_records.append(rec)
            del self._sink_records[:-_SINK_RECORDS_KEEP]

    # -- checkpoint binding -----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def restore(self, state: dict[str, Any]) -> None:
        """Continue a checkpointed budget — merges, never regresses.

        Counters take ``max(current, incoming)``; ``wall_started_at``
        keeps the EARLIEST start (most elapsed); a stopped round stays
        stopped; stage dicts merge per key; ledger entries merge by id
        preferring settled over in-flight.
        """
        with self._lock:
            incoming = dict(state or {})
            st = self._state
            previous_seq = st.attempt_seq
            for key in ("attempts", "input_tokens", "output_tokens",
                        "cached_input_tokens", "attempt_seq"):
                val = incoming.get(key)
                if val is not None:
                    setattr(st, key, max(int(getattr(st, key)), int(val)))
            ws = incoming.get("wall_started_at")
            if ws is not None:
                st.wall_started_at = (
                    ws if st.wall_started_at is None
                    else min(st.wall_started_at, ws))
            if st.stopped_reason is None and incoming.get("stopped_reason"):
                st.stopped_reason = incoming["stopped_reason"]
            for key in ("stage_attempts", "stage_input_tokens",
                        "stage_output_tokens"):
                cur = getattr(st, key)
                for sk, sv in (incoming.get(key) or {}).items():
                    cur[sk] = max(cur.get(sk, 0), int(sv))
            existing = {e.get("attempt_id"): e
                        for e in st.attempt_ledger}
            for e in incoming.get("attempt_ledger") or []:
                aid = e.get("attempt_id")
                if aid is None:
                    continue
                cur = existing.get(aid)
                if cur is None:
                    # Pruning never drops a live attempt. An older checkpoint
                    # must not resurrect an already charged, evicted reservation.
                    seq = str(aid).removeprefix("att-")
                    if seq.isdecimal() and int(seq) <= previous_seq:
                        continue
                    new = dict(e)
                    st.attempt_ledger.append(new)
                    existing[aid] = new
                elif (cur.get("status") == "in_flight"
                        and e.get("status") != "in_flight"):
                    cur.clear()
                    cur.update(e)
            # a restored in-flight attempt stays reserved (conservative);
            # its charge lands when it settles or on the next reload
            self._recompute_reservations()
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
            "token_limits_mode": (
                "enforce" if self.config.enforce_tokens else "monitor"),
            "stopped_reason": st.stopped_reason,
            "stage_attempts": dict(st.stage_attempts),
            "reference_cost_chf": cost,
            "reference_cost_total_chf": sum(cost.values()),
            "billing_note": "reference catalog cost; actual billing "
                            "follows the key pool policy (Basic: free "
                            "fair-use)",
        }
