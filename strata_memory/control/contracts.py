"""Experimental S1 values. These structures never confer authority.

A validated value/digest is not a service-owned ContextHandle, a verified
source, or permission to read a memory. Service and lifecycle code must make
those decisions against current trusted state.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from uuid import UUID

ENCODING = "strata.control-json/1"
CONTROL_RULE = "strata.control-snapshot/1"
PURPOSE = "control.inspect/1"
MAX_REVISION = 2**63 - 1
REASONS = frozenset(
    {
        "INVALID_INPUT",
        "INVALID_HANDLE",
        "CONTEXT_CLOSED",
        "DEADLINE_EXCEEDED",
        "CANCEL_OBSERVED",
        "AUTHZ_DENIED",
        "CAPABILITY_UNAVAILABLE",
        "VERSION_UNAVAILABLE",
        "STATE_CHANGED",
        "OPERATION_PENDING",
        "INSTANCE_MISMATCH",
        "ACTIVATION_UNAVAILABLE",
        "CONTROL_BUSY",
        "CONTROL_STORAGE_UNAVAILABLE",
    }
)
MODES = frozenset({"control_only", "formal", "background", "history"})


def _reject():
    # Do not interpolate rejected values (which may contain secrets).
    raise ValueError("INVALID_INPUT")


def _text(value):
    if type(value) is not str or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        _reject()


def revision(value):
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        _reject()


def identifier(value, *, empty=False):
    _text(value)
    if (not empty and not value) or len(value) > 128 or value != value.strip():
        _reject()
    if any(unicodedata.category(c) == "Cc" for c in value):
        _reject()


def _uuid(value):
    _text(value)
    try:
        if str(UUID(value)) != value:
            _reject()
    except (ValueError, AttributeError):
        _reject()


def _digest(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        _reject()


def _utc(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        _reject()


@dataclass(frozen=True, slots=True)
class NotApplicable:
    pass


@dataclass(frozen=True, slots=True)
class Instant:
    value: datetime

    def __post_init__(self):
        _utc(self.value)


def _selection(value):
    if type(value) not in (NotApplicable, Instant):
        _reject()


@dataclass(frozen=True, slots=True)
class ScopeKey:
    tenant_id: str
    user_id: str
    binding_id: str
    project_id: str
    memory_space_id: str
    module_id: str | None

    def __post_init__(self):
        identifier(self.tenant_id, empty=True)
        for name in ("user_id", "binding_id", "project_id", "memory_space_id"):
            identifier(getattr(self, name))
        if self.module_id is not None:
            identifier(self.module_id)


@dataclass(frozen=True, slots=True)
class UseRequest:
    use_mode: str
    purpose_id: str
    question: str
    claim: str | None
    as_of: Instant | NotApplicable
    known_at: Instant | NotApplicable
    timeout_ms: int

    def __post_init__(self):
        if type(self.use_mode) is not str or self.use_mode not in MODES:
            _reject()
        identifier(self.purpose_id)
        for value in (self.question, self.claim):
            if value is None:
                continue
            _text(value)
            if len(value) > 8192 or len(value.encode("utf-8")) > 32768:
                _reject()
        if self.question is None:
            _reject()
        _selection(self.as_of)
        _selection(self.known_at)
        if type(self.timeout_ms) is not int or not 1 <= self.timeout_ms <= 30000:
            _reject()


@dataclass(frozen=True, slots=True)
class UseContext:
    use_mode: str
    purpose_id: str
    purpose_revision: int
    question_digest: str
    claim_digest: str | None
    as_of: Instant | NotApplicable
    known_at: Instant | NotApplicable

    def __post_init__(self):
        if type(self.use_mode) is not str or self.use_mode not in MODES:
            _reject()
        identifier(self.purpose_id)
        revision(self.purpose_revision)
        _digest(self.question_digest)
        if self.claim_digest is not None:
            _digest(self.claim_digest)
        _selection(self.as_of)
        _selection(self.known_at)


@dataclass(frozen=True, slots=True)
class RuleVersions:
    control_rule: str
    context_encoding: str
    purpose_rule: str
    verifier_rule: str | None = None
    eligibility_rule: str | None = None
    graph_rule: str | None = None
    recovery_rule: str | None = None
    delivery_rule: str | None = None

    def __post_init__(self):
        if any(type(v) is not str for v in (self.control_rule, self.context_encoding, self.purpose_rule)):
            _reject()
        if (self.control_rule, self.context_encoding, self.purpose_rule) != (CONTROL_RULE, ENCODING, PURPOSE):
            _reject()
        # Only S1 rules have implementations; unregistered future versions fail closed.
        if any(
            getattr(self, n) is not None
            for n in ("verifier_rule", "eligibility_rule", "graph_rule", "recovery_rule", "delivery_rule")
        ):
            _reject()


@dataclass(frozen=True, slots=True)
class VersionVector:
    schema_version: int
    authority_id: str
    activation_id: str
    activation_generation: int
    purpose_revision: int
    canonical_instance_id: str
    principal_id: str
    principal_revision: int
    policy_revision: int
    canonical_epoch: int
    deletion_epoch: int
    graph_epoch: int
    trust_revision: int
    trust_state: str
    approval_config_revision: int | None
    registration_revision: int | None
    approval_revision: int | None
    conflict_revision: int | None
    release_id: str | None
    release_manifest_digest: str | None
    rules: RuleVersions

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            _reject()
        for name in ("authority_id", "activation_id", "canonical_instance_id", "principal_id"):
            _uuid(getattr(self, name))
        for name in (
            "activation_generation",
            "purpose_revision",
            "principal_revision",
            "policy_revision",
            "canonical_epoch",
            "deletion_epoch",
            "graph_epoch",
            "trust_revision",
        ):
            revision(getattr(self, name))
        if type(self.rules) is not RuleVersions:
            _reject()
        optional = (
            self.approval_config_revision,
            self.registration_revision,
            self.approval_revision,
            self.conflict_revision,
            self.release_id,
            self.release_manifest_digest,
        )
        if type(self.trust_state) is not str:
            _reject()
        if self.trust_state == "unconfigured":
            if any(x is not None for x in optional):
                _reject()
        elif self.trust_state == "configured":
            revision(self.approval_config_revision)
            if any(x is not None for x in optional[1:]):
                _reject()
        elif self.trust_state == "active":
            for value in optional[:4]:
                revision(value)
            _uuid(self.release_id)
            _digest(self.release_manifest_digest)
        else:
            _reject()


@dataclass(frozen=True, slots=True)
class ControlFailure:
    reason: str

    def __post_init__(self):
        if type(self.reason) is not str or self.reason not in REASONS:
            _reject()

    @property
    def status(self):
        return "unavailable"


def _absolute_path(value):
    _text(value)
    if not value or not os.path.isabs(value) or os.path.normpath(value) != value or "\x00" in value:
        _reject()


@dataclass(frozen=True, slots=True)
class SyntheticInstanceFixture:
    authority_id: str
    binding_id: str
    canonical_instance_id: str
    test_database_path: str

    def __post_init__(self):
        _uuid(self.authority_id)
        identifier(self.binding_id)
        _uuid(self.canonical_instance_id)
        _absolute_path(self.test_database_path)


@dataclass(frozen=True, slots=True)
class ExperimentDeployment:
    control_db_path: str
    activation_file_path: str
    lock_file_path: str
    fixtures: tuple[SyntheticInstanceFixture, ...]
    fixtures_digest: str

    def __post_init__(self):
        paths = (self.control_db_path, self.activation_file_path, self.lock_file_path)
        for path in paths:
            _absolute_path(path)
        if len(set(paths)) != 3 or type(self.fixtures) is not tuple or len(self.fixtures) > 256:
            _reject()
        if any(type(f) is not SyntheticInstanceFixture for f in self.fixtures):
            _reject()
        for field in ("binding_id", "canonical_instance_id", "test_database_path"):
            if len({getattr(f, field) for f in self.fixtures}) != len(self.fixtures):
                _reject()
        if tuple(f.binding_id for f in self.fixtures) != tuple(sorted(f.binding_id for f in self.fixtures)):
            _reject()
        _digest(self.fixtures_digest)
        if digest("synthetic_fixtures", self.fixtures) != self.fixtures_digest:
            _reject()


@dataclass(frozen=True, slots=True)
class ControlSnapshot:
    schema_version: int
    scope: ScopeKey
    versions: VersionVector
    use: UseContext
    checked_at: datetime
    credential_valid_until: datetime
    binding_valid_until: datetime

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            _reject()
        if (
            type(self.scope) is not ScopeKey
            or type(self.versions) is not VersionVector
            or type(self.use) is not UseContext
        ):
            _reject()
        if self.use.purpose_revision != self.versions.purpose_revision:
            _reject()
        for value in (self.checked_at, self.credential_valid_until, self.binding_valid_until):
            _utc(value)


@dataclass(frozen=True, slots=True)
class Revalidated:
    checked_at: datetime

    def __post_init__(self):
        _utc(self.checked_at)

    @property
    def status(self):
        return "allowed"


@dataclass(frozen=True, slots=True)
class StaleContext:
    @property
    def status(self):
        return "stale"

    @property
    def reason(self):
        return "STATE_CHANGED"


@dataclass(frozen=True, slots=True)
class DeniedContext:
    @property
    def status(self):
        return "denied"

    @property
    def reason(self):
        return "RESOURCE_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class ContextClosed:
    @property
    def status(self):
        return "closed"


SnapshotResult = ControlSnapshot | ControlFailure
RevalidationResult = Revalidated | StaleContext | DeniedContext | ControlFailure
CloseResult = ContextClosed | ControlFailure


_VALUE_TYPES = (ScopeKey, UseContext, RuleVersions, VersionVector, SyntheticInstanceFixture)


def _json_value(value, depth=0):
    if depth > 16:
        _reject()
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is str:
        _text(value)
        return value
    if type(value) is Instant:
        # libc strftime may omit the leading zeros for years below 1000.
        return {"kind": "instant", "value": value.value.isoformat(timespec="microseconds").removesuffix("+00:00") + "Z"}
    if type(value) is NotApplicable:
        return {"kind": "not_applicable"}
    if type(value) in _VALUE_TYPES:
        return {f.name: _json_value(getattr(value, f.name), depth + 1) for f in fields(value)}
    if type(value) is dict:
        if any(type(k) is not str for k in value):
            _reject()
        for key in value:
            _text(key)
        return {k: _json_value(v, depth + 1) for k, v in value.items()}
    if type(value) in (list, tuple):
        return [_json_value(v, depth + 1) for v in value]
    _reject()


def _bounded_json_size(value, budget=65536, depth=0):
    """Count canonical JSON before constructing copies; reject at the limit."""
    if budget < 0 or depth > 19:
        _reject()
    if value is None:
        size = 4
    elif type(value) is bool:
        size = 4 if value else 5
    elif type(value) is int:
        # A 64KiB budget cannot contain an arbitrarily large integer.
        if value.bit_length() > budget * 4:
            _reject()
        try:
            size = len(str(value))
        except ValueError:
            _reject()
    elif type(value) is str:
        if len(value) > budget:
            _reject()
        size = 2
        for char in value:
            n = ord(char)
            if 0xD800 <= n <= 0xDFFF:
                _reject()
            size += (
                2
                if char in '"\\\b\f\n\r\t'
                else 6
                if n < 32
                else 1
                if n < 128
                else 2
                if n < 2048
                else 3
                if n < 65536
                else 4
            )
            if size > budget:
                _reject()
    elif type(value) is Instant:
        return _bounded_json_size(_json_value(value), budget, depth + 1)
    elif type(value) is NotApplicable:
        return _bounded_json_size({"kind": "not_applicable"}, budget, depth + 1)
    elif type(value) in _VALUE_TYPES or type(value) is dict:
        items = (
            ((f.name, getattr(value, f.name)) for f in fields(value)) if type(value) in _VALUE_TYPES else value.items()
        )
        size = 2
        for index, (key, item) in enumerate(items):
            if type(key) is not str:
                _reject()
            size += (1 if index else 0) + 1
            size += _bounded_json_size(key, budget - size, depth + 1)
            size += _bounded_json_size(item, budget - size, depth + 1)
    elif type(value) in (list, tuple):
        if len(value) > budget:
            _reject()
        size = 2
        for index, item in enumerate(value):
            size += 1 if index else 0
            size += _bounded_json_size(item, budget - size, depth + 1)
    else:
        _reject()
    if size > budget:
        _reject()
    return size


def canonical_bytes(kind: str, value) -> bytes:
    """Encode bounded, already-shaped values; never mint authorization."""
    if type(kind) is not str or kind not in {
        "scope",
        "use_context",
        "version_vector",
        "question",
        "claim",
        "control_identity",
        "synthetic_fixtures",
    }:
        _reject()
    if kind in ("question", "claim") and type(value) is not str:
        _reject()
    _bounded_json_size({"encoding": ENCODING, "kind": kind, "value": value})
    raw = json.dumps(
        {"encoding": ENCODING, "kind": kind, "value": _json_value(value)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(raw) > 65536:
        _reject()
    return raw


def digest(kind: str, value) -> str:
    return hashlib.sha256(canonical_bytes(kind, value)).hexdigest()
