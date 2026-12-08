"""strata.evidence-binding/2: untrusted declarations, never S1 capabilities."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, fields
from typing import Literal, Self
from uuid import UUID

from . import evidence_reference as ref

Payload = dict | str | bytes
_ENCODING = "evidence-binding-json/2"
_LIMIT = 1_048_576
_TYPES: tuple[type, ...] = ()
_REF_TYPES = (ref.EvidenceReference, ref.LineSection, ref.TargetRef, ref.RevisionSlot)


class EvidenceBindingError(ValueError):
    def __init__(self, code: str, field: str = "record"):
        self.code, self.field = code, field
        super().__init__(f"{code}:{field}")


def _fail(code="INVALID_SHAPE", field="record"):
    raise EvidenceBindingError(code, field) from None


def _utf8(value):
    try:
        return value.encode("utf-8")
    except UnicodeError:
        _fail()


def _dump(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _LIMIT:
        _fail("LIMIT_EXCEEDED")
    return raw


def _decode(value):
    if type(value) not in (str, bytes):
        return value
    if len(value) > _LIMIT:
        _fail("LIMIT_EXCEEDED")
    raw = _utf8(value) if type(value) is str else value
    if len(raw) > _LIMIT:
        _fail("LIMIT_EXCEEDED")
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        _fail()
    if text.startswith("\ufeff"):
        _fail()
    depth, quoted, escaped = 0, False, False
    for c in text:
        if quoted:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c in "[{":
            depth += 1
            if depth > 24:
                _fail("LIMIT_EXCEEDED")
        elif c in "]}":
            depth -= 1

    def pairs(items):
        result = {}
        for key, child in items:
            if key in result:
                _fail()
            result[key] = child
        return result

    def integer(raw):
        if len(raw) > 128:
            _fail("LIMIT_EXCEEDED")
        return int(raw)

    try:
        return json.loads(
            text,
            object_pairs_hook=pairs,
            parse_int=integer,
            parse_float=lambda _: _fail(),
            parse_constant=lambda _: _fail(),
        )
    except EvidenceBindingError:
        raise
    except (ValueError, RecursionError):
        _fail()


def _tree(value, *, direct=False):
    """Bound the whole expanded tree before constructing nested values.

    Exact type checks precede observations; external proxies are never inspected.
    Snapshot bytes expand into this same budget, not a fresh per-child allowance.
    """
    remaining = _LIMIT
    active = set()

    def charge(n):
        nonlocal remaining
        remaining -= n
        if remaining < 0:
            _fail("LIMIT_EXCEEDED")

    def walk(item, depth):
        kind = type(item)
        if item is None:
            charge(4)
            return None
        if kind is str:
            if len(item) > remaining:
                _fail("LIMIT_EXCEEDED")
            charge(len(_utf8(json.dumps(item, ensure_ascii=False))))
            return item
        if kind is int:
            if item.bit_length() > 512:
                _fail("LIMIT_EXCEEDED")
            charge(len(str(item)))
            return item
        dto = direct and kind in _TYPES + _REF_TYPES
        # Even exact dict can contain callback-bearing keys. Inspect key types
        # without hashing/comparing them before ANY named lookup or set creation.
        if kind is dict and any(type(key) is not str for key in item):
            _fail()
        # Known collection limits precede member inspection, including bad siblings.
        if kind is dict and "sources" in item:
            sources = item["sources"]
            if type(sources) in (list, tuple) and len(sources) > 64:
                _fail("LIMIT_EXCEEDED", "sources")
        elif dto and kind is BindingV2:
            if type(item.sources) in (list, tuple) and len(item.sources) > 64:
                _fail("LIMIT_EXCEEDED", "sources")
        if kind not in (dict, list, tuple) and not dto:
            _fail()
        if not direct and kind is tuple:
            _fail()
        if depth > 24:
            _fail("LIMIT_EXCEEDED")
        if id(item) in active:
            _fail()
        active.add(id(item))
        try:
            if dto and kind is SnapshotDeclarationV2:
                if type(item.wire) is not bytes:
                    _fail()
                return walk(_decode(item.wire), depth)
            if kind in (list, tuple):
                charge(2 + max(0, len(item) - 1))
                return [walk(v, depth + 1) for v in item]
            if dto:
                pairs = [(f.name, getattr(item, f.name)) for f in fields(item)]
                if kind is ref.RevisionSlot and item.state == "missing":
                    # Do not hide tampering of a no-value branch.
                    if item.value is not None:
                        _fail("INVALID_REVISION", "target")
                    pairs = [("state", "missing")]
            else:
                pairs = item.items()
            count = len(pairs) if dto else len(item)
            charge(2 + max(0, count - 1))
            result = {}
            for key, child in pairs:
                if type(key) is not str:
                    _fail()
                if key == "sources" and type(child) in (list, tuple) and len(child) > 64:
                    _fail("LIMIT_EXCEEDED", "sources")
                walk(key, depth + 1)
                charge(1)
                result[key] = walk(child, depth + 1)
            return result
        finally:
            active.remove(id(item))

    try:
        return walk(value, 1)
    except (AttributeError, RecursionError):
        _fail()


def _load(payload):
    result = _decode(payload)
    if type(result) is not dict:
        _fail()
    return _tree(result)


def _keys(value, names):
    if type(value) is not dict or set(value) != set(names):
        _fail()


def _version(value, version, field):
    if type(value) is not int:
        _fail(field=field)
    if value != version:
        _fail("UNSUPPORTED_VERSION", field)


def _choice(value, allowed, field):
    if type(value) is not str or value not in allowed:
        _fail(field=field)


def _id(value, field, *, empty=False):
    if (
        type(value) is not str
        or (not empty and not value)
        or len(value) > 128
        or value != value.strip()
        or any(unicodedata.category(c) == "Cc" for c in value)
    ):
        _fail("INVALID_IDENTIFIER", field)
    _utf8(value)


def _uuid(value, field):
    if type(value) is not str:
        _fail("INVALID_UUID", field)
    try:
        if str(UUID(value)) != value:
            _fail("INVALID_UUID", field)
    except ValueError:
        _fail("INVALID_UUID", field)


def _digest(value, field):
    if type(value) is not str or re.fullmatch("[0-9a-f]{64}", value) is None:
        _fail("INVALID_DIGEST", field)


def _revision(value, field):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        _fail("INVALID_REVISION", field)


def _reference_call(fn, field):
    try:
        return fn()
    except ref.EvidenceReferenceError as exc:
        code = "INVALID_SHAPE" if exc.code in ("INVALID_PATH", "INVALID_COMMIT") else exc.code
        _fail(code, field)


def _utc(value):
    # The frozen reference parser defines exact six-digit UTC and year-one behavior.
    _reference_call(lambda: ref.QueryTime.from_mapping({"kind": "instant", "value": value}), "snapshot.time")


def _snapshot(data):
    _keys(
        data,
        ("schema_version", "scope", "versions", "use", "checked_at", "credential_valid_until", "binding_valid_until"),
    )
    _version(data["schema_version"], 1, "schema_version")
    scope = data["scope"]
    _keys(scope, ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id"))
    for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id"):
        _id(scope[name], "snapshot.scope", empty=name == "tenant_id")
    if scope["module_id"] is not None:
        _id(scope["module_id"], "snapshot.scope")
    v = data["versions"]
    _keys(
        v,
        (
            "schema_version",
            "authority_id",
            "activation_id",
            "activation_generation",
            "purpose_revision",
            "canonical_instance_id",
            "principal_id",
            "principal_revision",
            "policy_revision",
            "canonical_epoch",
            "deletion_epoch",
            "graph_epoch",
            "trust_revision",
            "trust_state",
            "approval_config_revision",
            "registration_revision",
            "approval_revision",
            "conflict_revision",
            "release_id",
            "release_manifest_digest",
            "rules",
        ),
    )
    _version(v["schema_version"], 1, "schema_version")
    for name in ("authority_id", "activation_id", "canonical_instance_id", "principal_id"):
        _uuid(v[name], "snapshot.versions")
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
        _revision(v[name], "snapshot.versions")
    _choice(v["trust_state"], ("unconfigured", "configured", "active"), "snapshot.versions")
    optional = (
        "approval_config_revision",
        "registration_revision",
        "approval_revision",
        "conflict_revision",
        "release_id",
        "release_manifest_digest",
    )
    if v["trust_state"] == "unconfigured":
        valid = all(v[n] is None for n in optional)
    elif v["trust_state"] == "configured":
        valid = v[optional[0]] is not None and all(v[n] is None for n in optional[1:])
    else:
        valid = all(v[n] is not None for n in optional)
    if not valid:
        _fail("VERSION_UNAVAILABLE", "snapshot.versions")
    for name in optional[:4]:
        if v[name] is not None:
            _revision(v[name], "snapshot.versions")
    if v["release_id"] is not None:
        _uuid(v["release_id"], "snapshot.versions")
        _digest(v["release_manifest_digest"], "snapshot.versions")
    rules = v["rules"]
    required = ("control_rule", "context_encoding", "purpose_rule")
    future = ("verifier_rule", "eligibility_rule", "graph_rule", "recovery_rule", "delivery_rule")
    _keys(rules, required + future)
    for name in required:
        _id(rules[name], "snapshot.rules")
    if rules["context_encoding"] != "strata.control-json/1":
        _fail("UNSUPPORTED_VERSION", "snapshot.rules")
    for name in future:
        if rules[name] is not None:
            _id(rules[name], "snapshot.rules")
    use = data["use"]
    _keys(use, ("use_mode", "purpose_id", "purpose_revision", "question_digest", "claim_digest", "as_of", "known_at"))
    _choice(use["use_mode"], ("control_only", "formal", "background", "history"), "snapshot.use")
    _id(use["purpose_id"], "snapshot.use")
    _revision(use["purpose_revision"], "snapshot.use")
    _digest(use["question_digest"], "snapshot.use")
    if use["claim_digest"] is not None:
        _digest(use["claim_digest"], "snapshot.use")
    for name in ("as_of", "known_at"):
        _reference_call(lambda: ref.QueryTime.from_mapping(use[name]), "snapshot.time")
    for name in ("checked_at", "credential_valid_until", "binding_valid_until"):
        _utc(data[name])
    if use["purpose_revision"] != v["purpose_revision"]:
        _fail("BINDING_MISMATCH", "snapshot.use")
    return data


class _Value:
    __slots__ = ()

    @classmethod
    def from_mapping(cls, payload: Payload) -> Self:
        if cls not in _TYPES:
            _fail()
        data = _load(payload)
        _keys(data, (f.name for f in fields(cls)))
        return cls(**data)


@dataclass(frozen=True, slots=True)
class SnapshotDeclarationV2:
    wire: bytes

    def __post_init__(self):
        if type(self.wire) is not bytes:
            _fail()
        object.__setattr__(self, "wire", _dump(_snapshot(_load(self.wire))))

    @classmethod
    def from_mapping(cls, payload: Payload) -> Self:
        if cls is not SnapshotDeclarationV2:
            _fail()
        return cls(_dump(_snapshot(_load(payload))))


@dataclass(frozen=True, slots=True)
class EvidenceRulesV2(_Value):
    reference_encoding: Literal["evidence-reference-json/1"]
    binding_encoding: Literal["evidence-binding-json/2"]
    trust_rule: str | None
    coverage_rule: str | None

    def __post_init__(self):
        _tree(self, direct=True)
        if self.reference_encoding != "evidence-reference-json/1" or self.binding_encoding != _ENCODING:
            _fail("UNSUPPORTED_VERSION", "evidence_rules")
        for v in (self.trust_rule, self.coverage_rule):
            if v is not None:
                _id(v, "evidence_rules")


@dataclass(frozen=True, slots=True)
class EvidenceContextValueV2(_Value):
    schema_version: Literal[2]
    context_id: str
    request_id: str
    control_snapshot: SnapshotDeclarationV2
    question_sha256: str
    evidence_rules: EvidenceRulesV2

    def __post_init__(self):
        data = _tree(self, direct=True)
        _version(data["schema_version"], 2, "schema_version")
        _uuid(self.context_id, "context_id")
        _uuid(self.request_id, "request_id")
        snapshot = SnapshotDeclarationV2.from_mapping(data["control_snapshot"])
        _digest(self.question_sha256, "question_sha256")
        rules = EvidenceRulesV2.from_mapping(data["evidence_rules"])
        v = json.loads(snapshot.wire)
        if v["use"]["use_mode"] == "control_only":
            _fail("CAPABILITY_UNAVAILABLE", "context")
        if v["use"]["use_mode"] == "formal" and any(v["use"][n]["kind"] != "instant" for n in ("as_of", "known_at")):
            _fail("CAPABILITY_UNAVAILABLE", "context")
        if v["versions"]["trust_state"] != "active":
            _fail("VERSION_UNAVAILABLE", "context")
        object.__setattr__(self, "control_snapshot", snapshot)
        object.__setattr__(self, "evidence_rules", rules)


def _normalized_binding(data, *, check):
    _version(data["schema_version"], 2, "schema_version")
    context = EvidenceContextValueV2.from_mapping(data["context"])
    target = _reference_call(lambda: ref.TargetRef.from_mapping(data["target"]), "target")
    _digest(data["content_sha256"], "content_sha256")
    if check:
        _digest(data["evidence_set_sha256"], "evidence_set_sha256")
    if type(data["sources"]) is not list:
        _fail()
    if len(data["sources"]) > 64:
        _fail("LIMIT_EXCEEDED", "sources")
    sources = tuple(_reference_call(lambda: ref.parse_evidence_reference(x), "sources") for x in data["sources"])
    sourcebytes = _reference_call(lambda: ref.canonical_reference_set_bytes(sources), "sources")
    sources = tuple(sorted(sources, key=ref.canonical_reference_bytes))
    if check:
        _digest(data["binding_sha256"], "binding_sha256")
    evidence_hash = _reference_call(lambda: ref.evidence_set_digest(sources), "sources")
    normalized = dict(
        schema_version=2,
        context=_tree(context, direct=True),
        target=json.loads(ref.canonical_reference_bytes(target)),
        content_sha256=data["content_sha256"],
        evidence_set_sha256=evidence_hash,
        sources=json.loads(sourcebytes),
    )
    part = _dump(normalized)
    digest = hashlib.sha256(b"STRATA-EVIDENCE-BINDING/2\0" + len(part).to_bytes(8, "big") + part).hexdigest()
    if check and data["evidence_set_sha256"] != evidence_hash:
        _fail("DIGEST_MISMATCH", "evidence_set_sha256")
    if check and data["binding_sha256"] != digest:
        _fail("DIGEST_MISMATCH", "binding_sha256")
    normalized["binding_sha256"] = digest
    _dump(normalized)
    return dict(
        schema_version=2,
        context=context,
        target=target,
        content_sha256=data["content_sha256"],
        evidence_set_sha256=evidence_hash,
        sources=sources,
        binding_sha256=digest,
    )


@dataclass(frozen=True, slots=True)
class BindingV2(_Value):
    schema_version: Literal[2]
    context: EvidenceContextValueV2
    target: ref.TargetRef
    content_sha256: str
    evidence_set_sha256: str
    sources: tuple[ref.EvidenceReference, ...]
    binding_sha256: str

    def __post_init__(self):
        data = _tree(self, direct=True)
        for key, value in _normalized_binding(data, check=True).items():
            object.__setattr__(self, key, value)


_TYPES = (SnapshotDeclarationV2, EvidenceRulesV2, EvidenceContextValueV2, BindingV2)
BindingValue = SnapshotDeclarationV2 | EvidenceRulesV2 | EvidenceContextValueV2 | BindingV2


def _rebuild(value):
    if type(value) not in _TYPES:
        _fail()
    return type(value).from_mapping(_tree(value, direct=True))


def parse_snapshot_declaration(payload: Payload) -> SnapshotDeclarationV2:
    return SnapshotDeclarationV2.from_mapping(payload)


def parse_evidence_context(payload: Payload) -> EvidenceContextValueV2:
    return EvidenceContextValueV2.from_mapping(payload)


def parse_binding(payload: Payload) -> BindingV2:
    return BindingV2.from_mapping(payload)


def validate_binding_fields(value: BindingValue) -> None:
    _rebuild(value)


def canonical_binding_bytes(value: BindingValue, *, encoding: str = _ENCODING) -> bytes:
    if type(encoding) is not str or encoding != _ENCODING:
        _fail("UNSUPPORTED_VERSION", "encoding")
    return _dump(_tree(_rebuild(value), direct=True))


def compute_binding_digest(value: BindingV2) -> str:
    if type(value) is not BindingV2:
        _fail()
    return _rebuild(value).binding_sha256


def build_binding(
    *,
    schema_version: Literal[2],
    context: EvidenceContextValueV2,
    target: ref.TargetRef,
    content_sha256: str,
    sources: list[ref.EvidenceReference] | tuple[ref.EvidenceReference, ...],
) -> BindingV2:
    if type(sources) not in (list, tuple):
        _fail()
    if len(sources) > 64:
        _fail("LIMIT_EXCEEDED", "sources")
    if type(context) is not EvidenceContextValueV2 or type(target) is not ref.TargetRef:
        _fail()
    if any(type(source) is not ref.EvidenceReference for source in sources):
        _fail()
    data = _tree(
        dict(
            schema_version=schema_version,
            context=context,
            target=target,
            content_sha256=content_sha256,
            sources=sources,
        ),
        direct=True,
    )
    return BindingV2(**_normalized_binding(data, check=False))
