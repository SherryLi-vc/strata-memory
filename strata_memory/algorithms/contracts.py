"""Proposed E05-A structural DTOs. Nothing here proves authorization or evidence.

No persistence, clocks, trusted factories, temporal queries, or public integration.
All references and endpoint sets are caller-supplied, untrusted structure.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from types import MappingProxyType

MAX_BYTES = 1_048_576
_TYPES: set[type] = set()


class ContractError(ValueError):
    """Bounded diagnostics: never interpolate caller values or caller keys."""

    def __init__(self, code: str, field: str = "record"):
        self.code, self.field = code, field
        super().__init__(f"{code}:{field}")


def _fail(code="INVALID_SHAPE", name="record"):
    raise ContractError(code, name)


def _freeze(value):
    """Measure compact UTF-8 JSON before allocating immutable containers."""
    remaining = MAX_BYTES
    active = set()

    def charge(count):
        nonlocal remaining
        remaining -= count
        if remaining < 0:
            _fail("LIMIT_EXCEEDED")

    def measure(item, depth):
        if depth > 32:
            _fail("LIMIT_EXCEEDED")
        kind = type(item)
        if kind is str:
            if len(item) > remaining:
                _fail("LIMIT_EXCEEDED")
            if "\x00" in item:
                _fail()
            try:
                size = len(item.encode("utf-8")) + 2
            except UnicodeError:
                _fail()
            for char in item:
                if char in ('"', chr(92), "\b", "\f", "\n", "\r", "\t"):
                    size += 1
                elif ord(char) < 32:
                    size += 5
            charge(size)
            return
        if item is None or kind is bool:
            charge(4 if item is None or item is True else 5)
            return
        if kind in (int, float):
            if kind is int and item.bit_length() > 4096:
                _fail("LIMIT_EXCEEDED")
            if kind is float and not math.isfinite(item):
                _fail("NON_FINITE")
            charge(len(str(item)))
            return
        if kind is datetime:
            measure(_time(item).isoformat(), depth + 1)
            return
        if kind not in (dict, MappingProxyType, list, tuple) and kind not in _TYPES:
            _fail()
        if id(item) in active:
            _fail()
        active.add(id(item))
        try:
            if kind in _TYPES:
                members = fields(item)
                charge(2 + max(0, len(members) - 1) + len(members))
                for f in members:
                    measure(f.name, depth + 1)
                    measure(getattr(item, f.name), depth + 1)
            else:
                if len(item) > remaining:
                    _fail("LIMIT_EXCEEDED")
                charge(2 + max(0, len(item) - 1))
                if kind in (dict, MappingProxyType):
                    charge(len(item))
                    for key, val in item.items():
                        if type(key) is not str:
                            _fail()
                        measure(key, depth + 1)
                        measure(val, depth + 1)
                else:
                    for child in item:
                        measure(child, depth + 1)
        finally:
            active.remove(id(item))

    def copy(item):
        if type(item) in (dict, MappingProxyType):
            return MappingProxyType({key: copy(val) for key, val in item.items()})
        if type(item) in (list, tuple):
            return tuple(copy(child) for child in item)
        return item

    measure(value, 0)
    return copy(value)


def _preflight(cls, value, depth=0):
    """Inspect known field lengths without traversing their rejected elements."""
    if depth > 32:
        _fail("LIMIT_EXCEEDED")
    if type(value) is cls:

        def get(name):
            return getattr(value, name, None)
    elif type(value) in (dict, MappingProxyType):
        get = value.get
    else:
        return
    for name, maximum in (("signals", 64), ("relations", 256), ("evidence_refs", 64)):
        if name in {f.name for f in fields(cls)}:
            items = get(name)
            if items is not None:
                _sequence(items, maximum)
    children = {
        "CandidateRecord": (("provenance", "Provenance"), ("relations", "Relation"), ("signals", "ModelSignal")),
        "Relation": (("provenance", "Provenance"),),
    }
    for name, type_name in children.get(cls.__name__, ()):
        child = get(name)
        if child is None:
            continue
        child_cls = globals()[type_name]
        if name in ("relations", "signals"):
            for item in child:
                _preflight(child_cls, item, depth + 1)
        else:
            _preflight(child_cls, child, depth + 1)


def _text(value, name, limit=128, empty=False, trimmed=True):
    if type(value) is not str or (not value and not empty) or len(value) > limit or "\x00" in value:
        _fail("INVALID_SHAPE", name)
    if trimmed and value != value.strip():
        _fail("INVALID_SHAPE", name)
    return value


def _enum(value, allowed, name):
    if type(value) is not str or value not in allowed:
        _fail("INVALID_ENUM", name)


def _time(value):
    if type(value) is str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value):
            _fail("INVALID_TIME")
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            _fail("INVALID_TIME")
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        _fail("INVALID_TIME")
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        _fail("INVALID_TIME")


def _sequence(value, maximum):
    if type(value) not in (list, tuple) or len(value) > maximum:
        _fail("LIMIT_EXCEEDED")
    return value


def _typed(cls, value):
    if type(value) is cls:
        return _rebuild(value)
    return cls.from_mapping(value)


class _DTO:
    def __init_subclass__(cls):
        _TYPES.add(cls)

    @classmethod
    def from_mapping(cls, value):
        _preflight(cls, value)
        value = _freeze(value)
        if type(value) is not MappingProxyType:
            _fail()
        allowed = {f.name for f in fields(cls) if f.init}
        if set(value) - allowed:
            _fail()
        try:
            return cls(**value)
        except TypeError:
            _fail()

    def __post_init__(self):
        _preflight(type(self), self)
        _freeze(self)
        self._validate()

    def _set(self, name, value):
        object.__setattr__(self, name, value)


@dataclass(frozen=True)
class Scope(_DTO):
    tenant_id: str
    user_id: str
    binding_id: str
    project_id: str
    memory_space_id: str
    module_id: str | None = None

    def _validate(self):
        for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id"):
            value = getattr(self, name)
            if name == "module_id" and value is None:
                continue
            _text(value, name, empty=name == "tenant_id")


@dataclass(frozen=True)
class TimeBound(_DTO):
    kind: str
    value: datetime | None = None

    @classmethod
    def from_mapping(cls, value):
        _preflight(cls, value)
        value = _freeze(value)
        if type(value) is not MappingProxyType:
            _fail()
        if value.get("kind") in ("unknown", "unbounded") and "value" in value:
            _fail("INVALID_TIME")
        return super().from_mapping(value)

    def _validate(self):
        _enum(self.kind, ("instant", "unknown", "unbounded"), "kind")
        if self.kind == "instant":
            self._set("value", _time(self.value))
        elif self.value is not None:
            _fail("INVALID_TIME")


@dataclass(frozen=True)
class Interval(_DTO):
    start: TimeBound
    end: TimeBound

    def _validate(self):
        self._set("start", _typed(TimeBound, self.start))
        self._set("end", _typed(TimeBound, self.end))
        if self.start.kind == self.end.kind == "instant" and self.start.value >= self.end.value:
            _fail("INVALID_TIME")


@dataclass(frozen=True)
class Temporal(_DTO):
    valid: Interval
    system: Interval

    def _validate(self):
        for name in ("valid", "system"):
            self._set(name, _typed(Interval, getattr(self, name)))


@dataclass(frozen=True)
class Subject(_DTO):
    key: str | None = None
    provenance: str = "proposed"

    def _validate(self):
        if self.key is not None:
            _text(self.key, "key")
        _enum(self.provenance, ("legacy", "proposed", "verified"), "provenance")


@dataclass(frozen=True)
class EvidenceReference(_DTO):
    repository_id: str
    document_id: str
    path: str
    revision: str
    content_hash: str | None = None
    section: str | None = None
    approval_ref: str | None = None

    def _validate(self):
        for name in ("repository_id", "document_id", "path", "revision", "content_hash", "section", "approval_ref"):
            value = getattr(self, name)
            if name in ("content_hash", "section", "approval_ref") and value is None:
                continue
            _text(value, name, limit=512 if name == "path" else 128)


@dataclass(frozen=True)
class Provenance(_DTO):
    origin: str = "agent_proposal"
    evidence_refs: tuple[EvidenceReference, ...] = ()

    def _validate(self):
        _enum(self.origin, ("agent_proposal", "document", "manual", "legacy"), "origin")
        self._set("evidence_refs", tuple(_typed(EvidenceReference, x) for x in _sequence(self.evidence_refs, 64)))


@dataclass(frozen=True)
class ModelIdentity(_DTO):
    gateway: str
    requested_model: str
    actual_model: str | None = None
    provider: str | None = None
    model_revision: str | None = None
    calibration_revision: str | None = None

    def _validate(self):
        for f in fields(self):
            value = getattr(self, f.name)
            if value is None and f.name not in ("gateway", "requested_model"):
                continue
            _text(value, f.name)


@dataclass(frozen=True)
class ModelSignal(_DTO):
    purpose: str
    value: float
    value_kind: str
    identity: ModelIdentity
    generated_at: datetime
    calibration_status: str = field(default="unverified", init=False)

    def _validate(self):
        _enum(self.purpose, ("salience", "relevance", "classification", "conflict"), "purpose")
        _enum(self.value_kind, ("score", "probability"), "value_kind")
        if type(self.value) not in (int, float):
            _fail()
        if self.value_kind == "probability" and not 0 <= self.value <= 1:
            _fail()
        self._set("identity", _typed(ModelIdentity, self.identity))
        self._set("generated_at", _time(self.generated_at))
        if self.calibration_status != "unverified":
            _fail()


@dataclass(frozen=True)
class CandidateRecord(_DTO):
    proposal_id: str
    kind: str
    content: str
    scope: Scope
    temporal: Temporal
    contract_version: str = "MIR-v1-proposed"
    record_type: str = "candidate"
    layer: str = "L2"
    review_status: str = "pending"
    validity_status: str = "pending_validation"
    retention_status: str = "normal"
    subject: Subject = field(default_factory=Subject)
    provenance: Provenance = field(default_factory=Provenance)
    relations: tuple = ()
    signals: tuple[ModelSignal, ...] = ()

    def _validate(self):
        _text(self.proposal_id, "proposal_id")
        _text(self.content, "content", 4000, trimmed=False)
        for name, choices in (
            ("kind", ("fact", "preference", "procedure", "episode", "decision")),
            ("contract_version", ("MIR-v1-proposed",)),
            ("record_type", ("candidate",)),
            ("layer", ("L0", "L1", "L2", "L3")),
            ("review_status", ("pending", "rejected")),
            ("validity_status", ("pending_validation",)),
            ("retention_status", ("normal",)),
        ):
            _enum(getattr(self, name), choices, name)
        for name, cls in (("scope", Scope), ("temporal", Temporal), ("subject", Subject), ("provenance", Provenance)):
            self._set(name, _typed(cls, getattr(self, name)))
        if self.subject.provenance == "verified":
            _fail()
        relations = tuple(_typed(Relation, x) for x in _sequence(self.relations, 256))
        seen = set()
        for relation in relations:
            if relation.status == "verified" or relation.scope != self.scope:
                _fail()
            if relation.relation_id in seen:
                _fail("INVALID_RELATION")
            seen.add(relation.relation_id)
        self._set("relations", relations)
        self._set("signals", tuple(_typed(ModelSignal, x) for x in _sequence(self.signals, 64)))


def _rebuild(record):
    if type(record) not in _TYPES:
        _fail()
    rebuilt = type(record)(**{f.name: getattr(record, f.name) for f in fields(record) if f.init})
    for f in fields(record):
        if not f.init and getattr(record, f.name) != getattr(rebuilt, f.name):
            _fail()
    return rebuilt


def validate_fields(record) -> None:
    """Recheck constructor constraints and derived fields, without granting trust."""
    _rebuild(record)


def parse_candidate(payload) -> CandidateRecord:
    if type(payload) in (str, bytes):
        if len(payload) > MAX_BYTES:
            _fail("LIMIT_EXCEEDED")
        if type(payload) is str:
            try:
                if len(payload.encode("utf-8")) > MAX_BYTES:
                    _fail("LIMIT_EXCEEDED")
            except UnicodeError:
                _fail()

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    _fail()
                result[key] = value
            return result

        try:
            payload = json.loads(payload, object_pairs_hook=pairs, parse_constant=lambda _: _fail())
        except (ValueError, UnicodeError, RecursionError):
            _fail()
    return CandidateRecord.from_mapping(payload)


@dataclass(frozen=True)
class Relation(_DTO):
    relation_id: str
    source_id: str
    target_id: str
    type: str
    status: str
    scope: Scope
    provenance: Provenance
    temporal: Temporal

    def _validate(self):
        for name in ("relation_id", "source_id", "target_id"):
            _text(getattr(self, name), name)
        _enum(self.type, ("supersedes", "supports", "contradicts", "depends_on", "related_to"), "type")
        _enum(self.status, ("proposed", "verified", "rejected"), "status")
        if self.source_id == self.target_id:
            _fail("INVALID_RELATION")
        for name, cls in (("scope", Scope), ("provenance", Provenance), ("temporal", Temporal)):
            self._set(name, _typed(cls, getattr(self, name)))


@dataclass(frozen=True)
class Endpoint(_DTO):
    id: str
    scope: Scope
    deleted: bool = False

    def _validate(self):
        _text(self.id, "id")
        self._set("scope", _typed(Scope, self.scope))
        if type(self.deleted) is not bool:
            _fail()


def validate_relations(relations, endpoint_set) -> None:
    """Check supplied structure, without attesting visibility or authority."""
    _sequence(relations, 256)
    _sequence(endpoint_set, 10000)
    for relation in relations:
        _preflight(Relation, relation)
    _freeze((relations, endpoint_set))
    endpoints = {}
    for item in endpoint_set:
        endpoint = _typed(Endpoint, item)
        if endpoint.id in endpoints:
            _fail("INVALID_RELATION")
        endpoints[endpoint.id] = endpoint
    seen = set()
    for item in relations:
        relation = _typed(Relation, item)
        if relation.relation_id in seen:
            _fail("INVALID_RELATION")
        seen.add(relation.relation_id)
        for key in (relation.source_id, relation.target_id):
            endpoint = endpoints.get(key)
            if endpoint is None or endpoint.deleted or endpoint.scope != relation.scope:
                _fail("REFERENCE_UNAVAILABLE")


_LEGACY_KINDS = {
    "factual_truth": "fact",
    "user_preference": "preference",
    "procedure_rule": "procedure",
    "episodic_event": "episode",
    "decision_record": "decision",
}
_LEGACY_FIELDS = frozenset(
    """id tenant_id user_id session_id memory_type fact_claim summary detail
confidence importance emotional_salience content_hash layer status is_negative_schema is_scratch
usage_count context_tags room ttl_seconds ttl_days expires_at valid_from valid_to created_at updated_at
last_accessed source supersedes_id superseded_by authority sensitivity entity validator_kind provenance""".split()
)
_LEGACY_NULLABLE = frozenset(
    "ttl_seconds ttl_days expires_at valid_from valid_to last_accessed supersedes_id superseded_by".split()
)
_LEGACY_INTS = frozenset("is_negative_schema is_scratch usage_count ttl_seconds ttl_days".split())
_LEGACY_NUMBERS = frozenset(("confidence", "importance", "emotional_salience"))


def _json_values(value):
    if type(value) in (dict, MappingProxyType):
        for child in value.values():
            _json_values(child)
    elif type(value) in (list, tuple):
        for child in value:
            _json_values(child)
    elif value is not None and type(value) not in (str, int, float, bool):
        _fail()


@dataclass(frozen=True)
class LegacyProjection(_DTO):
    legacy_fields: object
    scope: Scope
    annotations: object
    memory_id: str = field(init=False, default="")
    kind: str = field(init=False, default="")
    content: str = field(init=False, default="")
    subject_key: str | None = field(init=False, default=None)
    layer: str = field(init=False, default="")
    legacy_status: str = field(init=False, default="")
    record_type: str = field(init=False, default="legacy")
    review_status: None = field(init=False, default=None)
    validity_status: None = field(init=False, default=None)
    retention_status: None = field(init=False, default=None)
    revision: None = field(init=False, default=None)

    def _validate(self):
        row = _freeze(self.legacy_fields)
        if type(row) is not MappingProxyType or set(row) != _LEGACY_FIELDS:
            _fail()
        for name, value in row.items():
            if value is None and name in _LEGACY_NULLABLE:
                continue
            if name in _LEGACY_INTS:
                if type(value) is not int or value < 0:
                    _fail()
                if name in ("is_scratch", "is_negative_schema") and value not in (0, 1):
                    _fail()
            elif name in _LEGACY_NUMBERS:
                if type(value) not in (int, float):
                    _fail()
            else:
                _text(value, "legacy_fields", MAX_BYTES, empty=True, trimmed=False)
        _enum(row["memory_type"], _LEGACY_KINDS, "memory_type")
        _enum(row["layer"], ("L0", "L1", "L2", "L3", "scratch"), "layer")
        _text(row["id"], "id")
        _text(row["fact_claim"], "content", 4000, trimmed=False)
        if row["entity"]:
            _text(row["entity"], "entity")
        binding = _typed(Scope, self.scope)
        if (row["tenant_id"], row["user_id"]) != (binding.tenant_id, binding.user_id):
            _fail("SCOPE_MISMATCH")
        annotations = _freeze(self.annotations)
        if annotations is not None:
            if type(annotations) is not MappingProxyType or set(annotations) != {"reason", "source"}:
                _fail()
            if annotations["reason"] is not None:
                _text(annotations["reason"], "reason", MAX_BYTES, empty=True, trimmed=False)
            _json_values(annotations["source"])
        self._set("legacy_fields", row)
        self._set("scope", binding)
        self._set("annotations", annotations)
        for name, value in (
            ("memory_id", row["id"]),
            ("kind", _LEGACY_KINDS[row["memory_type"]]),
            ("content", row["fact_claim"]),
            ("subject_key", row["entity"] or None),
            ("layer", row["layer"]),
            ("legacy_status", row["status"]),
        ):
            self._set(name, value)


def project_schema5(row, binding_fields, annotations) -> LegacyProjection:
    """Project a complete schema5 row; binding identity is not authenticated."""
    if binding_fields is None:
        _fail("LEGACY_UNBOUND")
    _freeze((row, binding_fields, annotations))
    return LegacyProjection(row, binding_fields, annotations)


def _mir_encode(value):
    """Encode only constructor state; derived DTO fields never enter the wire."""
    kind = type(value)
    if kind is datetime:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if kind in _TYPES:
        result = {}
        for f in fields(value):
            if not f.init:
                continue
            if kind is TimeBound and f.name == "value" and value.kind != "instant":
                continue
            result[f.name] = _mir_encode(getattr(value, f.name))
        return result
    if kind in (dict, MappingProxyType):
        return {key: _mir_encode(child) for key, child in value.items()}
    if kind in (list, tuple):
        return [_mir_encode(child) for child in value]
    return value


def _mir_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            _fail()
        result[key] = value
    return result


def _mir_float(value):
    try:
        result = float(value)
    except (ValueError, OverflowError):
        _fail()
    if not math.isfinite(result):
        _fail("NON_FINITE")
    return result


def dump_mir(record) -> bytes:
    """Serialize an exact candidate or legacy DTO without granting authority."""
    try:
        if type(record) not in (CandidateRecord, LegacyProjection):
            _fail()
        record = _rebuild(record)
        envelope = {
            "version": "strata.mir/1",
            "type": "candidate" if type(record) is CandidateRecord else "legacy",
            "payload": _mir_encode(record),
        }
        data = json.dumps(envelope, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(data) > MAX_BYTES:
            _fail("LIMIT_EXCEEDED")
        return data
    except ContractError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        _fail()


def load_mir(data, *, expected_scope):
    """Decode a bounded MIR envelope and compare its complete structural scope."""
    try:
        if type(data) is not bytes or len(data) > MAX_BYTES:
            _fail("LIMIT_EXCEEDED" if type(data) is bytes else "INVALID_SHAPE")
        if type(expected_scope) is not Scope:
            _fail("INVALID_SHAPE", "expected_scope")
        expected_scope = _rebuild(expected_scope)
        text = data.decode("utf-8")
        if text.startswith("﻿"):
            _fail()
        envelope = json.loads(
            text,
            object_pairs_hook=_mir_pairs,
            parse_constant=lambda _: _fail("NON_FINITE"),
            parse_float=_mir_float,
        )
        if type(envelope) is not dict or set(envelope) != {"version", "type", "payload"}:
            _fail()
        if envelope["version"] != "strata.mir/1" or envelope["type"] not in ("candidate", "legacy"):
            _fail()
        payload = envelope["payload"]
        if type(payload) is not dict:
            _fail()
        if envelope["type"] == "candidate":
            if payload.get("contract_version") != "MIR-v1-proposed":
                _fail()
            record = CandidateRecord.from_mapping(payload)
        else:
            if set(payload) != {"legacy_fields", "scope", "annotations"}:
                _fail()
            record = project_schema5(payload["legacy_fields"], payload["scope"], payload["annotations"])
        if record.scope != expected_scope:
            _fail("SCOPE_MISMATCH", "scope")
        return record
    except ContractError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
        _fail()
