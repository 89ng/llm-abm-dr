"""LLM call statistics (M1 ownership).

Design notes (docs/handoff/tasks/M1_LLM_RUNTIME.md "API 层"):

- queue latency: wall time spent waiting for a concurrency permit;
- service latency: wall time inside provider HTTP attempts (sum across
  attempts, excluding client-side backoff);
- e2e latency: wall time of the whole ``complete()`` call including queue,
  attempts and backoff;
- counters: success / failed / cancelled, total attempts (retries derive),
  input/output tokens, cached input tokens (provider cache hits);
- p50/p95/p99 are computed on demand over the recorded latencies.

Records MUST NOT contain prompt text, message bodies or API keys. Debug
payloads go through an explicitly configured sink only.
"""
from __future__ import annotations

import json
import math
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional


@dataclass
class LLMCallRecord:
    """One logical request (queue + attempts) — no secrets, no prompts."""

    request_id: str
    endpoint: str  # base_url, no credentials
    model: str
    quota_group: str = ""
    status: str = "success"  # success | failed | cancelled
    attempts: int = 0  # incremented per provider call; 1 = no retry
    retries: int = 0
    queue_s: float = 0.0
    service_s: float = 0.0  # summed provider attempt latency
    e2e_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    # conservative input estimate passed to the attempt gate + which
    # estimator produced it ("" / 0 when no gate is configured)
    input_tokens_est: int = 0
    estimator: str = ""
    # provider's stop reason on success (choices[0].finish_reason)
    finish_reason: str | None = None
    error_kind: str | None = None  # e.g. http_429, timeout_error, cancelled
    error_status: int | None = None
    provider_options_sent: dict[str, Any] = field(default_factory=dict)
    # caller attribution labels (run_id/person/tick/stage) — populated by
    # the calling adapter, never by the client itself
    tags: dict[str, str] = field(default_factory=dict)
    wall_start_s: float = 0.0
    wall_end_s: float = 0.0


def percentile(values: Iterable[float], q: float) -> float | None:
    """Nearest-rank percentile; None for an empty sample."""
    data = sorted(v for v in values if v is not None)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    rank = math.ceil(q / 100.0 * len(data))
    rank = min(max(rank, 1), len(data))
    return data[rank - 1]


class LLMMetrics:
    """Thread-safe collector for LLMCallRecord entries."""

    def __init__(self) -> None:
        self._records: list[LLMCallRecord] = []
        self._lock = threading.Lock()

    def record(self, rec: LLMCallRecord) -> None:
        with self._lock:
            self._records.append(rec)

    def extend(self, recs: Iterable[LLMCallRecord]) -> None:
        with self._lock:
            self._records.extend(recs)

    @property
    def records(self) -> list[LLMCallRecord]:
        with self._lock:
            return list(self._records)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def summary(self) -> dict[str, Any]:
        """Aggregate counters and p50/p95/p99 latencies."""
        recs = self.records
        ok = [r for r in recs if r.status == "success"]
        failed = [r for r in recs if r.status == "failed"]
        cancelled = [r for r in recs if r.status == "cancelled"]

        def _lat(name: str) -> dict[str, Any]:
            vals = [getattr(r, name) for r in recs]
            return {
                "count": len(vals),
                "p50_s": percentile(vals, 50),
                "p95_s": percentile(vals, 95),
                "p99_s": percentile(vals, 99),
                "mean_s": (sum(vals) / len(vals)) if vals else None,
                "max_s": max(vals) if vals else None,
            }

        in_tok = sum(r.input_tokens for r in recs)
        out_tok = sum(r.output_tokens for r in recs)
        cached = sum(r.cached_input_tokens for r in recs)
        return {
            "calls": len(recs),
            "success": len(ok),
            "failed": len(failed),
            "cancelled": len(cancelled),
            "attempts_total": sum(r.attempts for r in recs),
            "retried_calls": sum(1 for r in recs if r.retries > 0),
            "error_kinds": _count_by(recs, "error_kind"),
            "queue_latency": _lat("queue_s"),
            "service_latency": _lat("service_s"),
            "e2e_latency": _lat("e2e_s"),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_input_tokens": cached,
            "cache_hit_ratio": (cached / in_tok) if in_tok else None,
        }


def _count_by(recs: list[LLMCallRecord], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in recs:
        v = getattr(r, key, None)
        if v is None:
            continue
        out[str(v)] = out.get(str(v), 0) + 1
    return out


class LLMMetricsSink:
    """Protocol-ish base class for metric record consumers."""

    def record(self, rec: LLMCallRecord) -> None:  # pragma: no cover
        raise NotImplementedError


class JsonlMetricsSink(LLMMetricsSink):
    """Append-only JSONL sink for per-call records (controlled path)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, rec: LLMCallRecord) -> None:
        line = json.dumps(asdict(rec), ensure_ascii=False, sort_keys=True)
        with self._lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


class FanoutSink(LLMMetricsSink):
    """Forward records to several sinks (e.g. metrics + JSONL)."""

    def __init__(self, *sinks: LLMMetricsSink | LLMMetrics) -> None:
        self._sinks = sinks

    def record(self, rec: LLMCallRecord) -> None:
        for s in self._sinks:
            s.record(rec)
