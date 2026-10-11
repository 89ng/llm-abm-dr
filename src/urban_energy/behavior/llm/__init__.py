"""LLM resident chain: reliable API client + contract-native comfort policy."""
from .client import (
    ConcurrencyLimiter,
    LLMClient,
    LLMClientConfig,
    LLMDeadlineExceededError,
    LLMQueueTimeoutError,
    LLMResult,
    RetryPolicy,
    classify_error,
    quota_group_key,
)
from .policy import (
    ComfortPolicyConfig,
    LLMResidentPolicy,
    PromptRenderError,
)

__all__ = [
    "ConcurrencyLimiter",
    "LLMClient",
    "LLMClientConfig",
    "LLMDeadlineExceededError",
    "LLMQueueTimeoutError",
    "LLMResult",
    "RetryPolicy",
    "classify_error",
    "quota_group_key",
    "ComfortPolicyConfig",
    "LLMResidentPolicy",
    "PromptRenderError",
]
