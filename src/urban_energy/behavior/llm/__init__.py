"""LLM resident chain: reliable API client + contract-native comfort policy."""
from .client import (
    ConcurrencyLimiter,
    LLMClient,
    LLMClientConfig,
    LLMDeadlineExceededError,
    LLMMissingAPIKeyError,
    LLMQueueTimeoutError,
    LLMResult,
    RetryPolicy,
    classify_error,
    quota_group_key,
)
from .persona import (
    PersonaConfig,
    PersonaLibrary,
    load_personas,
    render_persona_block,
    revise_biography,
)
from .policy import (
    ComfortPolicyConfig,
    LLMResidentPolicy,
    PersonaConsistencyError,
    PromptRenderError,
)

__all__ = [
    "ConcurrencyLimiter",
    "LLMClient",
    "LLMClientConfig",
    "LLMDeadlineExceededError",
    "LLMMissingAPIKeyError",
    "LLMQueueTimeoutError",
    "LLMResult",
    "RetryPolicy",
    "classify_error",
    "quota_group_key",
    "PersonaConfig",
    "PersonaLibrary",
    "load_personas",
    "render_persona_block",
    "revise_biography",
    "ComfortPolicyConfig",
    "LLMResidentPolicy",
    "PersonaConsistencyError",
    "PromptRenderError",
]
