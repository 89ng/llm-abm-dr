"""LLM call telemetry: latency percentiles, retries, tokens, cache hits.

Records never contain prompt contents or API keys. Full request/response
payloads may only be written to an explicitly configured debug sink.
"""
from .metrics import (
    LLMCallRecord,
    LLMMetrics,
    LLMMetricsSink,
    JsonlMetricsSink,
    percentile,
)

__all__ = [
    "LLMCallRecord",
    "LLMMetrics",
    "LLMMetricsSink",
    "JsonlMetricsSink",
    "percentile",
]
