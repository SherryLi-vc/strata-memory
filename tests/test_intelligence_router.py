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
    parse_settings,
    read_profile,
)

CAPS = ("reranker", "decision", "llm", "prediction")
OR_URL = "https://openrouter.ai/api/alpha/decisions"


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
