"""Optional capabilities must remain inert until explicitly enabled and allowed."""

import asyncio
import gc
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from strata_memory.intelligence import CapabilityConfig, ProviderRegistry


class Fake:
    async def rerank(self, query, candidates, top_n):
        return candidates[:top_n]

    async def decide(self, request):
        return request

    async def generate_structured(self, request):
        return request

    async def predict(self, request):
        return request


def test_disabled_never_constructs_or_returns_cached_provider():
    calls = []
    registry = ProviderRegistry()
    registry.register("decision", "fake", lambda config: calls.append(config) or Fake())
    disabled = CapabilityConfig(provider="fake")
    assert registry.resolve("decision", disabled).status == "disabled"
    assert calls == []
    active = registry.resolve("decision", replace(disabled, enabled=True))
    assert active.status == "ready"
    again = registry.resolve("decision", disabled)
    assert again.status == "disabled" and again.provider is not active.provider
    assert len(calls) == 1


@pytest.mark.parametrize(
    "capability,method",
    [
        ("reranker", "rerank"),
        ("decision", "decide"),
        ("llm", "generate_structured"),
        ("prediction", "predict"),
    ],
)
def test_null_has_no_scores_and_retains_no_inputs(capability, method):
    class Input(dict):
        pass

    value = Input(secret_marker="synthetic")
    reference = weakref.ref(value)
    resolution = ProviderRegistry().resolve(capability, CapabilityConfig())
    arguments = ("query", [value], 1) if capability == "reranker" else (value,)
    result = asyncio.run(getattr(resolution.provider, method)(*arguments))
    assert result.status == "disabled" and result.items == ()
    assert not hasattr(result, "score")
    del arguments, value
    gc.collect()
    assert reference() is None


def test_external_permission_is_checked_before_cached_instance():
    calls = []
    registry = ProviderRegistry()
    registry.register("reranker", "fake", lambda config: calls.append(True) or Fake(), external=True)
    config = CapabilityConfig(enabled=True, provider="fake")
    assert registry.resolve("reranker", config).reason_code == "EGRESS_DENIED"
    assert not calls
    ready = registry.resolve("reranker", config, allow_external=True)
    assert ready.status == "ready"
    denied = registry.resolve("reranker", config)
    assert denied.reason_code == "EGRESS_DENIED" and denied.provider is not ready.provider
    assert len(calls) == 1


def test_lazy_cache_is_separate_by_capability_and_complete_model_identity():
    calls = []
    registry = ProviderRegistry()
    for kind in ("decision", "llm"):
        registry.register(kind, "fake", lambda config: calls.append(config) or Fake())
    config = CapabilityConfig(enabled=True, provider="fake", model="small", revision="v1", endpoint="local")
    with ThreadPoolExecutor(max_workers=20) as pool:
        providers = list(pool.map(lambda _: registry.resolve("decision", config).provider, range(40)))
    assert len({id(x) for x in providers}) == 1 and len(calls) == 1
    for changed in (replace(config, model="large"), replace(config, revision="v2"), replace(config, endpoint="other")):
        assert registry.resolve("decision", changed).provider is not providers[0]
    assert registry.resolve("llm", config).provider is not providers[0]
    assert len(calls) == 5


def test_missing_invalid_and_failed_providers_are_explicit_and_safe():
    registry = ProviderRegistry()
    config = CapabilityConfig(enabled=True)
    assert registry.resolve("prediction", config).reason_code == "NOT_CONFIGURED"
    config = replace(config, provider="fake")
    assert registry.resolve("prediction", config).status == "unsupported"
    registry.register("prediction", "fake", lambda config: object())
    assert registry.resolve("prediction", config).reason_code == "INVALID_PROVIDER"
    failures = []

    def broken(config):
        failures.append(1)
        raise RuntimeError("private-secret-in-error")

    registry.register("llm", "fake", broken)
    for _ in range(2):
        result = registry.resolve("llm", config)
        assert result.status == "unavailable"
        assert result.reason_code == "INITIALIZATION_FAILED"
        assert "private-secret" not in repr(result)
    assert len(failures) == 2


@pytest.mark.parametrize(
    "kwargs", [{"enabled": 1}, {"provider": None}, {"endpoint": 5}, {"revision": []}, {"model": False}]
)
def test_configuration_types_are_strict(kwargs):
    with pytest.raises((TypeError, ValueError)):
        CapabilityConfig(**kwargs)


def test_registration_and_permission_inputs_are_strict():
    registry = ProviderRegistry()
    for kind, name, factory, external in [
        ("bad", "fake", Fake, False),
        ("llm", "none", Fake, False),
        ("llm", "fake", None, False),
        ("llm", "fake", Fake, 1),
    ]:
        with pytest.raises((TypeError, ValueError)):
            registry.register(kind, name, factory, external=external)
    registry.register("llm", "fake", lambda config: Fake())
    with pytest.raises(ValueError):
        registry.register("llm", "fake", lambda config: Fake())
    with pytest.raises((TypeError, ValueError)):
        registry.resolve("llm", CapabilityConfig(), allow_external="yes")


def test_disabled_resolution_does_not_read_environment_or_open_socket(monkeypatch):
    import os
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("Disabled capability touched an external resource")

    registry = ProviderRegistry()
    registry.register("decision", "fake", forbidden, external=True)
    with monkeypatch.context() as patch:
        patch.setattr(os, "getenv", forbidden)
        patch.setattr(socket, "socket", forbidden)
        assert registry.resolve("decision", CapabilityConfig(provider="fake")).status == "disabled"


def test_null_results_cannot_claim_ready_or_model_items():
    from strata_memory.intelligence import CapabilityResult, NullProvider

    with pytest.raises(ValueError):
        NullProvider(status="ready")
    with pytest.raises(ValueError):
        CapabilityResult(status="ready", reason_code="READY")
    with pytest.raises(ValueError):
        CapabilityResult(status="disabled", reason_code="DISABLED", items=(0.99,))


def test_factory_cannot_promote_null_provider_to_ready():
    from strata_memory.intelligence import NullProvider

    class DerivedNull(NullProvider):
        pass

    for provider in (NullProvider(), DerivedNull()):
        registry = ProviderRegistry()
        registry.register("decision", "inert", lambda config: provider)
        result = registry.resolve("decision", CapabilityConfig(enabled=True, provider="inert"))
        assert result.status == "unavailable" and result.reason_code == "INVALID_PROVIDER"
