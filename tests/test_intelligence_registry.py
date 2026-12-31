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


def test_slow_factory_isolation():
    from threading import Event

    entered, release = Event(), Event()
    reg = ProviderRegistry()

    def slow(_):
        entered.set()
        release.wait(3)
        return Fake()

    cfg = CapabilityConfig(True, "same", "test")
    reg.register("decision", "same", slow)
    reg.register("llm", "same", lambda _: Fake())
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(reg.resolve, "decision", cfg)
        try:
            assert entered.wait(1)
            assert pool.submit(reg.resolve, "llm", cfg).result(timeout=1).status == "ready"
        finally:
            release.set()
        assert pending.result().status == "ready"


def test_local_router_parses_detaches_and_never_constructs_on_disabled_probe():
    from strata_memory.intelligence.registry import LocalRouter

    raw = {"profile": "lite", "decision": {"enabled": False, "provider": "local", "model": "original"}}
    router = LocalRouter(raw, ledgers={})
    calls = []
    router.registry.register("decision", "local", lambda config: calls.append(config) or Fake(), external=True)
    raw["decision"]["model"] = "changed"
    raw["profile"] = "standard"
    assert router.settings.profile == "lite"
    assert router.settings.decision.capability.model == "original"
    assert router.inspect("decision") == "disabled"
    resolution = router.resolve_local("decision")
    assert resolution.status == "disabled" and resolution.reason_code == "DISABLED"
    assert calls == []

    ledger = None
    for bad_raw in ([], {"unknown": "not echoed"}):
        with pytest.raises((TypeError, ValueError)):
            LocalRouter(bad_raw, ledgers={})
    for bad_ledgers in ([], {"": ledger}, {"ledger": object()}, {1: ledger}):
        with pytest.raises((TypeError, ValueError)):
            LocalRouter({}, ledgers=bad_ledgers)


def test_local_router_metadata_states_and_decision_resolution_denial(tmp_path):
    from strata_memory.intelligence import Capability, NullProvider
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "1", {"test": "1"}, {"day": "1"})
    raw = {
        "decision": {"enabled": True, "provider": "local", "model": "example", "budget_ref": "main"},
        "llm": {"enabled": True, "provider": "local", "model": "example"},
    }
    missing = LocalRouter(raw, ledgers={})
    assert missing.inspect(Capability.DECISION) == "blocked"
    router = LocalRouter(raw, ledgers={"main": ledger})
    assert router.inspect("decision") == "unregistered"
    assert router.inspect("llm") == "unregistered"
    calls = []
    router.registry.register("decision", "local", lambda config: calls.append(config) or Fake(), external=True)
    assert router.inspect("decision") == "blocked"
    assert calls == []

    offline = LocalRouter(raw, ledgers={"main": ledger})
    offline.registry.register("decision", "local", lambda config: calls.append(config) or Fake())
    offline.registry.register("llm", "local", lambda config: Fake())
    assert offline.inspect("decision") == "available"
    denied = offline.resolve_local(Capability.DECISION)
    assert denied.status == "unavailable" and isinstance(denied.provider, NullProvider)
    assert not callable(getattr(denied.provider, "factory", None))
    assert calls == []
    assert offline.resolve_local("llm").status == "ready"

    for route in (
        {"endpoint": "http://localhost:9999/synthetic"},
        {"secret_ref": {"kind": "env", "locator": "SYNTHETIC_ONLY"}},
    ):
        blocked = LocalRouter({"llm": {"enabled": True, "provider": "local", "model": "example", **route}}, ledgers={})
        blocked.registry.register("llm", "local", lambda config: calls.append(config) or Fake())
        assert blocked.inspect("llm") == "blocked"
        assert blocked.resolve_local("llm").reason_code == "ROUTE_BLOCKED"
    assert calls == []
    with pytest.raises(ValueError):
        router.inspect("unknown")
    with pytest.raises(TypeError):
        router.inspect(1)


def test_local_router_decide_success_and_replay_use_real_budget(tmp_path):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, bill, request

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "0.10", {"test": "0.10"}, {"day": "0.10"})
    router = LocalRouter(
        {
            "decision": {
                "enabled": True,
                "provider": "local",
                "model": "example",
                "revision": "v1",
                "budget_ref": "main",
                "max_inflight": 2,
            }
        },
        ledgers={"main": ledger},
    )
    calls = []

    class Local:
        async def decide(self, payload):
            calls.append(payload["reservation_id"])
            bound = d.DecisionRequest.from_mapping(payload)
            return d.DecisionResponse(
                "strata.decision/1",
                bound.request_id,
                "ok",
                None,
                (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                d.ModelIdentity("local", "example", "example", "local", "v1", None),
                None,
                datetime.now(timezone.utc),
                bound,
                "generic",
            )

    router.registry.register("decision", "local", lambda config: Local())
    budget = request()
    query = d.DecisionRequest(
        "strata.decision/1",
        "one",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        d.RequestedModel("local", "example"),
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )

    async def run():
        return await router.decide(
            query, budget, permit=allow, accountant=allow, observe=lambda row, out: bill(row), prove=allow
        )

    result = asyncio.run(run())
    assert result.status == "ok" and len(calls) == 1 and calls[0]
    row = ledger.apply(budget, authorize=allow).reservation
    assert row.state == "settled"
    replay = asyncio.run(run())
    assert replay.status == "unavailable" and replay.reason_code == "NO_NEW_RESERVATION"
    assert len(calls) == 1


def test_local_router_rejects_wrong_response_identity_after_accounting(tmp_path):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, bill, request

    for index, (actual, revision) in enumerate((("other", "v1"), ("example", "other"))):
        ledger = LocalBudget.create(tmp_path / f"budget-{index}.sqlite", "1", {"test": "1"}, {"day": "1"})
        router = LocalRouter(
            {
                "decision": {
                    "enabled": True,
                    "provider": "local",
                    "model": "example",
                    "revision": "v1",
                    "budget_ref": "main",
                }
            },
            ledgers={"main": ledger},
        )

        class Local:
            async def decide(self, payload):
                bound = d.DecisionRequest.from_mapping(payload)
                return d.DecisionResponse(
                    "strata.decision/1",
                    bound.request_id,
                    "ok",
                    None,
                    (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                    d.ModelIdentity("local", "example", actual, "local", revision, None),
                    None,
                    datetime.now(timezone.utc),
                    bound,
                    "generic",
                )

        router.registry.register("decision", "local", lambda config: Local())
        budget = request(str(index))
        query = d.DecisionRequest(
            "strata.decision/1",
            str(index),
            "choice",
            "state",
            (d.NoulQuestion("q", "noul", "verify"),),
            d.RequestedModel("local", "example"),
            d.DecisionScope(**asdict(budget.binding.scope)),
            "snapshot",
            None,
        )
        result = asyncio.run(
            router.decide(
                query, budget, permit=allow, accountant=allow, observe=lambda row, out: bill(row), prove=allow
            )
        )
        assert result.status == "unavailable" and result.reason_code == "INVALID_RESPONSE"
        assert ledger.apply(budget, authorize=allow).reservation.state == "settled"


def test_local_router_denies_disabled_external_and_mismatched_requests_without_factory(tmp_path):
    from dataclasses import asdict, replace

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, request

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "1", {"test": "1"}, {"day": "1"})
    budget = request()
    query = d.DecisionRequest(
        "strata.decision/1",
        "one",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        d.RequestedModel("local", "example"),
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )
    calls = []

    async def run(router, request_value=query, budget_value=budget):
        return await router.decide(
            request_value,
            budget_value,
            permit=allow,
            accountant=allow,
            observe=lambda row, out: None,
            prove=allow,
        )

    disabled = LocalRouter({}, ledgers={})
    disabled.registry.register("decision", "local", lambda config: calls.append(config) or Fake())
    result = asyncio.run(run(disabled))
    assert result.status == "disabled" and result.reason_code == "DISABLED"

    external = LocalRouter(
        {"decision": {"enabled": True, "provider": "local", "model": "example", "budget_ref": "main"}},
        ledgers={"main": ledger},
    )
    external.registry.register("decision", "local", lambda config: calls.append(config) or Fake(), external=True)
    assert asyncio.run(run(external)).reason_code == "ROUTE_BLOCKED"

    local = LocalRouter(
        {"decision": {"enabled": True, "provider": "local", "model": "example", "budget_ref": "main"}},
        ledgers={"main": ledger},
    )
    local.registry.register("decision", "local", lambda config: calls.append(config) or Fake())
    wrong_model = replace(query, model=d.RequestedModel("local", "other"))
    wrong_scope = replace(query, scope=replace(query.scope, project_id="other"))
    assert asyncio.run(run(local, request_value=wrong_model)).reason_code == "BINDING_MISMATCH"
    assert asyncio.run(run(local, request_value=wrong_scope)).reason_code == "BINDING_MISMATCH"
    assert asyncio.run(run(local, request_value={})).reason_code == "INVALID_REQUEST"
    invalid_budget = replace(budget)
    object.__setattr__(invalid_budget, "amount_usd", "0")
    assert asyncio.run(run(local, budget_value=invalid_budget)).reason_code == "INVALID_REQUEST"
    assert calls == []
    held = ledger.apply(budget, authorize=allow)
    assert held.status == "ok" and not held.replay


def test_local_router_parallel_requests_contend_for_persistent_budget(tmp_path):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, bill, request

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "0.10", {"test": "0.10"}, {"day": "0.10"})
    router = LocalRouter(
        {
            "decision": {
                "enabled": True,
                "provider": "local",
                "model": "example",
                "budget_ref": "main",
                "max_inflight": 2,
            }
        },
        ledgers={"main": ledger},
    )
    calls = []

    class Local:
        async def decide(self, payload):
            calls.append(payload["request_id"])
            await asyncio.sleep(0)
            bound = d.DecisionRequest.from_mapping(payload)
            return d.DecisionResponse(
                "strata.decision/1",
                bound.request_id,
                "ok",
                None,
                (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                d.ModelIdentity("local", "example", "example", "local", "v1", None),
                None,
                datetime.now(timezone.utc),
                bound,
                "generic",
            )

    router.registry.register("decision", "local", lambda config: Local())

    async def run(key):
        budget = request(key)
        query = d.DecisionRequest(
            "strata.decision/1",
            key,
            "choice",
            "state",
            (d.NoulQuestion("q", "noul", "verify"),),
            d.RequestedModel("local", "example"),
            d.DecisionScope(**asdict(budget.binding.scope)),
            "snapshot",
            None,
        )
        return await router.decide(
            query, budget, permit=allow, accountant=allow, observe=lambda row, out: bill(row), prove=allow
        )

    async def contend():
        return await asyncio.gather(run("one"), run("two"))

    results = asyncio.run(contend())
    assert sorted(result.status for result in results) == ["ok", "unavailable"]
    assert len(calls) == 1


def test_local_router_late_revocation_settles_but_does_not_deliver(tmp_path):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, bill, request

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "1", {"test": "1"}, {"day": "1"})
    router = LocalRouter(
        {"decision": {"enabled": True, "provider": "local", "model": "example", "budget_ref": "main"}},
        ledgers={"main": ledger},
    )
    calls = []

    class Local:
        async def decide(self, payload):
            calls.append(payload)
            bound = d.DecisionRequest.from_mapping(payload)
            return d.DecisionResponse(
                "strata.decision/1",
                "one",
                "ok",
                None,
                (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                d.ModelIdentity("local", "example", "example", "local", "v1", None),
                None,
                datetime.now(timezone.utc),
                bound,
                "generic",
            )

    router.registry.register("decision", "local", lambda config: Local())
    budget = request()
    query = d.DecisionRequest(
        "strata.decision/1",
        "one",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        d.RequestedModel("local", "example"),
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )
    result = asyncio.run(
        router.decide(
            query,
            budget,
            permit=lambda *args: not calls,
            accountant=allow,
            observe=lambda row, out: bill(row),
            prove=allow,
        )
    )
    assert result.status == "unavailable" and result.reason_code == "ACCESS_DENIED"
    assert ledger.apply(budget, authorize=allow).reservation.state == "settled"
    assert len(calls) == 1


def test_local_router_cancellation_and_unknown_cost_freeze_existing_ledger(tmp_path):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, request

    async def scenario(mode):
        ledger = LocalBudget.create(tmp_path / f"{mode}.sqlite", "1", {"test": "1"}, {"day": "1"})
        router = LocalRouter(
            {"decision": {"enabled": True, "provider": "local", "model": "example", "budget_ref": "main"}},
            ledgers={"main": ledger},
        )
        started = asyncio.Event()

        class Local:
            async def decide(self, payload):
                started.set()
                if mode == "cancel":
                    await asyncio.Event().wait()
                bound = d.DecisionRequest.from_mapping(payload)
                return d.DecisionResponse(
                    "strata.decision/1",
                    "one",
                    "ok",
                    None,
                    (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                    d.ModelIdentity("local", "example", "example", "local", "v1", None),
                    None,
                    datetime.now(timezone.utc),
                    bound,
                    "generic",
                )

        router.registry.register("decision", "local", lambda config: Local())
        budget = request()
        query = d.DecisionRequest(
            "strata.decision/1",
            "one",
            "choice",
            "state",
            (d.NoulQuestion("q", "noul", "verify"),),
            d.RequestedModel("local", "example"),
            d.DecisionScope(**asdict(budget.binding.scope)),
            "snapshot",
            None,
        )
        task = asyncio.create_task(
            router.decide(query, budget, permit=allow, accountant=allow, observe=lambda row, out: None, prove=allow)
        )
        if mode == "cancel":
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.status == "unavailable" and result.reason_code == "BILLING_UNAVAILABLE"
        assert ledger.apply(budget, authorize=allow).reservation.state == "uncertain"
        assert ledger.apply(request("next"), authorize=allow).reason == "LEDGER_FROZEN"

    asyncio.run(scenario("unknown"))
    asyncio.run(scenario("cancel"))


@pytest.mark.parametrize("revision", [None, "v1"], ids=["unpinned", "pinned"])
def test_local_router_rejects_missing_actual_model_after_settlement(tmp_path, revision):
    from dataclasses import asdict
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence import CapabilityResult
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.registry import LocalRouter
    from tests.test_local_budget import allow, bill, request

    ledger = LocalBudget.create(tmp_path / "budget.sqlite", "1", {"test": "1"}, {"day": "1"})
    router = LocalRouter(
        {
            "decision": {
                "enabled": True,
                "provider": "local",
                "model": "example",
                **({"revision": revision} if revision is not None else {}),
                "budget_ref": "main",
            }
        },
        ledgers={"main": ledger},
    )
    calls = []

    class Local:
        async def decide(self, payload):
            calls.append(payload["reservation_id"])
            bound = d.DecisionRequest.from_mapping(payload)
            return d.DecisionResponse(
                "strata.decision/1",
                bound.request_id,
                "ok",
                None,
                (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                d.ModelIdentity("local", "example", None, "local", revision, None),
                None,
                datetime.now(timezone.utc),
                bound,
                "generic",
            )

    router.registry.register("decision", "local", lambda config: Local())
    budget = request("missing-actual")
    query = d.DecisionRequest(
        "strata.decision/1",
        "missing-actual",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        d.RequestedModel("local", "example"),
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )
    result = asyncio.run(
        router.decide(
            query,
            budget,
            permit=allow,
            accountant=allow,
            observe=lambda row, out: bill(row, cost="0.01"),
            prove=allow,
        )
    )

    assert type(result) is CapabilityResult
    assert result.status == "unavailable" and result.reason_code == "INVALID_RESPONSE"
    assert len(calls) == 1 and calls[0]
    settled = ledger.apply(budget, authorize=allow).reservation
    assert settled.state == "settled"
    assert settled.settlement.actual_cost_usd == "0.01"
    assert settled.settlement.outcome == "cost_confirmed"


def test_systemone_registration_exposes_lazy_matching_local_route(tmp_path):
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.providers.systemone import Deployment, register_systemone
    from strata_memory.intelligence.registry import LocalRouter

    ledger = LocalBudget.create(tmp_path / "systemone.sqlite", "1", {"test": "1"}, {"day": "1"})
    router = LocalRouter(
        {
            "decision": {
                "enabled": True,
                "provider": "systemone",
                "model": "Intern-Decision-0.8B",
                "revision": "revision-1",
                "budget_ref": "main",
            }
        },
        ledgers={"main": ledger},
    )
    approvals = []

    def approve(*args):
        approvals.append(args)
        raise AssertionError("Inspection or construction must not request approval")

    deployment = Deployment("Intern-Decision-0.8B", "revision-1", "calibration-1")
    register_systemone(router.registry, deployment, approve)
    factory = router.registry._factories[router._capability("decision"), "systemone"][0]
    assert vars(factory)["_systemone_deployment"] == (deployment.model, deployment.revision)
    assert router.inspect("decision") == "available"
    assert router.registry._cache == {} and approvals == []

    config = router.settings.decision.capability
    assert router.registry.resolve("decision", config).status == "ready"
    assert approvals == []
    # Metadata does not replace the factory's independent live-config checks.
    mismatched = replace(config, revision="different-revision")
    assert router.registry.resolve("decision", mismatched).reason_code == "INITIALIZATION_FAILED"
    assert approvals == []


@pytest.mark.parametrize(
    "route,expected",
    [
        ({"model": "Intern-Decision-2B", "revision": "revision-1"}, "blocked"),
        ({"model": "Intern-Decision-0.8B", "revision": "different-revision"}, "blocked"),
        ({"model": "Intern-Decision-0.8B"}, "available"),
    ],
    ids=["model-mismatch", "revision-mismatch", "unspecified-revision"],
)
def test_systemone_inspection_compares_model_and_optional_revision(tmp_path, route, expected):
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.providers.systemone import Deployment, register_systemone
    from strata_memory.intelligence.registry import LocalRouter

    ledger = LocalBudget.create(tmp_path / "systemone.sqlite", "1", {"test": "1"}, {"day": "1"})
    router = LocalRouter(
        {"decision": {"enabled": True, "provider": "systemone", "budget_ref": "main", **route}},
        ledgers={"main": ledger},
    )
    approvals = []
    register_systemone(
        router.registry,
        Deployment("Intern-Decision-0.8B", "revision-1", "calibration-1"),
        lambda *args: approvals.append(args),
    )
    assert router.inspect("decision") == expected
    assert router.registry._cache == {} and approvals == []


def test_systemone_inspection_rejects_missing_or_malformed_deployment_metadata(tmp_path):
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.providers.systemone import Deployment, register_systemone
    from strata_memory.intelligence.registry import LocalRouter

    class Text(str):
        pass

    model, revision = "Intern-Decision-0.8B", "revision-1"
    invalid = (
        None,
        [model, revision],
        (model,),
        (model, revision, "extra"),
        (True, revision),
        (model, False),
        (Text(model), revision),
        (model, Text(revision)),
        ("unsupported-model", revision),
        (model, ""),
        (model, " revision-1"),
        (model, "x" * 129),
        (model, "revision\n1"),
    )
    for index, metadata in enumerate(invalid):
        ledger = LocalBudget.create(tmp_path / f"metadata-{index}.sqlite", "1", {"test": "1"}, {"day": "1"})
        router = LocalRouter(
            {
                "decision": {
                    "enabled": True,
                    "provider": "systemone",
                    "model": model,
                    "budget_ref": "main",
                }
            },
            ledgers={"main": ledger},
        )
        approvals = []
        register_systemone(router.registry, Deployment(model, revision, "calibration-1"), approvals.append)
        factory = router.registry._factories[router._capability("decision"), "systemone"][0]
        if metadata is None:
            vars(factory).pop("_systemone_deployment")
        else:
            vars(factory)["_systemone_deployment"] = metadata
        assert router.inspect("decision") == "blocked"
        assert router.registry._cache == {} and approvals == []

    class CallableFactory:
        def __call__(self, config):
            raise AssertionError("Inspection must not invoke factories")

    ledger = LocalBudget.create(tmp_path / "callable.sqlite", "1", {"test": "1"}, {"day": "1"})
    router = LocalRouter(
        {"decision": {"enabled": True, "provider": "systemone", "model": model, "budget_ref": "main"}},
        ledgers={"main": ledger},
    )
    factory = CallableFactory()
    factory._systemone_deployment = (model, revision)
    router.registry.register("decision", "systemone", factory)
    assert router.inspect("decision") == "blocked"


def test_systemone_inspection_rejects_non_plain_or_invalid_configuration(tmp_path):
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.providers.systemone import Deployment, register_systemone
    from strata_memory.intelligence.registry import LocalRouter

    class Text(str):
        pass

    class DerivedConfig(CapabilityConfig):
        pass

    model, revision = "Intern-Decision-0.8B", "revision-1"
    invalid_fields = (
        ("model", True),
        ("revision", False),
        ("model", Text(model)),
        ("revision", Text(revision)),
        ("model", "unsupported-model"),
        ("revision", "revision\n1"),
        (None, None),
    )
    for index, (field, value) in enumerate(invalid_fields):
        ledger = LocalBudget.create(tmp_path / f"config-{index}.sqlite", "1", {"test": "1"}, {"day": "1"})
        router = LocalRouter(
            {
                "decision": {
                    "enabled": True,
                    "provider": "systemone",
                    "model": model,
                    "revision": revision,
                    "budget_ref": "main",
                }
            },
            ledgers={"main": ledger},
        )
        approvals = []
        register_systemone(router.registry, Deployment(model, revision, "calibration-1"), approvals.append)
        if field is None:
            config = DerivedConfig(enabled=True, provider="systemone", model=model, revision=revision)
            object.__setattr__(router.settings.decision, "capability", config)
        else:
            object.__setattr__(router.settings.decision.capability, field, value)
        assert router.inspect("decision") == "blocked"
        assert router.registry._cache == {} and approvals == []
