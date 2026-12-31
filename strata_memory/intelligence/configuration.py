"""Pure opt-in settings. Valid configuration is not permission or availability.

Only read_profile performs I/O, against an enumerated package resource. Parsing
consults no provider, registry, environment, secret resolver or ledger. The
operator entry points at the bottom only hand already-parsed data to the
trusted local router and report its metadata; they never construct providers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from ..config import Config
from .contracts import CapabilityConfig

_CAPABILITIES = ("reranker", "decision", "llm", "prediction")
_PROFILES = ("lite", "standard", "intelligent", "predictive-research")
_PROFILE_FILES = {name: name + ".json" for name in (*_PROFILES, "openrouter-decision")}
_ROOT_FIELDS = frozenset(("schema_version", "profile", "config_revision", *_CAPABILITIES))
_ROUTE_FIELDS = frozenset(
    (
        "enabled",
        "provider",
        "model",
        "revision",
        "endpoint",
        "timeout_ms",
        "max_inflight",
        "mode",
        "secret_ref",
        "budget_ref",
    )
)
_OR_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
# Providers that exist for Decision only; any other capability refuses them.
_DECISION_ONLY_PROVIDERS = frozenset(("systemone", "openrouter_jev"))
# Exact model set of the trusted loopback Deployment (providers.systemone), kept
# as static data so parsing never imports a provider module.
_SYSTEMONE_MODELS = ("Intern-Decision-0.8B", "Intern-Decision-2B", "Intern-Decision-4B")

# Static profile data, not wire or response validation. No runtime override.
JEV_LIMITS = MappingProxyType(
    {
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
)


@dataclass(frozen=True)
class SecretReference:
    kind: str
    locator: str


@dataclass(frozen=True)
class RouteSettings:
    capability: CapabilityConfig = field(default_factory=CapabilityConfig)
    timeout_ms: int = 5000
    max_inflight: int = 1
    mode: str = "shadow"
    secret_ref: SecretReference | None = None
    budget_ref: str | None = None


@dataclass(frozen=True)
class Settings:
    schema_version: int = 1
    profile: str = "lite"
    config_revision: str = "static-v1"
    reranker: RouteSettings = field(default_factory=lambda: RouteSettings(timeout_ms=3000))
    decision: RouteSettings = field(default_factory=RouteSettings)
    llm: RouteSettings = field(default_factory=RouteSettings)
    prediction: RouteSettings = field(default_factory=RouteSettings)


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    code: str


@dataclass(frozen=True)
class ParseResult:
    settings: Settings
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.issues


def _unknown(raw: Mapping, fields: frozenset, path: str) -> list[ValidationIssue]:
    # Neither an unknown key nor its value may appear in diagnostics.
    if any(type(key) is not str or key not in fields for key in raw):
        return [ValidationIssue(path + ".<unknown>", "UNKNOWN_FIELD")]
    return []


def _endpoint_valid(value: str) -> bool:
    if not value:
        return True
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return False
    try:
        url = urlsplit(value)
        port = url.port  # Reject malformed ports without ever resolving DNS.
        return bool(
            url.hostname
            and url.username is None
            and url.password is None
            and "#" not in value
            and (port is None or 0 < port <= 65535)
            and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))
        )
    except ValueError:
        return False


def _route(raw: object, capability: str) -> tuple[RouteSettings, list[ValidationIssue]]:
    default = RouteSettings(timeout_ms=3000 if capability == "reranker" else 5000)
    path = "$." + capability
    if not isinstance(raw, Mapping):
        return default, [ValidationIssue(path, "INVALID_TYPE")]
    issues = _unknown(raw, _ROUTE_FIELDS, path)

    def error(name: str, code: str = "INVALID_TYPE") -> None:
        issues.append(ValidationIssue(path + "." + name, code))

    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        error("enabled")
    strings = {}
    for name, fallback in (("provider", "none"), ("model", ""), ("revision", ""), ("endpoint", "")):
        value = raw.get(name, fallback)
        if type(value) is not str:
            error(name)
        else:
            strings[name] = value
    provider = strings.get("provider", "")
    if "provider" in strings and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", provider):
        error("provider", "INVALID_REFERENCE")
    if "endpoint" in strings and not _endpoint_valid(strings["endpoint"]):
        error("endpoint", "INVALID_REFERENCE")
    numbers = {}
    for name, fallback, maximum in (("timeout_ms", default.timeout_ms, 60000), ("max_inflight", 1, 32)):
        value = raw.get(name, fallback)
        if type(value) is not int:
            error(name)
        elif not 1 <= value <= maximum:
            error(name, "OUT_OF_RANGE")
        else:
            numbers[name] = value
    mode = raw.get("mode", "shadow")
    if type(mode) is not str or mode != "shadow":
        error("mode", "INVALID_REFERENCE")
    budget_ref = raw.get("budget_ref")
    if budget_ref is not None and (type(budget_ref) is not str or not budget_ref.strip() or "\0" in budget_ref):
        error("budget_ref", "INVALID_REFERENCE")
    reference = None
    ref = raw.get("secret_ref")
    if ref is not None:
        if not isinstance(ref, Mapping):
            error("secret_ref")
        else:
            issues.extend(_unknown(ref, frozenset(("kind", "locator")), path + ".secret_ref"))
            kind, locator = ref.get("kind"), ref.get("locator")
            if type(kind) is not str or kind not in ("env", "file"):
                error("secret_ref.kind", "INVALID_REFERENCE")
            if type(locator) is not str or not locator or "\0" in locator:
                error("secret_ref.locator", "INVALID_REFERENCE")
            elif kind == "env" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", locator):
                error("secret_ref.locator", "INVALID_REFERENCE")
            elif kind == "file" and not locator.startswith("/"):
                error("secret_ref.locator", "INVALID_REFERENCE")
            elif kind in ("env", "file"):
                reference = SecretReference(kind, locator)
    if enabled is True:
        if provider == "none" or not strings.get("model", "").strip():
            error("enabled", "INCOMPLETE_ROUTE")
        if provider in _DECISION_ONLY_PROVIDERS and capability != "decision":
            # A Decision-only provider can never be enabled under another capability.
            error("provider", "INVALID_REFERENCE")
        elif provider == "openrouter_jev":
            if strings.get("model") != "typesafe/jev-1.14":
                error("model", "INVALID_REFERENCE")
            if strings.get("endpoint") != _OR_ENDPOINT:
                error("endpoint", "INVALID_REFERENCE")
        elif provider == "systemone":
            # Loopback via the trusted deployment only: no configured endpoint or
            # secret. Model is the exact Deployment set; an optional revision is
            # matched against the deployment at construction, never resolved here.
            if strings.get("model") not in _SYSTEMONE_MODELS:
                error("model", "INVALID_REFERENCE")
            if strings.get("endpoint"):
                error("endpoint", "INVALID_REFERENCE")
            if ref is not None:
                error("secret_ref", "INVALID_REFERENCE")
            revision = strings.get("revision", "")
            if revision and not (len(revision) <= 128 and revision == revision.strip() and revision.isprintable()):
                error("revision", "INVALID_REFERENCE")
    if issues:
        # Do not preserve invalid values in the disabled result's repr either.
        return default, issues
    return RouteSettings(
        capability=CapabilityConfig(enabled=enabled, **strings),
        timeout_ms=numbers["timeout_ms"],
        max_inflight=numbers["max_inflight"],
        mode=mode,
        secret_ref=reference,
        budget_ref=budget_ref,
    ), []


def parse_settings(raw: Mapping) -> ParseResult:
    """Parse already-loaded JSON data, without accessing any external state."""
    if not isinstance(raw, Mapping):
        return ParseResult(Settings(), (ValidationIssue("$", "INVALID_TYPE"),))
    issues = _unknown(raw, _ROOT_FIELDS, "$")
    version = raw.get("schema_version", 1)
    profile = raw.get("profile", "lite")
    revision = raw.get("config_revision", "static-v1")
    if type(version) is not int:
        issues.append(ValidationIssue("$.schema_version", "INVALID_TYPE"))
    elif version != 1:
        issues.append(ValidationIssue("$.schema_version", "UNSUPPORTED_SCHEMA"))
    if type(profile) is not str or profile not in _PROFILES:
        issues.append(ValidationIssue("$.profile", "UNKNOWN_PROFILE"))
    if type(revision) is not str or not revision.strip():
        issues.append(ValidationIssue("$.config_revision", "INVALID_TYPE"))
    if issues:
        return ParseResult(Settings(), tuple(issues))
    routes = {}
    for capability in _CAPABILITIES:
        routes[capability], errors = _route(raw.get(capability, {}), capability)
        issues.extend(errors)
    return ParseResult(Settings(profile=profile, config_revision=revision, **routes), tuple(issues))


def _merge_layers(profile: Mapping, saved_models: Mapping, overrides: Mapping) -> dict | None:
    """Merge three in-memory layers into one raw dict; None if any layer is not a Mapping.

    Only the root and capability objects merge. References replace atomically,
    so an incomplete new reference cannot inherit an old credential kind.
    """
    merged = {}
    for layer in (profile, saved_models, overrides):
        if not isinstance(layer, Mapping):
            return None
        for key, value in layer.items():
            if type(key) is str and key in _CAPABILITIES and isinstance(value, Mapping):
                previous = merged.get(key)
                route = dict(previous) if isinstance(previous, Mapping) else {}
                route.update(value)
                merged[key] = route
            else:
                merged[key] = value
    return merged


def compose_settings(profile: Mapping, saved_models: Mapping, overrides: Mapping) -> ParseResult:
    """Merge three in-memory layers; None is never treated as a missing value."""
    merged = _merge_layers(profile, saved_models, overrides)
    if merged is None:
        return ParseResult(Settings(), (ValidationIssue("$", "INVALID_TYPE"),))
    return parse_settings(merged)


def read_profile(name: str) -> Mapping:
    """Read only a fixed package file. This is not a user-config loader."""
    if type(name) is not str or name not in _PROFILE_FILES:
        raise ValueError("Unknown profile")
    path = Path(__file__).parent / "profiles" / _PROFILE_FILES[name]
    return json.loads(path.read_text(encoding="utf-8"))


def from_legacy_config(legacy: Config, explicit_models: Mapping | None = None) -> ParseResult:
    """Leave the loaded legacy Config entirely untouched, including its secrets."""
    if not isinstance(legacy, Config):
        raise TypeError("Config instance required")
    return parse_settings({} if explicit_models is None else explicit_models)


# Operator entry points. "available" only means a registered offline path exists;
# it is never evidence of model readiness.
_LOCAL_ROUTER_STATES = MappingProxyType(
    {
        "disabled": "disabled",
        "blocked": "review_policy",
        "unregistered": "register_local",
        "available": "ready_to_resolve",
    }
)
_LOCAL_PROFILE_UNAVAILABLE = "LOCAL_PROFILE_UNAVAILABLE"


def open_local_router(profile, *, overrides, ledgers):
    """Build the trusted offline router for one enumerated profile, or fail closed.

    ``profile`` must be exactly one of the four local profile names; the
    openrouter-decision template is not an operator profile. ``overrides`` must
    be an exact dict of capability names to exact dicts and is merged on top of
    the profile with compose_settings semantics, so no root field (profile,
    schema_version, config_revision) can be substituted. ``ledgers`` is handed
    to the router unchanged. The only I/O is read_profile. Every failure,
    including an absent router implementation, surfaces as one fixed
    ValueError without a chained cause, so no raw error text escapes.
    """
    try:
        if type(profile) is not str or profile not in _PROFILES:
            raise ValueError(_LOCAL_PROFILE_UNAVAILABLE)
        if type(overrides) is not dict or any(
            type(key) is not str or key not in _CAPABILITIES or type(value) is not dict
            for key, value in overrides.items()
        ):
            raise ValueError(_LOCAL_PROFILE_UNAVAILABLE)
        raw = _merge_layers(read_profile(profile), {}, overrides)
        if raw is None or not parse_settings(raw).valid:
            raise ValueError(_LOCAL_PROFILE_UNAVAILABLE)
        # Late lookup: the router implementation is resolved at call time only.
        from . import registry

        router = registry.LocalRouter(raw, ledgers=ledgers)
    except Exception:
        raise ValueError(_LOCAL_PROFILE_UNAVAILABLE) from None
    return router


def _invalid_router_view() -> dict:
    return {"profile": None, "capabilities": {}}


def inspect_local_router(router) -> dict:
    """Return metadata only: profile plus state/null/next_action per capability.

    The view never contains locators, providers, endpoints, models or raw error
    text, and it never constructs a provider. Any missing or malformed metadata
    yields the exact empty view instead of raising.
    """
    try:
        profile = router.settings.profile
        if type(profile) is not str or profile not in _PROFILES:
            return _invalid_router_view()
        capabilities = {}
        for name in _CAPABILITIES:
            state = router.inspect(name)
            if type(state) is not str or state not in _LOCAL_ROUTER_STATES:
                return _invalid_router_view()
            available = state == "available"
            capabilities[name] = {
                "state": state,
                "null": not available,
                "next_action": _LOCAL_ROUTER_STATES[state],
            }
        return {"profile": profile, "capabilities": capabilities}
    except Exception:
        return _invalid_router_view()
