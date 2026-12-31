"""Offline, synthetic shadow probes only. No production wire or fact writes."""

import hashlib
import inspect
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from .configuration import RouteSettings
from .contracts import CapabilityConfig, CapabilityResult, NullProvider
from .decision_health import ProviderCall

_DOMAINS = ("salience", "retrieval", "episodic", "decision", "consolidation")
_INPUT = {"context_ref", "candidate_refs", "encoder_identity", "horizon_seconds"}
_OUTPUT = {
    "status",
    "prediction_type",
    "model_revision",
    "request_sha256",
    "candidate_refs",
    "scores",
    "uncertainty",
    "valid_until",
}


@dataclass(frozen=True)
class NullPredictor(NullProvider):
    status: str = field(default="unsupported", init=False)
    reason_code: str = field(default="UNSUPPORTED", init=False)


@dataclass(frozen=True, slots=True)
class Prediction:
    request_sha256: str
    model_revision: str
    candidate_refs: tuple[str, ...]
    scores: tuple[float, ...]
    uncertainty: float | None
    valid_until: datetime
    status: str = field(default="prediction", init=False)
    prediction_type: str = field(default="retrieval_relevance", init=False)
    synthetic_only: bool = field(default=True, init=False)
    calibration_status: str = field(default="unverified", init=False)


def _route(domain, route):
    if type(domain) is not str or domain not in _DOMAINS or type(route) is not RouteSettings:
        return False
    cfg = route.capability
    if type(cfg) is not CapabilityConfig or type(cfg.enabled) is not bool:
        return False
    if not cfg.enabled:
        return True
    return (
        type(route.mode) is str
        and route.mode == "shadow"
        and route.secret_ref is None
        and route.budget_ref is None
        and type(cfg.endpoint) is str
        and not cfg.endpoint
        and type(route.max_inflight) is int
        and 1 <= route.max_inflight <= 32
        and type(route.timeout_ms) is int
        and 1 <= route.timeout_ms <= 120000
        and all(
            type(s) is str and 0 < len(s) <= 256 and s.strip() == s for s in (cfg.provider, cfg.model, cfg.revision)
        )
    )


@dataclass(frozen=True, slots=True)
class ShadowSupport:
    domains: tuple[str, ...]
    encoder_identity: str
    max_candidates: int
    max_horizon_seconds: int

    def __post_init__(self):
        if not (
            type(self.domains) is tuple
            and 1 <= len(self.domains) <= len(_DOMAINS)
            and all(type(d) is str and d in _DOMAINS for d in self.domains)
            and len(set(self.domains)) == len(self.domains)
            and _ref(self.encoder_identity)
            and type(self.max_candidates) is int
            and 1 <= self.max_candidates <= 64
            and type(self.max_horizon_seconds) is int
            and 1 <= self.max_horizon_seconds <= 86400
        ):
            raise ValueError("INVALID_SUPPORT")


@dataclass(frozen=True, slots=True)
class Probe:
    status: str
    reason_code: str
    support: ShadowSupport | None = None


_ABSENT = object()


def _support(provider, domain, strict):
    # Never run a descriptor to discover capabilities. Detach the snapshot
    # from a mutable provider so an in-flight change cannot validate itself.
    info = inspect.getattr_static(provider, "prediction_support", _ABSENT)
    if info is _ABSENT:
        return Probe("unsupported", "UNDECLARED") if strict else Probe("ready", "READY")
    if type(info) is not ShadowSupport:
        return Probe("unavailable", "INVALID_SUPPORT")
    snapshot = ShadowSupport(info.domains, info.encoder_identity, info.max_candidates, info.max_horizon_seconds)
    if domain not in snapshot.domains:
        return Probe("unsupported", "DOMAIN_UNSUPPORTED")
    return Probe("ready", "READY", snapshot)


def _probe(domain, route, registry, *, strict):
    if not _route(domain, route):
        return Probe("unavailable", "INVALID_ROUTE")
    try:
        result = registry.resolve("prediction", route.capability, allow_external=False)
        if result.status != "ready":
            return Probe(result.status, result.reason_code)
        return _support(result.provider, domain, strict)
    except Exception:
        return Probe("unavailable", "PROBE_FAILED")


def local_probe(domain, route, registry):
    result = _probe(domain, route, registry, strict=False)
    return result.status, result.reason_code


def _ref(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _refs(seq):
    return type(seq) is tuple and 1 <= len(seq) <= 64 and all(map(_ref, seq)) and len(set(seq)) == len(seq)


def _snapshot(domain, request, cfg):
    if type(request) is not dict or len(request) not in (4, 5):
        raise ValueError
    data = request.copy()
    if not all(type(k) is str for k in data) or data.keys() not in (_INPUT, _INPUT | {"action_ref"}):
        raise ValueError
    if not _refs(data["candidate_refs"]) or not all(
        _ref(data[k]) for k in ("context_ref", "encoder_identity", "action_ref") if k in data
    ):
        raise ValueError
    seconds = data["horizon_seconds"]
    if type(seconds) is not int or not 1 <= seconds <= 86400:
        raise ValueError
    data.update(
        source_domain=domain,
        purpose="retrieval_relevance",
        model_revision=cfg.revision,
        model=cfg.model,
        provider=cfg.provider,
    )
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    data["request_sha256"] = hashlib.sha256(canonical).hexdigest()
    return MappingProxyType(data)


def _prob(n):
    return type(n) in (int, float) and 0 <= n <= 1 and math.isfinite(n)


def _decode(raw, req, started):
    if type(raw) is not dict or len(raw) != len(_OUTPUT):
        raise ValueError
    body = raw.copy()
    if not all(type(k) is str for k in body) or body.keys() != _OUTPUT:
        raise ValueError
    for k, v in (
        ("status", "prediction"),
        ("prediction_type", req["purpose"]),
        ("model_revision", req["model_revision"]),
        ("request_sha256", req["request_sha256"]),
    ):
        if type(body[k]) is not str or body[k] != v:
            raise ValueError
    refs = body["candidate_refs"]
    scores = body["scores"]
    uncertainty = body["uncertainty"]
    expiry = body["valid_until"]
    if (
        not _refs(refs)
        or refs != req["candidate_refs"]
        or type(scores) is not tuple
        or len(scores) != len(refs)
        or not all(map(_prob, scores))
    ):
        raise ValueError
    if uncertainty is not None and not _prob(uncertainty):
        raise ValueError
    if (
        type(expiry) is not datetime
        or expiry.tzinfo is not timezone.utc
        or expiry > started + timedelta(seconds=req["horizon_seconds"])
    ):
        raise ValueError
    return Prediction(req["request_sha256"], req["model_revision"], refs, scores, uncertainty, expiry)


async def predict_shadow(domain, request, route, registry, *, permit, _strict=False):
    """Use trusted cooperative local fakes. Registry and route both bound admission."""
    if not _route(domain, route):
        return CapabilityResult("unavailable", "INVALID_ROUTE")
    cfg = route.capability
    if not cfg.enabled:
        return CapabilityResult("disabled", "DISABLED")
    started = datetime.now(timezone.utc)
    deadline = time.monotonic() + route.timeout_ms / 1000
    try:
        req = _snapshot(domain, request, cfg)
    except ValueError:
        return CapabilityResult("unavailable", "INVALID_REQUEST")

    def authorized():
        return permit(req, cfg) is True and time.monotonic() < deadline and _snapshot(domain, request, cfg) == req

    call = healthy = None
    try:
        if not authorized():
            return CapabilityResult("unavailable", "DENIED")
        gate = registry._prediction_health
        ticket, reason = gate.enter(cfg.provider, time.monotonic(), ceiling=route.max_inflight)
        if reason:
            return CapabilityResult("unavailable", reason)
        call = ProviderCall(gate, ticket)
        result = registry.resolve("prediction", cfg, allow_external=False)
        if result.status != "ready":
            if result.reason_code in ("INITIALIZATION_FAILED", "INVALID_PROVIDER"):
                healthy = False
            return CapabilityResult(result.status, result.reason_code)
        # Lazy construction may have consumed the deadline or changed a grant.
        if not authorized():
            return CapabilityResult("unavailable", "DENIED")
        bound = _support(result.provider, domain, _strict)
        if bound.status != "ready":
            return CapabilityResult(bound.status, bound.reason_code)
        info = bound.support
        if info is not None and (
            info.encoder_identity != req["encoder_identity"]
            or len(req["candidate_refs"]) > info.max_candidates
            or req["horizon_seconds"] > info.max_horizon_seconds
        ):
            return CapabilityResult("unsupported", "OUTSIDE_CAPABILITIES")

        def current():
            return authorized() and _support(result.provider, domain, _strict) == bound

        invoked = False

        async def invoke():
            nonlocal invoked
            if not current():
                raise ValueError
            invoked = True
            return await result.provider.predict(req)

        try:
            raw = await call.run(invoke, deadline - time.monotonic())
            prediction = _decode(raw, req, started)
        except Exception:
            if invoked:
                healthy = False
            raise
        healthy = time.monotonic() < deadline and prediction.valid_until > datetime.now(timezone.utc)
        if not current() or prediction.valid_until <= datetime.now(timezone.utc):
            return CapabilityResult("unavailable", "STALE")
        return prediction
    except Exception:
        # Propagate task cancellation. Do not expose provider exception text.
        return CapabilityResult("unavailable", "PREDICTION_FAILED")
    finally:
        if call is not None:
            call.release(healthy, time.monotonic)
