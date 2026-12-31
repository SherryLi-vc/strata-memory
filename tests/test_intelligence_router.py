"""E06-A only: pure configuration behavior, no router/provider execution."""

import builtins
import copy
import io
import os
import socket
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from strata_memory.config import Config
from strata_memory.intelligence.configuration import (
    JEV_LIMITS,
    compose_settings,
    from_legacy_config,
    inspect_local_router,
    open_local_router,
    parse_settings,
    read_profile,
)
from strata_memory.intelligence.contracts import Capability

CAPS = ("reranker", "decision", "llm", "prediction")
OR_URL = "https://openrouter.ai/api/alpha/decisions"
LOCAL_PROFILES = ("lite", "standard", "intelligent", "predictive-research")


def enabled(provider="synthetic", **kwargs):
    return {"enabled": True, "provider": provider, "model": "synthetic-model", **kwargs}


def all_off(result):
    return all(not getattr(result.settings, cap).capability.enabled for cap in CAPS)


@pytest.mark.parametrize("name", ["lite", "standard", "intelligent", "predictive-research", "openrouter-decision"])
def test_profiles_are_parseable_disabled_and_independent(name):
    result = parse_settings(read_profile(name))
    assert result.valid and all_off(result)
    explicit = compose_settings(read_profile(name), {}, {"decision": enabled()})
    assert explicit.valid and explicit.settings.decision.capability.enabled
    assert not explicit.settings.reranker.capability.enabled
    assert not explicit.settings.llm.capability.enabled
    assert not explicit.settings.prediction.capability.enabled


def test_defaults_are_inert_and_have_no_runtime_status():
    result = parse_settings({})
    assert result.valid and all_off(result)
    assert not hasattr(result, "provider") and not hasattr(result, "status")


def test_merge_false_none_and_reference_replacement():
    profile = {"decision": enabled(secret_ref={"kind": "env", "locator": "SYNTHETIC_KEY"})}
    saved = {"decision": {"timeout_ms": 1234}}
    overrides = {"decision": {"enabled": False, "secret_ref": None}}
    original = copy.deepcopy((profile, saved, overrides))
    result = compose_settings(profile, saved, overrides)
    assert result.valid
    assert result.settings.decision.timeout_ms == 1234
    assert result.settings.decision.capability.enabled is False
    assert result.settings.decision.secret_ref is None
    assert (profile, saved, overrides) == original
    incomplete = compose_settings(profile, {}, {"decision": {"secret_ref": {"locator": "/synthetic/key"}}})
    assert not incomplete.valid  # Must not inherit kind=env from the old reference.
    assert not incomplete.settings.decision.capability.enabled


@pytest.mark.parametrize("field,value", [("timeout_ms", None), ("model", ""), ("enabled", None)])
def test_explicit_invalid_override_is_not_silently_ignored(field, value):
    result = compose_settings({"decision": enabled()}, {}, {"decision": {field: value}})
    assert not result.valid and not result.settings.decision.capability.enabled


@pytest.mark.parametrize(
    "raw,code",
    [
        (None, "INVALID_TYPE"),
        ([], "INVALID_TYPE"),
        ({"schema_version": True}, "INVALID_TYPE"),
        ({"schema_version": 2}, "UNSUPPORTED_SCHEMA"),
        ({"profile": "missing"}, "UNKNOWN_PROFILE"),
        ({"config_revision": ""}, "INVALID_TYPE"),
        ({"secret-key-sentinel": "secret-value-sentinel"}, "UNKNOWN_FIELD"),
    ],
)
def test_root_errors_disable_all_without_echo(raw, code):
    if isinstance(raw, dict):
        raw = {**raw, "decision": enabled()}
    result = parse_settings(raw)
    assert not result.valid and all_off(result)
    assert code in {i.code for i in result.issues}
    assert "secret-key-sentinel" not in repr(result)
    assert "secret-value-sentinel" not in repr(result)


@pytest.mark.parametrize(
    "bad",
    [
        {"enabled": 1},
        {"enabled": "true"},
        {"provider": ""},
        {"provider": "none", "enabled": True},
        {"model": 1},
        {"timeout_ms": 0},
        {"timeout_ms": True},
        {"timeout_ms": 60001},
        {"max_inflight": 33},
        {"max_inflight": 1.5},
        {"mode": "active"},
        {"revision": float("nan")},
        {"model": float("inf")},
        {"budget_ref": ""},
        {"secret_ref": {"kind": "env", "locator": "NOT A VAR"}},
        {"secret_ref": {"kind": "file", "locator": "relative/key"}},
        {"secret_ref": {"kind": "file", "locator": "/bad\0path"}},
        {"secret_ref": {"kind": "env", "locator": "KEY", "secret-key-sentinel": "secret-value-sentinel"}},
        {"secret-key-sentinel": "secret-value-sentinel"},
        {"endpoint": "http://example.com/path"},
        {"endpoint": "https://user:secret-value-sentinel@example.com"},
        {"endpoint": "https://example.com/#secret-value-sentinel"},
        {"endpoint": "https://[malformed"},
    ],
)
def test_capability_errors_are_local_and_sanitized(bad):
    result = parse_settings({"decision": {**enabled(), **bad}, "llm": enabled()})
    assert not result.valid
    assert not result.settings.decision.capability.enabled
    assert result.settings.llm.capability.enabled
    assert "secret-key-sentinel" not in repr(result)
    assert "secret-value-sentinel" not in repr(result)


@pytest.mark.parametrize(
    "url", ["https://example.com/path", "http://localhost:7000/x", "http://127.0.0.1/x", "http://[::1]/x"]
)
def test_syntactically_allowed_endpoint_does_not_need_a_provider(url):
    result = parse_settings({"decision": enabled(endpoint=url)})
    assert result.valid


def test_openrouter_identity_checked_without_resolving():
    raw = {"decision": enabled("openrouter_jev", model="typesafe/jev-1.14", endpoint=OR_URL)}
    assert parse_settings(raw).valid
    for field, value in [("model", "latest"), ("endpoint", "https://example.com")]:
        assert not parse_settings({"decision": {**raw["decision"], field: value}}).valid


def test_settings_are_nested_immutable_and_detached():
    raw = {"decision": enabled(secret_ref={"kind": "env", "locator": "SYNTHETIC_KEY"})}
    result = parse_settings(raw)
    raw["decision"]["secret_ref"]["locator"] = "CHANGED"
    assert result.settings.decision.secret_ref.locator == "SYNTHETIC_KEY"
    with pytest.raises(FrozenInstanceError):
        result.settings.decision.capability.enabled = False
    with pytest.raises(FrozenInstanceError):
        result.settings.decision.secret_ref.locator = "CHANGED"
    with pytest.raises(FrozenInstanceError):
        result.settings.profile = "other"
    with pytest.raises(TypeError):
        JEV_LIMITS["questions_max"] = 100
    assert not parse_settings({"jev_limits": {"questions_max": 100}}).valid
    assert not parse_settings({"decision": {"limits": {"questions_max": 100}}}).valid


def test_legacy_bridge_never_reads_or_changes_loaded_config(monkeypatch):
    legacy = Config()
    before = legacy.model_dump()
    original_get = Config.__getattribute__

    def forbidden_get(self, name):
        if name in ("embedding", "model_dump", "__dict__"):
            raise AssertionError("legacy attributes accessed")
        return original_get(self, name)

    with monkeypatch.context() as m:
        m.setattr(Config, "__getattribute__", forbidden_get)
        assert all_off(from_legacy_config(legacy))
        assert from_legacy_config(legacy, {"decision": enabled()}).valid
    assert legacy.model_dump() == before
    with pytest.raises(TypeError, match="Config instance required"):
        from_legacy_config({"secret-key-sentinel": "secret-value-sentinel"})


def test_parse_merge_bridge_success_and_failure_have_zero_side_effects(monkeypatch):
    import strata_memory.config as config
    from strata_memory.intelligence import contracts, registry

    legacy = Config()

    def forbidden(*args, **kwargs):
        raise AssertionError("forbidden I/O or provider access")

    with monkeypatch.context() as m:
        m.setattr(type(os.environ), "__getitem__", forbidden)
        m.setattr(type(os.environ), "__iter__", forbidden)
        m.setattr(os, "getenv", forbidden)
        m.setattr(builtins, "open", forbidden)
        m.setattr(io, "open", forbidden)
        m.setattr(Path, "stat", forbidden)
        m.setattr(socket, "socket", forbidden)
        m.setattr(registry.ProviderRegistry, "__init__", forbidden)
        m.setattr(registry.ProviderRegistry, "resolve", forbidden)
        m.setattr(contracts.NullProvider, "__init__", forbidden)
        for name in ("load_config", "resolve_api_key", "resolve_embedding_settings"):
            m.setattr(config, name, forbidden)
        for raw in (
            {},
            {"decision": enabled(secret_ref={"kind": "file", "locator": "/nonexistent/synthetic"})},
            {"secret-key-sentinel": "secret-value-sentinel"},
        ):
            result = parse_settings(raw)
            composed = compose_settings({}, {}, raw)
            bridged = from_legacy_config(legacy, raw)
            assert result.valid == composed.valid == bridged.valid


@pytest.mark.parametrize("name", ["../config", "/tmp/profile", "LITE", "lite.json", None])
def test_read_profile_rejects_non_enum_before_io(name, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected file read")

    with monkeypatch.context() as m:
        m.setattr(io, "open", forbidden)
        with pytest.raises(ValueError, match="Unknown profile"):
            read_profile(name)


def test_invalid_objects_cycles_and_deep_data_do_not_leak_or_recurse():
    class Poison:
        def __repr__(self):
            raise AssertionError("input repr executed")

    cycle = {}
    cycle["secret_ref"] = cycle
    for value in (Poison(), cycle, {"kind": "env", "locator": Poison()}):
        assert not parse_settings({"decision": {"secret_ref": value}}).valid
    assert not compose_settings({}, {}, {"decision": {"secret-key-sentinel": Poison()}}).valid


def test_jev_profile_limits_match_the_reviewed_contract():
    # Static data is the only JEV artifact in A. A wrong value would hand a
    # later validator a looser limit despite rejecting config overrides.
    assert dict(JEV_LIMITS) == {
        "question_id_pattern": r"[A-Za-z0-9_-]{1,64}",
        "criteria_min": 2,
        "criteria_max": 32,
        "questions_min": 1,
        "questions_max": 32,
        "small_batch_max": 5,
        "state_max_chars": 8192,
        "instructions_max_chars": 1024,
        "criterion_max_chars": 1024,
        "request_max_bytes": 65536,
        "response_max_bytes": 262144,
        "probability_tolerance": "0.000001",
    }


# --- UX-ROUTE-29 (SOLO): operator entry points, late-lookup stubs only. ---


class _Forbidden(BaseException):
    """Escapes the entry point's fail-closed conversion so a breach fails the test."""


class _StubRouter:
    """Stands in for the upstream registry.LocalRouter: records, never constructs."""

    def __init__(self, raw, *, ledgers):
        self.raw = raw
        self.ledgers = ledgers


def _view(settings, states):
    """A router stub exposing only .settings and .inspect(name)."""

    table = states if isinstance(states, dict) else {cap: states for cap in CAPS}
    asked = []

    class View:
        def inspect(self, capability):
            asked.append(capability)
            state = table[capability]
            if isinstance(state, Exception):
                raise state
            return state

    View.asked = asked
    view = View()
    view.settings = settings
    return view


def _settings(profile):
    return type("Settings", (), {"profile": profile})()


def _stub_local_router(monkeypatch, factory=None):
    from strata_memory.intelligence import registry

    calls = []

    def build(raw, *, ledgers):
        calls.append((raw, ledgers))
        return factory(raw, ledgers) if factory else _StubRouter(raw, ledgers=ledgers)

    monkeypatch.setattr(registry, "LocalRouter", build, raising=False)
    return calls


def _assert_fixed_error(info):
    assert type(info.value) is ValueError
    assert str(info.value) == "LOCAL_PROFILE_UNAVAILABLE"
    assert info.value.__cause__ is None and info.value.__suppress_context__ is True


@pytest.mark.parametrize("name", LOCAL_PROFILES)
def test_open_local_router_builds_each_profile_from_composed_raw(monkeypatch, name):
    calls = _stub_local_router(monkeypatch)
    overrides = {"decision": enabled("synthetic", timeout_ms=1234)}
    ledgers = {"handle-sentinel": object()}
    original = copy.deepcopy(overrides)
    router = open_local_router(name, overrides=overrides, ledgers=ledgers)
    assert isinstance(router, _StubRouter) and len(calls) == 1
    raw, passed = calls[0]
    assert passed is ledgers and overrides == original
    expected = compose_settings(read_profile(name), {}, overrides)
    assert expected.valid and parse_settings(raw).settings == expected.settings
    assert raw["profile"] == name and raw["schema_version"] == 1
    assert raw["decision"]["enabled"] is True and raw["decision"]["timeout_ms"] == 1234
    for cap in CAPS:
        route = getattr(parse_settings(raw).settings, cap)
        assert route.capability.enabled is (cap == "decision")
        if cap != "decision":
            assert raw[cap] == read_profile(name)[cap]
    # Without overrides the raw dict is exactly the shipped off/shadow template.
    calls.clear()
    open_local_router(name, overrides={}, ledgers={})
    assert len(calls) == 1 and calls[0][0] == read_profile(name)
    assert all_off(parse_settings(calls[0][0]))


def test_open_local_router_merges_like_compose_and_refuses_root_substitution(monkeypatch):
    calls = _stub_local_router(monkeypatch)
    on = {"enabled": True, "provider": "synthetic", "model": "synthetic-model"}
    open_local_router("intelligent", overrides={"decision": on}, ledgers={})
    decision = calls[0][0]["decision"]
    # Unspecified keys inherit from the template; references replace atomically.
    assert decision["mode"] == "shadow" and decision["endpoint"] == OR_URL
    assert decision["secret_ref"] == {"kind": "env", "locator": "OPENROUTER_API_KEY"}
    # Defaults come from parsing, exactly as compose_settings applies them.
    parsed = parse_settings(calls[0][0]).settings.decision
    assert parsed.timeout_ms == 5000 and parsed.capability.revision == ""
    assert parsed.capability.provider == "synthetic" and parsed.capability.model == "synthetic-model"
    calls.clear()
    open_local_router("intelligent", overrides={"decision": {**on, "secret_ref": None}}, ledgers={})
    assert calls[0][0]["decision"]["secret_ref"] is None
    for key, value in (
        ("profile", "lite"),
        ("schema_version", 1),
        ("config_revision", "x"),
        ("secret-key-sentinel", "secret-value-sentinel"),
    ):
        calls.clear()
        with pytest.raises(ValueError) as info:
            open_local_router("lite", overrides={key: value}, ledgers={})
        _assert_fixed_error(info)
        assert calls == []


@pytest.mark.parametrize("profile", [None, "openrouter-decision", "LITE", "lite.json", "../lite", "lite ", 1, b"lite"])
@pytest.mark.parametrize(
    "overrides",
    [None, [], "decision", {"decision": None}, {"decision": []}, {"decision": "x"}, {"Decision": {}}, {1: {}}],
)
def test_open_local_router_rejects_malformed_arguments_before_any_io(monkeypatch, profile, overrides):
    from strata_memory.intelligence import configuration, registry

    def forbidden(*args, **kwargs):
        raise _Forbidden("unexpected I/O or router construction")

    with monkeypatch.context() as m:
        m.setattr(registry, "LocalRouter", forbidden, raising=False)
        m.setattr(configuration, "read_profile", forbidden)
        with pytest.raises(ValueError) as info:
            open_local_router(profile, overrides=overrides, ledgers={})
        _assert_fixed_error(info)


@pytest.mark.parametrize(
    "overrides",
    [
        {"decision": {"timeout_ms": 0}},
        {"decision": {"enabled": True}},
        {"decision": {"endpoint": "http://example.com/x"}},
        {"decision": {"secret-key-sentinel": "secret-value-sentinel"}},
        {"decision": {"profile": "lite"}},
        {"llm": {"mode": "active"}},
        {"llm": {"secret_ref": {"locator": "/synthetic/key"}}},
    ],
)
def test_open_local_router_rejects_invalid_merge_without_constructing_router(monkeypatch, overrides):
    calls = _stub_local_router(monkeypatch)
    with pytest.raises(ValueError) as info:
        open_local_router("standard", overrides=overrides, ledgers={})
    _assert_fixed_error(info)
    assert calls == []


def test_open_local_router_masks_read_and_router_failures(monkeypatch):
    import traceback

    from strata_memory.intelligence import configuration, registry

    def broken_read(name):
        raise OSError("secret-value-sentinel at /synthetic/path")

    with monkeypatch.context() as m:
        m.setattr(configuration, "read_profile", broken_read)
        with pytest.raises(ValueError) as info:
            open_local_router("lite", overrides={}, ledgers={})
        _assert_fixed_error(info)

    def broken_router(raw, *, ledgers):
        raise RuntimeError("secret-value-sentinel")

    for replacement in (broken_router, None):
        with monkeypatch.context() as m:
            m.setattr(registry, "LocalRouter", replacement, raising=False)
            with pytest.raises(ValueError) as info:
                open_local_router("lite", overrides={}, ledgers={})
            _assert_fixed_error(info)
            assert "secret-value-sentinel" not in "".join(traceback.format_exception(info.value))

    with monkeypatch.context() as m:
        m.delattr(registry, "LocalRouter", raising=False)
        with pytest.raises(ValueError) as info:
            open_local_router("lite", overrides={}, ledgers={})
        _assert_fixed_error(info)


def test_open_local_router_reads_only_the_enumerated_profile_resource(monkeypatch):
    import strata_memory.config as config
    from strata_memory.intelligence import configuration, contracts, registry

    profile_file = Path(configuration.__file__).parent / "profiles" / "predictive-research.json"
    calls = _stub_local_router(monkeypatch)
    opened = []
    real_open = io.open

    def recording_open(file, *args, **kwargs):
        opened.append(file)
        return real_open(file, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("forbidden I/O or provider access")

    with monkeypatch.context() as m:
        m.setattr(type(os.environ), "__getitem__", forbidden)
        m.setattr(type(os.environ), "__iter__", forbidden)
        m.setattr(os, "getenv", forbidden)
        m.setattr(socket, "socket", forbidden)
        m.setattr(Path, "stat", forbidden)
        m.setattr(io, "open", recording_open)
        m.setattr(registry.ProviderRegistry, "__init__", forbidden)
        m.setattr(registry.ProviderRegistry, "from_settings", forbidden)
        m.setattr(registry.ProviderRegistry, "resolve", forbidden)
        m.setattr(contracts.NullProvider, "__init__", forbidden)
        for name in ("load_config", "resolve_api_key", "resolve_embedding_settings"):
            m.setattr(config, name, forbidden)
        router = open_local_router("predictive-research", overrides={}, ledgers={})
        view = inspect_local_router(router)
    assert opened == [profile_file]
    assert len(calls) == 1 and calls[0][0] == read_profile("predictive-research")
    assert view == {"profile": None, "capabilities": {}}  # The stub carries no router metadata.


def _forbid_external_access(monkeypatch):
    import strata_memory.config as config
    from strata_memory.intelligence import contracts, registry

    def forbidden(*args, **kwargs):
        raise AssertionError("forbidden I/O or provider access")

    monkeypatch.setattr(type(os.environ), "__getitem__", forbidden)
    monkeypatch.setattr(type(os.environ), "__iter__", forbidden)
    monkeypatch.setattr(os, "getenv", forbidden)
    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(io, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(registry.ProviderRegistry, "__init__", forbidden)
    monkeypatch.setattr(registry.ProviderRegistry, "resolve", forbidden)
    monkeypatch.setattr(contracts.NullProvider, "__init__", forbidden)
    for name in ("load_config", "resolve_api_key", "resolve_embedding_settings"):
        monkeypatch.setattr(config, name, forbidden)


@pytest.mark.parametrize(
    "state,null,action",
    [
        ("disabled", True, "disabled"),
        ("blocked", True, "review_policy"),
        ("unregistered", True, "register_local"),
        ("available", False, "ready_to_resolve"),
    ],
)
@pytest.mark.parametrize("name", LOCAL_PROFILES)
def test_inspect_local_router_maps_every_state_for_every_profile(monkeypatch, name, state, null, action):
    settings = parse_settings(read_profile(name)).settings
    _forbid_external_access(monkeypatch)
    router = _view(settings, state)
    assert inspect_local_router(router) == {
        "profile": name,
        "capabilities": {cap: {"state": state, "null": null, "next_action": action} for cap in CAPS},
    }
    assert router.asked == list(CAPS) and all(type(asked) is str for asked in router.asked)


def test_inspect_local_router_reports_mixed_states_and_exposes_metadata_only(monkeypatch):
    locator = "SENTINEL_LOCATOR"
    endpoint = "https://sentinel-endpoint.invalid/v1"
    model, provider = "sentinel-model", "sentinel-provider"
    composed = compose_settings(
        read_profile("intelligent"),
        {},
        {
            "decision": {
                "enabled": True,
                "provider": provider,
                "model": model,
                "endpoint": endpoint,
                "secret_ref": {"kind": "env", "locator": locator},
            },
            "llm": enabled(provider, model=model, secret_ref={"kind": "file", "locator": "/synthetic/sentinel-key"}),
        },
    )
    assert composed.valid and composed.settings.decision.capability.enabled
    settings = composed.settings
    _forbid_external_access(monkeypatch)
    router = _view(
        settings, {"reranker": "disabled", "decision": "available", "llm": "blocked", "prediction": "unregistered"}
    )
    view = inspect_local_router(router)
    assert view == {
        "profile": "intelligent",
        "capabilities": {
            "reranker": {"state": "disabled", "null": True, "next_action": "disabled"},
            "decision": {"state": "available", "null": False, "next_action": "ready_to_resolve"},
            "llm": {"state": "blocked", "null": True, "next_action": "review_policy"},
            "prediction": {"state": "unregistered", "null": True, "next_action": "register_local"},
        },
    }
    assert set(view) == {"profile", "capabilities"} and list(view["capabilities"]) == list(CAPS)
    for entry in view["capabilities"].values():
        assert set(entry) == {"state", "null", "next_action"} and type(entry["null"]) is bool
    for sentinel in (
        locator,
        endpoint,
        model,
        provider,
        "sentinel",
        "SENTINEL",
        "/synthetic/sentinel-key",
        "synthetic",
    ):
        assert sentinel not in repr(view)
    assert router.asked == list(CAPS)


def test_inspect_local_router_returns_independent_dicts(monkeypatch):
    settings = parse_settings(read_profile("lite")).settings
    _forbid_external_access(monkeypatch)
    router = _view(settings, "available")
    first, second = inspect_local_router(router), inspect_local_router(router)
    assert first == second and first is not second
    first["capabilities"]["llm"]["null"] = "mutated"
    assert second["capabilities"]["llm"]["null"] is False
    empty, other = inspect_local_router(None), inspect_local_router(object())
    assert empty == other == {"profile": None, "capabilities": {}}
    assert empty is not other and empty["capabilities"] is not other["capabilities"]


class _Poison:
    def __repr__(self):
        raise AssertionError("input repr executed")


_BAD_PROFILES = (None, "openrouter-decision", "other", "LITE", "lite ", 1, _Poison())
_BAD_STATES = ("ready", "AVAILABLE", "", None, 1, Capability.DECISION, _Poison(), b"available")
_BAD_ROUTERS = (
    None,
    object(),
    7,
    _Poison(),
    type("NoSettings", (), {"inspect": lambda self, capability: "available"})(),
    type("NoInspect", (), {"settings": _settings("lite")})(),
    _view(_settings("lite"), RuntimeError("secret-value-sentinel")),
    _view(_settings("lite"), {"decision": "available", "llm": RuntimeError("secret-value-sentinel")}),
    *(_view(_settings(p), "available") for p in _BAD_PROFILES),
    *(_view(_settings("lite"), s) for s in _BAD_STATES),
)


@pytest.mark.parametrize("router", _BAD_ROUTERS, ids=range(len(_BAD_ROUTERS)))
def test_inspect_local_router_falls_back_on_missing_or_malformed_metadata(monkeypatch, router):
    _forbid_external_access(monkeypatch)
    view = inspect_local_router(router)
    assert view == {"profile": None, "capabilities": {}}
    assert "secret-value-sentinel" not in repr(view)


def test_inspect_local_router_accepts_capability_objects_without_guessing(monkeypatch):
    # A router answering with a plain known name is all the view needs; it must
    # not probe other names, providers, endpoints or health to fill the table.
    settings = parse_settings(read_profile("standard")).settings
    _forbid_external_access(monkeypatch)
    router = _view(settings, "disabled")
    assert inspect_local_router(router)["capabilities"] == {
        cap: {"state": "disabled", "null": True, "next_action": "disabled"} for cap in CAPS
    }
    assert router.asked == ["reranker", "decision", "llm", "prediction"]


# --- JOIN-29: real profile + real registry + real ledger through the operator API. ---
# No mocks of the router, registry or ledger; only synthetic local providers.


def test_join29_offline(tmp_path):
    import asyncio
    from dataclasses import asdict, replace
    from datetime import datetime, timezone
    from decimal import Decimal

    from strata_memory.algorithms import decision_contracts as d
    from strata_memory.intelligence import contracts
    from strata_memory.intelligence.configuration import inspect_local_router
    from strata_memory.intelligence.local_budget import LocalBudget
    from tests.test_local_budget import allow, bill, request

    ledger = LocalBudget.create(tmp_path / "day.sqlite", "0.10", {"test": "0.10"}, {"day": "0.10"})
    ledgers = {"day": ledger}
    overrides = {
        "decision": {"enabled": True, "provider": "local", "model": "example", "revision": "v1", "budget_ref": "day"}
    }

    def open(ledgers_value):
        router = None
        try:
            from strata_memory.intelligence.configuration import open_local_router as entry
        except ImportError:  # old control: no operator entry point at all
            entry = None
        if entry is not None:
            try:
                router = entry("lite", overrides=overrides, ledgers=ledgers_value)
            except ValueError as info:
                if str(info) != "LOCAL_PROFILE_UNAVAILABLE":
                    raise
                router = None  # old control: engine absent behind the entry point
        return router

    router = open(ledgers)
    assert router is not None
    assert type(router.settings.profile) is str and router.settings.profile == "lite"
    assert router.registry is router.registry
    decision = router.settings.decision
    assert decision.capability.enabled and decision.capability.provider == "local"
    assert decision.capability.model == "example" and decision.capability.revision == "v1"
    assert decision.budget_ref == "day" and decision.secret_ref is None and not decision.capability.endpoint
    for cap in ("reranker", "llm", "prediction"):
        assert getattr(router.settings, cap).capability.enabled is False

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

    off = {cap: {"state": "disabled", "null": True, "next_action": "disabled"} for cap in CAPS}

    # Before registration: metadata only, nothing constructed, Decision not resolvable directly.
    assert [router.inspect(name) for name in CAPS] == ["disabled", "unregistered", "disabled", "disabled"]
    assert inspect_local_router(router) == {
        "profile": "lite",
        "capabilities": {
            **off,
            "decision": {"state": "unregistered", "null": True, "next_action": "register_local"},
        },
    }
    assert router.inspect(Capability.DECISION) == "unregistered"
    denied = router.resolve_local(Capability.DECISION)
    assert denied.status == "unsupported" and denied.reason_code == "PROVIDER_UNREGISTERED"
    assert isinstance(denied.provider, contracts.NullProvider)
    assert asyncio.run(denied.provider.decide({})).status == "unsupported"
    assert router.resolve_local("llm").reason_code == "DISABLED"
    assert calls == [] and not router.registry._cache

    router.registry.register("decision", "local", lambda config: Local())
    assert [router.inspect(name) for name in CAPS] == ["disabled", "available", "disabled", "disabled"]
    assert inspect_local_router(router) == {
        "profile": "lite",
        "capabilities": {
            **off,
            "decision": {"state": "available", "null": False, "next_action": "ready_to_resolve"},
        },
    }
    # "available" is a registered offline path only: the probe constructed nothing.
    denied = router.resolve_local("decision")
    assert denied.reason_code == "DECISION_ROUTE_REQUIRED" and isinstance(denied.provider, contracts.NullProvider)
    assert not router.registry._cache and calls == []
    with pytest.raises(ValueError):
        router.registry.register("decision", "local", lambda config: Local())
    with pytest.raises(ValueError):
        router.inspect("prediction-research")  # not a capability name: no guessing
    with pytest.raises(TypeError):
        router.inspect(1)

    # No enabled predictive path on this router, even with a trusted prediction factory registered.
    def never(config):
        raise AssertionError("prediction provider constructed on a disabled path")

    router.registry.register("prediction", "local", never)
    assert router.inspect("prediction") == "disabled"
    predictive = router.resolve_local("prediction")
    assert predictive.status == "disabled" and predictive.reason_code == "DISABLED"
    assert isinstance(predictive.provider, contracts.NullProvider) and not router.registry._cache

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

    async def run(router_value=router, request_value=query, budget_value=budget):
        return await router_value.decide(
            request_value,
            budget_value,
            permit=allow,
            accountant=allow,
            observe=lambda row, out: bill(row),
            prove=allow,
        )

    before = ledger.exposure(authorize=allow)
    assert before["frozen"] is False and before["states"]["settled"] == 0
    result = asyncio.run(run())
    assert type(result) is d.DecisionResponse and result.status == "ok"
    assert result.model.actual_model == "example" and result.model.model_revision == "v1"
    assert result._bound_request == replace(query, reservation_id=calls[0])
    assert len(calls) == 1 and calls[0]
    row = ledger.apply(budget, authorize=allow).reservation
    assert row.state == "settled" and row.reservation_id == calls[0]
    exposure = ledger.exposure(authorize=allow)
    assert exposure["frozen"] is False and exposure["states"] == {**before["states"], "settled": 1}
    assert exposure["total"]["held"] == exposure["batches"]["day"]["held"] == 0
    assert exposure["total"]["available"] == before["total"]["available"]
    assert exposure["batches"]["day"]["available"] == before["batches"]["day"]["available"]

    # Replay never reaches the provider a second time; accounting stays as it was.
    replay = asyncio.run(run())
    assert replay.status == "unavailable" and replay.reason_code == "NO_NEW_RESERVATION"
    assert len(calls) == 1
    assert ledger.exposure(authorize=allow) == exposure

    # Wrong or absent ledger: blocked before any factory or spend.
    for bound_ledgers in ({}, {"other": ledger}):
        blocked = open(bound_ledgers)
        assert blocked is not None and blocked.inspect("decision") == "blocked"
        blocked.registry.register("decision", "local", lambda config: calls.append("constructed") or Local())
        refused = asyncio.run(run(router_value=blocked))
        assert refused.status == "unavailable" and refused.reason_code == "ROUTE_BLOCKED"
        assert asyncio.run(blocked.resolve_local("decision").provider.decide({})).status == "unavailable"
        assert calls == [row.reservation_id] and not blocked.registry._cache
    assert ledger.exposure(authorize=allow) == exposure

    # Unknown/mismatched bound identity refuses without sending or reserving.
    mismatches = [
        (replace(query, model=d.RequestedModel("local", "other")), budget, "BINDING_MISMATCH"),
        (replace(query, model=d.RequestedModel("other", "example")), budget, "BINDING_MISMATCH"),
        (replace(query, scope=replace(query.scope, project_id="other")), budget, "BINDING_MISMATCH"),
        (replace(query, request_id="two"), budget, "BINDING_MISMATCH"),
        (query, request("two"), "BINDING_MISMATCH"),
        ({}, budget, "INVALID_REQUEST"),
        (query, {}, "INVALID_REQUEST"),
    ]
    for request_value, budget_value, code in mismatches:
        refused = asyncio.run(run(request_value=request_value, budget_value=budget_value))
        assert refused.status == "unavailable" and refused.reason_code == code
        assert calls == [row.reservation_id]
    zero = replace(budget)
    object.__setattr__(zero, "amount_usd", "0")
    assert asyncio.run(run(budget_value=zero)).reason_code == "INVALID_REQUEST"
    assert calls == [row.reservation_id]
    assert ledger.exposure(authorize=allow) == exposure
    # The ledger still holds exactly one settled row; an over-limit hold is denied.
    assert ledger.apply(request("two", amount="0.20"), authorize=allow).reason == "BUDGET_DENIED"
    assert ledger.exposure(authorize=allow) == exposure


# --- UX-MODEL-48 (SOLO): Decision-only providers and loopback-only systemone config. ---
# Offline raw configuration only: no provider calls, router construction or environment.


UX48_MODELS = ("Intern-Decision-0.8B", "Intern-Decision-2B", "Intern-Decision-4B")


def _ux48_systemone(**extra):
    return {"enabled": True, "provider": "systemone", "model": UX48_MODELS[1], **extra}


def _ux48_issues(result):
    return {(issue.path, issue.code) for issue in result.issues}


def test_ux48_decision_only_providers_refused_under_every_other_capability(monkeypatch):
    _forbid_external_access(monkeypatch)
    shapes = {
        "systemone": {"model": UX48_MODELS[0]},
        "openrouter_jev": {"model": "typesafe/jev-1.14", "endpoint": OR_URL},
    }
    for provider, shape in shapes.items():
        for cap in ("reranker", "llm", "prediction"):
            raw = {
                cap: {"enabled": True, "provider": provider, **shape},
                "decision": enabled(provider, **shape),
                "llm" if cap != "llm" else "prediction": enabled(),
            }
            result = parse_settings(raw)
            assert not result.valid
            assert ("$." + cap + ".provider", "INVALID_REFERENCE") in _ux48_issues(result)
            # The offending route is replaced by the inert default; others are untouched.
            refused = getattr(result.settings, cap)
            assert refused == getattr(parse_settings({}).settings, cap)
            assert refused.capability.enabled is False and refused.capability.provider == "none"
            assert result.settings.decision.capability.provider == provider
            assert getattr(result.settings, "llm" if cap != "llm" else "prediction").capability.enabled
            # Disabled under the same capability: still accepted and preserved as-is.
            kept = parse_settings({cap: {"enabled": False, "provider": provider, **shape}})
            assert kept.valid
            assert getattr(kept.settings, cap).capability.provider == provider
            assert getattr(kept.settings, cap).capability.enabled is False


def test_ux48_systemone_model_set_matches_the_loopback_deployment_exactly(monkeypatch):
    from strata_memory.intelligence import configuration
    from strata_memory.intelligence.providers.systemone import Deployment

    _forbid_external_access(monkeypatch)
    assert tuple(configuration._SYSTEMONE_MODELS) == UX48_MODELS
    for model in UX48_MODELS:
        assert type(Deployment(model, "r1", "cal")) is Deployment  # pure dataclass, no I/O
        route = parse_settings({"decision": _ux48_systemone(model=model)})
        assert route.valid and route.settings.decision.capability.enabled
        config = route.settings.decision.capability
        assert (config.provider, config.model, config.revision, config.endpoint) == ("systemone", model, "", "")
        assert route.settings.decision.secret_ref is None
    for model in (
        "intern-decision-0.8b",
        "Intern-Decision-1B",
        "Intern-Decision-8B",
        "Intern-Decision-2B ",
        " latest",
        "",
    ):
        with pytest.raises(ValueError):
            Deployment(model, "r1", "cal")
        result = parse_settings({"decision": _ux48_systemone(model=model), "llm": enabled()})
        assert not result.valid and not result.settings.decision.capability.enabled
        assert result.settings.llm.capability.enabled
        assert ("$.decision.model", "INVALID_REFERENCE") in _ux48_issues(result)


def test_ux48_systemone_optional_revision_must_be_printable_trimmed_and_bounded(monkeypatch):
    _forbid_external_access(monkeypatch)

    class _Str(str):
        pass

    good = ["", "r1", "a-b_c.1+sha:7", "x" * 128]
    for revision in good:
        result = parse_settings({"decision": _ux48_systemone(revision=revision)})
        assert result.valid, revision
        assert result.settings.decision.capability.revision == revision
    bad = [" r1", "r1 ", "r1\n", "r\t1", "r1\x7f", "r\x001", "r1\xa0", "r1\ud800", "x" * 129]
    for revision in bad:
        result = parse_settings({"decision": _ux48_systemone(revision=revision), "llm": enabled()})
        assert not result.valid, repr(revision)
        assert not result.settings.decision.capability.enabled
        assert result.settings.llm.capability.enabled
        assert ("$.decision.revision", "INVALID_REFERENCE") in _ux48_issues(result)
        assert "x" * 129 not in repr(result)
    # Non-plain values keep the pre-existing type rejection (bool, str subclass included).
    for revision in (True, 1, None, [], _Str("r1")):
        result = parse_settings({"decision": _ux48_systemone(revision=revision)})
        assert not result.valid
        assert ("$.decision.revision", "INVALID_TYPE") in _ux48_issues(result)
        assert not result.settings.decision.capability.enabled


def test_ux48_systemone_is_loopback_via_deployment_only(monkeypatch):
    _forbid_external_access(monkeypatch)
    endpoints = [
        "http://127.0.0.1:23333/v1/systemone",
        "http://localhost:23333/v1/systemone",
        "https://sentinel-endpoint.invalid/v1/systemone",
    ]
    for endpoint in endpoints:
        result = parse_settings({"decision": _ux48_systemone(endpoint=endpoint)})
        assert not result.valid and ("$.decision.endpoint", "INVALID_REFERENCE") in _ux48_issues(result)
        assert not result.settings.decision.capability.enabled
    secret = {"kind": "env", "locator": "SENTINEL_SYSTEMONE_KEY"}
    result = parse_settings({"decision": _ux48_systemone(secret_ref=secret)})
    assert not result.valid and ("$.decision.secret_ref", "INVALID_REFERENCE") in _ux48_issues(result)
    assert not result.settings.decision.capability.enabled
    both = parse_settings({"decision": _ux48_systemone(endpoint=endpoints[0], secret_ref=secret)})
    assert not both.valid
    assert {
        ("$.decision.endpoint", "INVALID_REFERENCE"),
        ("$.decision.secret_ref", "INVALID_REFERENCE"),
    } <= _ux48_issues(both)
    for result in (result, both):
        assert "SENTINEL_SYSTEMONE_KEY" not in repr(result) and "sentinel-endpoint" not in repr(result)
    # A budget host handle is the only reference the loopback route may carry.
    budgeted = parse_settings({"decision": _ux48_systemone(budget_ref="day")})
    assert budgeted.valid and budgeted.settings.decision.budget_ref == "day"


def test_ux48_disabled_settings_profiles_and_other_providers_are_preserved(monkeypatch):
    templates = {name: read_profile(name) for name in LOCAL_PROFILES + ("openrouter-decision",)}
    _forbid_external_access(monkeypatch)
    # Disabled Decision-only routes keep whatever the operator wrote, under any capability.
    disabled = {
        "decision": {
            "enabled": False,
            "provider": "systemone",
            "model": "anything",
            "endpoint": OR_URL,
            "secret_ref": {"kind": "env", "locator": "SENTINEL_SYSTEMONE_KEY"},
        },
        "llm": {"enabled": False, "provider": "openrouter_jev", "model": "latest"},
    }
    result = parse_settings(disabled)
    assert result.valid and all_off(result)
    assert result.settings.decision.capability.model == "anything"
    assert result.settings.decision.secret_ref.locator == "SENTINEL_SYSTEMONE_KEY"
    assert result.settings.llm.capability.provider == "openrouter_jev"
    for name, template in templates.items():
        assert parse_settings(template).valid
    intelligent = parse_settings(templates["intelligent"]).settings.decision
    assert intelligent.capability.provider == "openrouter_jev" and intelligent.capability.enabled is False
    # Other enabled providers are unaffected, including loopback-style endpoints.
    for provider in ("synthetic", "local", "siliconflow", "openai"):
        for cap in CAPS:
            route = enabled(provider, revision="v1")
            if cap != "decision":
                route["endpoint"] = "http://127.0.0.1:9000/v1/x"
            result = parse_settings({cap: route})
            assert result.valid, (provider, cap)
            assert getattr(result.settings, cap).capability.enabled


def test_ux48_operator_entry_applies_the_same_gate_before_any_construction(monkeypatch):
    calls = _stub_local_router(monkeypatch)
    on = {"enabled": True, "provider": "systemone", "model": UX48_MODELS[2], "revision": "r1"}
    for cap in ("reranker", "llm", "prediction"):
        with pytest.raises(ValueError) as info:
            open_local_router("lite", overrides={cap: on}, ledgers={})
        _assert_fixed_error(info)
    assert calls == []
    router = open_local_router("lite", overrides={"decision": on}, ledgers={})
    assert isinstance(router, _StubRouter) and len(calls) == 1
    decision = parse_settings(calls[0][0]).settings.decision
    assert decision.capability.enabled and decision.capability.model == UX48_MODELS[2]
    assert decision.capability.revision == "r1" and decision.secret_ref is None and not decision.capability.endpoint
    assert inspect_local_router(router) == {"profile": None, "capabilities": {}}


# --- JOIN-48: real LocalRouter + real ledger + real register_systemone, metadata only. ---
# Configuration (UX-MODEL-48) accepts the route; the pinned deployment metadata
# (CORE-MODEL-48) decides availability at inspection. Nothing is constructed,
# sent, approved or spent here: no factory invocation, credentials, HTTP or live assets.


def test_join48_deployment(tmp_path):
    from strata_memory.intelligence.local_budget import LocalBudget
    from strata_memory.intelligence.providers.systemone import Deployment, register_systemone

    ledger = LocalBudget.create(tmp_path / "day.sqlite", "0.10", {"test": "0.10"}, {"day": "0.10"})
    model = UX48_MODELS[1]
    raw = {
        "decision": {"enabled": True, "provider": "systemone", "model": model, "revision": "v2", "budget_ref": "day"}
    }
    off = {cap: {"state": "disabled", "null": True, "next_action": "disabled"} for cap in CAPS if cap != "decision"}

    def blocked_view():
        return {
            "profile": "lite",
            "capabilities": {
                **off,
                "decision": {"state": "blocked", "null": True, "next_action": "review_policy"},
            },
        }

    def available_view():
        return {
            "profile": "lite",
            "capabilities": {
                **off,
                "decision": {"state": "available", "null": False, "next_action": "ready_to_resolve"},
            },
        }

    def approve(deployment, request):
        raise AssertionError("approval must not be consulted from inspection")

    # Route is valid configuration; deployment pinned to another revision than configured v2.
    router = open_local_router("lite", overrides=raw, ledgers={"day": ledger})
    assert type(router.settings.profile) is str and router.settings.profile == "lite"
    route = router.settings.decision
    assert route.capability.enabled and route.capability.provider == "systemone"
    assert route.capability.model == model and route.capability.revision == "v2"
    assert route.budget_ref == "day" and route.secret_ref is None and not route.capability.endpoint
    assert inspect_local_router(router)["capabilities"]["decision"]["state"] == "unregistered"  # not yet registered

    register_systemone(router.registry, Deployment(model, "v1", "cal"), approve)
    view = inspect_local_router(router)
    # Decisive: configured v2 against pinned v1 is blocked, not available.
    assert view["capabilities"]["decision"]["state"] == "blocked"
    assert view == blocked_view()
    assert set(view) == {"profile", "capabilities"} and list(view["capabilities"]) == list(CAPS)
    for entry in view["capabilities"].values():
        assert set(entry) == {"state", "null", "next_action"} and type(entry["null"]) is bool
    for sentinel in (model, "v2", "v1", "cal", "systemone", "Intern-Decision"):
        assert sentinel not in repr(view)

    # Matching deployment on a fresh router and ledger handle: available, still metadata only.
    matching = open_local_router("lite", overrides=raw, ledgers={"day": ledger})
    register_systemone(matching.registry, Deployment(model, "v2", "cal"), approve)
    assert inspect_local_router(matching) == available_view()

    # Unspecified configured revision stays compatible with any pinned revision.
    unpinned = open_local_router(
        "lite", overrides={"decision": {**raw["decision"], "revision": ""}}, ledgers={"day": ledger}
    )
    register_systemone(unpinned.registry, Deployment(model, "v1", "cal"), approve)
    assert inspect_local_router(unpinned) == available_view()

    # Inspecting never built a provider or spent budget on any router.
    for probed in (router, matching, unpinned):
        assert not probed.registry._cache
    exposure = ledger.exposure(authorize=lambda instance: True)  # read-only snapshot of the temp ledger
    assert set(exposure["states"].values()) == {0} and exposure["frozen"] is False
