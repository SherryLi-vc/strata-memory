"""Trusted-code registration, lazy construction and independent optional gates.

Factories are trusted application code, not agent input. They must not reenter
this registry. Rebuild the registry/restart to dispose cached model instances.
This is not a runtime request router or an in-flight authorization mechanism.
"""

from dataclasses import dataclass
from threading import Lock
from typing import Callable

from .contracts import Capability, CapabilityConfig, NullProvider

METHODS = {
    Capability.RERANKER: "rerank",
    Capability.DECISION: "decide",
    Capability.LLM: "generate_structured",
    Capability.PREDICTION: "predict",
}


@dataclass(frozen=True)
class Resolution:
    status: str
    reason_code: str
    provider: object


def _inactive(status, code):
    return Resolution(status, code, NullProvider(status, code))


class ProviderRegistry:
    def __init__(self):
        self._factories: dict[tuple[Capability, str], tuple[Callable, bool]] = {}
        self._cache: dict[tuple[Capability, CapabilityConfig], object] = {}
        self._lock = Lock()

    def register(self, capability, provider_name, factory, *, external=False):
        capability = Capability(capability)
        if not isinstance(provider_name, str) or not provider_name.strip() or provider_name == "none":
            raise ValueError("A non-reserved provider name is required")
        if not callable(factory) or type(external) is not bool:
            raise TypeError("A callable factory and boolean external flag are required")
        key = capability, provider_name
        with self._lock:
            if key in self._factories:
                raise ValueError("Provider already registered")
            self._factories[key] = factory, external

    def resolve(self, capability, config, *, allow_external=False):
        capability = Capability(capability)
        if not isinstance(config, CapabilityConfig) or type(allow_external) is not bool:
            raise TypeError("Typed configuration and boolean egress permission are required")
        # Never consult a factory, environment or cached instance while disabled.
        if not config.enabled:
            return _inactive("disabled", "DISABLED")
        if config.provider == "none" or not config.provider.strip():
            return _inactive("unavailable", "NOT_CONFIGURED")
        with self._lock:
            registered = self._factories.get((capability, config.provider))
            if registered is None:
                return _inactive("unsupported", "PROVIDER_UNREGISTERED")
            factory, external = registered
            # Permission must precede even a cache hit; prior consent is not current consent.
            if external and not allow_external:
                return _inactive("unavailable", "EGRESS_DENIED")
            key = capability, config
            if key not in self._cache:
                try:
                    provider = factory(config)
                    valid = not isinstance(provider, NullProvider) and callable(
                        getattr(provider, METHODS[capability], None)
                    )
                except Exception:
                    return _inactive("unavailable", "INITIALIZATION_FAILED")
                if not valid:
                    return _inactive("unavailable", "INVALID_PROVIDER")
                self._cache[key] = provider
            return Resolution("ready", "READY", self._cache[key])
