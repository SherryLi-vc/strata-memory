"""Trusted-code registration, lazy construction and independent optional gates.

Factories are trusted application code, not agent input. They must not reenter
this registry. Rebuild the registry/restart to dispose cached model instances.
This is not a runtime request router or an in-flight authorization mechanism.
"""

from dataclasses import dataclass
from threading import Lock
from types import FunctionType
from typing import Callable

from .contracts import Capability, CapabilityConfig, CapabilityResult, NullProvider
from .decision_health import DecisionHealth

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
    @classmethod
    def from_settings(cls, settings):
        from .configuration import Settings

        if type(settings) is not Settings:
            raise TypeError("Settings required")
        return cls(
            decision_limit=settings.decision.max_inflight,
            llm_limit=settings.llm.max_inflight,
            prediction_limit=settings.prediction.max_inflight,
        )

    def __init__(self, *, decision_limit=1, llm_limit=1, prediction_limit=1):
        self._prediction_health = DecisionHealth(prediction_limit)
        self._llm_health = DecisionHealth(llm_limit)
        self._construction = {}
        self._decision_health = DecisionHealth(decision_limit)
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
            self._construction[key] = Lock()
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
            construction = self._construction[capability, config.provider]
        # Registered factories never change. A cold start cannot hold the
        # registry-wide lock across model initialization.
        with construction:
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


class LocalRouter:
    """Pinned offline operator routes over one registry and explicit budget hosts."""

    def __init__(self, raw, *, ledgers):
        from .configuration import parse_settings
        from .local_budget import LocalBudget

        if type(raw) is not dict:
            raise TypeError("Plain settings dictionary required")
        if type(ledgers) is not dict:
            raise TypeError("Ledger dictionary required")
        for handle, ledger in ledgers.items():
            if type(handle) is not str or not handle.strip():
                raise ValueError("A nonempty plain ledger handle is required")
            if type(ledger) is not LocalBudget:
                raise TypeError("LocalBudget instances required")
        parsed = parse_settings(raw)
        if not parsed.valid:
            raise ValueError("Invalid local router settings") from None
        # ParseResult owns detached, frozen values; later raw mutations cannot
        # alter provider identity, limits, timeouts or ledger selection.
        self.settings = parsed.settings
        self.registry = ProviderRegistry.from_settings(parsed.settings)
        self._ledgers = dict(ledgers)

    @staticmethod
    def _capability(capability):
        if not isinstance(capability, Capability) and type(capability) is not str:
            raise TypeError("A Capability or exact capability name is required")
        return Capability(capability)

    @staticmethod
    def _inactive_state(capability, state):
        if state == "disabled":
            return _inactive("disabled", "DISABLED")
        if state == "unregistered":
            return _inactive("unsupported", "PROVIDER_UNREGISTERED")
        if state == "available" and capability is Capability.DECISION:
            return _inactive("unavailable", "DECISION_ROUTE_REQUIRED")
        return _inactive("unavailable", "ROUTE_BLOCKED")

    def inspect(self, capability):
        """Classify metadata without constructing a provider or consuming health."""
        capability = self._capability(capability)
        route = getattr(self.settings, capability.value)
        config = route.capability
        if not config.enabled:
            return "disabled"
        if config.endpoint or route.secret_ref is not None:
            return "blocked"
        if capability is Capability.DECISION and (route.budget_ref is None or route.budget_ref not in self._ledgers):
            return "blocked"
        with self.registry._lock:
            registered = self.registry._factories.get((capability, config.provider))
        if registered is None:
            return "unregistered"
        if registered[1]:
            return "blocked"
        if capability is Capability.DECISION and config.provider == "systemone":
            factory = registered[0]
            if (
                type(config) is not CapabilityConfig
                or type(config.model) is not str
                or type(config.revision) is not str
                or type(factory) is not FunctionType
            ):
                return "blocked"
            metadata = vars(factory).get("_systemone_deployment")
            if type(metadata) is not tuple or len(metadata) != 2:
                return "blocked"
            model, revision = metadata
            if (
                type(model) is not str
                or model not in ("Intern-Decision-0.8B", "Intern-Decision-2B", "Intern-Decision-4B")
                or type(revision) is not str
                or not 0 < len(revision) <= 128
                or revision != revision.strip()
                or not revision.isprintable()
            ):
                return "blocked"
            # An omitted configured revision remains compatible; construction
            # still checks the live configuration independently of this probe.
            if config.model != model or (config.revision and config.revision != revision):
                return "blocked"
        return "available"

    def resolve_local(self, capability):
        """Resolve non-Decision capabilities; Decision requires the budgeted API."""
        capability = self._capability(capability)
        state = self.inspect(capability)
        if state != "available" or capability is Capability.DECISION:
            return self._inactive_state(capability, state)
        config = getattr(self.settings, capability.value).capability
        return self.registry.resolve(capability, config, allow_external=False)

    async def decide(self, request, budget, *, permit, accountant, observe, prove):
        """Use only the pinned Decision route, timeout, registry and named ledger."""
        from dataclasses import asdict

        from ..algorithms import budget_contracts as b
        from ..algorithms import decision_contracts as d
        from .local_route import decide_local

        state = self.inspect(Capability.DECISION)
        if state != "available":
            resolution = self._inactive_state(Capability.DECISION, state)
            return CapabilityResult(resolution.status, resolution.reason_code)
        try:
            if type(request) is not d.DecisionRequest or type(budget) is not b.ReservationRequest:
                return CapabilityResult("unavailable", "INVALID_REQUEST")
            # Validate caller-owned DTOs before factory construction or spending.
            d.parse_decision_request(asdict(request))
            b.validate_budget_fields(budget)
            if b.compare_usd(budget.amount_usd, "0") <= 0:
                return CapabilityResult("unavailable", "INVALID_REQUEST")
        except Exception:
            return CapabilityResult("unavailable", "INVALID_REQUEST")

        route = self.settings.decision
        result = await decide_local(
            request,
            budget,
            route.capability,
            registry=self.registry,
            ledger=self._ledgers[route.budget_ref],
            permit=permit,
            accountant=accountant,
            observe=observe,
            prove=prove,
            timeout_ms=route.timeout_ms,
        )
        # decide_local has already preserved settlement or unknown accounting.
        # Missing actual identity is unverifiable; requested_model is no substitute.
        if type(result) is d.DecisionResponse and result.status == "ok":
            try:
                wrong_model = result.model.actual_model != route.capability.model
                wrong_revision = (
                    bool(route.capability.revision) and result.model.model_revision != route.capability.revision
                )
                if wrong_model or wrong_revision:
                    return CapabilityResult("unavailable", "INVALID_RESPONSE")
            except Exception:
                return CapabilityResult("unavailable", "INVALID_RESPONSE")
        return result
