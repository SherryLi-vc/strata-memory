"""Optional model contracts. Model results never imply authority to change facts."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol


class Capability(str, Enum):
    RERANKER = "reranker"
    DECISION = "decision"
    LLM = "llm"
    PREDICTION = "prediction"


@dataclass(frozen=True)
class CapabilityConfig:
    enabled: bool = False
    provider: str = "none"
    model: str = ""
    revision: str = ""
    endpoint: str = ""

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise TypeError("enabled must be boolean")
        for field in ("provider", "model", "revision", "endpoint"):
            if not isinstance(getattr(self, field), str):
                raise TypeError("Capability configuration fields must be strings")


@dataclass(frozen=True)
class CapabilityResult:
    """An inert result, not a prediction or fabricated relevance score."""

    status: str
    reason_code: str
    items: tuple = ()

    def __post_init__(self):
        if self.status not in {"disabled", "unsupported", "unavailable"} or self.items != ():
            raise ValueError("Null results cannot claim model availability or outputs")
        if not isinstance(self.reason_code, str) or not self.reason_code:
            raise ValueError("Null results require a reason code")


class RerankerProvider(Protocol):
    async def rerank(self, query: str, candidates: Sequence[Mapping[str, Any]], top_n: int) -> Any: ...


class DecisionProvider(Protocol):
    async def decide(self, request: Mapping[str, Any]) -> Any: ...


class LLMProvider(Protocol):
    async def generate_structured(self, request: Mapping[str, Any]) -> Any: ...


class PredictiveProvider(Protocol):
    async def predict(self, request: Mapping[str, Any]) -> Any: ...


@dataclass(frozen=True)
class NullProvider:
    status: str = "disabled"
    reason_code: str = "DISABLED"

    def __post_init__(self):
        CapabilityResult(self.status, self.reason_code)

    def _result(self):
        return CapabilityResult(self.status, self.reason_code)

    async def rerank(self, query, candidates, top_n):
        return self._result()

    async def decide(self, request):
        return self._result()

    async def generate_structured(self, request):
        return self._result()

    async def predict(self, request):
        return self._result()
