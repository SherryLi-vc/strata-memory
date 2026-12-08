"""Opt-in model infrastructure; importing this package loads no model clients."""

from .contracts import (
    Capability,
    CapabilityConfig,
    CapabilityResult,
    DecisionProvider,
    LLMProvider,
    NullProvider,
    PredictiveProvider,
    RerankerProvider,
)
from .registry import ProviderRegistry, Resolution

__all__ = [
    "Capability",
    "CapabilityConfig",
    "CapabilityResult",
    "DecisionProvider",
    "LLMProvider",
    "NullProvider",
    "PredictiveProvider",
    "RerankerProvider",
    "ProviderRegistry",
    "Resolution",
]
