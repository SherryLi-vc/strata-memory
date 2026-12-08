"""strata.evidence-assessment/2: consistency of untrusted assertions only.

No real verification, policy decisions, trusted receipts, IO, clock or delivery.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import KW_ONLY, InitVar, dataclass, fields
from datetime import datetime, timedelta, timezone
from typing import Literal, Self

from . import evidence_binding as binding
from . import evidence_reference as ref

Payload = dict | str | bytes
CoverageOutcome = Literal["complete_clear", "complete_disclosable_conflict", "restricted_ineligible", "incomplete"]
VerificationStatus = Literal["verified", "stale", "unavailable", "denied", "disputed"]
EligibilityStatus = Literal["eligible", "background_only", "history_only", "excluded", "needs_verification", "denied"]
InternalReason = Literal[
    "OK",
    "AUTHZ_DENIED",
    "DELETED",
    "VERSION_MISSING",
    "VERSION_CHANGED",
    "INSTANCE_CHANGED",
    "TRUST_UNAVAILABLE",
    "SOURCE_UNAVAILABLE",
    "SOURCE_CHANGED",
    "SECTION_INVALID",
    "APPROVAL_UNAVAILABLE",
    "COVERAGE_INCOMPLETE",
    "COVERAGE_MISMATCH",
    "DISCLOSABLE_CONFLICT",
    "RESTRICTED_INELIGIBLE",
    "USE_INELIGIBLE",
    "EXPIRED",
    "LIMIT_EXCEEDED",
]
_REASONS = (
    "OK",
    "AUTHZ_DENIED",
    "DELETED",
    "VERSION_MISSING",
    "VERSION_CHANGED",
    "INSTANCE_CHANGED",
    "TRUST_UNAVAILABLE",
    "SOURCE_UNAVAILABLE",
    "SOURCE_CHANGED",
    "SECTION_INVALID",
    "APPROVAL_UNAVAILABLE",
    "COVERAGE_INCOMPLETE",
    "COVERAGE_MISMATCH",
    "DISCLOSABLE_CONFLICT",
    "RESTRICTED_INELIGIBLE",
    "USE_INELIGIBLE",
    "EXPIRED",
    "LIMIT_EXCEEDED",
)
_UNCHECKED = (
    "AUTHZ_DENIED",
    "DELETED",
    "VERSION_MISSING",
    "VERSION_CHANGED",
    "INSTANCE_CHANGED",
    "TRUST_UNAVAILABLE",
    "SOURCE_UNAVAILABLE",
    "SOURCE_CHANGED",
    "SECTION_INVALID",
    "APPROVAL_UNAVAILABLE",
    "EXPIRED",
)
_CHECKED = ("COVERAGE_INCOMPLETE", "COVERAGE_MISMATCH", "LIMIT_EXCEEDED")
_STALE = ("VERSION_CHANGED", "INSTANCE_CHANGED", "SOURCE_CHANGED")
_UNAVAILABLE = ("VERSION_MISSING", "TRUST_UNAVAILABLE", "SOURCE_UNAVAILABLE", "SECTION_INVALID", "APPROVAL_UNAVAILABLE")
_ENCODING = "evidence-assessment-json/2"
_LIMIT = 1_048_576
_TYPES: tuple[type, ...] = ()


class EvidenceAssessmentError(ValueError):
    def __init__(self, code: str, field: str = "record"):
        self.code, self.field = code, field
        super().__init__(f"{code}:{field}")


def _fail(code="INVALID_SHAPE", field="record"):
    raise EvidenceAssessmentError(code, field) from None


def _dependency(fn, field):
    try:
        return fn()
    except (binding.EvidenceBindingError, ref.EvidenceReferenceError) as exc:
        code = "INVALID_SHAPE" if exc.code in ("INVALID_PATH", "INVALID_COMMIT") else exc.code
        _fail(code, field)


def _utc(value, field):
    if type(value) is not datetime or type(value.tzinfo) is not timezone or value.utcoffset() != timedelta(0):
        _fail("INVALID_TIME", field)
    return value


def _time_wire(v):
    return f"{v.year:04d}-{v.month:02d}-{v.day:02d}T{v.hour:02d}:{v.minute:02d}:{v.second:02d}.{v.microsecond:06d}Z"


def _wire_time(value, field):
    return _dependency(lambda: ref.QueryTime.from_mapping(dict(kind="instant", value=value)), field).value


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


def _decode(payload):
    if type(payload) not in (str, bytes):
        return payload
    if len(payload) > _LIMIT:
        _fail("LIMIT_EXCEEDED")
    raw = _utf8(payload) if type(payload) is str else payload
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
        for key, value in items:
            if key in result:
                _fail()
            result[key] = value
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
    except EvidenceAssessmentError:
        raise
    except (ValueError, RecursionError):
        _fail()


def _tree(value, *, direct=False):
    """One budget for the entire expanded assertion, not one per nested Binding."""
    remaining = _LIMIT
    active = set()

    def charge(n):
        nonlocal remaining
        remaining -= n
        if remaining < 0:
            _fail("LIMIT_EXCEEDED")

    def visit(item, depth, allow_time=False):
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
        if direct and kind is datetime:
            if not allow_time:
                _fail()
            return visit(_time_wire(_utc(item, "time")), depth)
        dto = direct and kind in _TYPES + (
            binding.BindingV2,
            binding.EvidenceContextValueV2,
            binding.EvidenceRulesV2,
            binding.SnapshotDeclarationV2,
            ref.EvidenceReference,
            ref.LineSection,
            ref.TargetRef,
            ref.RevisionSlot,
            ref.ValidUntil,
        )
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
            if dto and kind is binding.SnapshotDeclarationV2:
                if type(item.wire) is not bytes:
                    _fail()
                return visit(_decode(item.wire), depth)
            if kind in (list, tuple):
                charge(2 + max(0, len(item) - 1))
                return [visit(v, depth + 1) for v in item]
            pairs = [(f.name, getattr(item, f.name)) for f in fields(item)] if dto else item.items()
            if dto and kind is ref.RevisionSlot and item.state == "missing" and item.value is None:
                pairs = [("state", "missing")]
            if dto and kind is ref.ValidUntil and item.kind != "instant" and item.value is None:
                pairs = [("kind", item.kind)]
            count = len(pairs) if dto else len(item)
            charge(2 + max(0, count - 1))
            result = {}
            for key, child in pairs:
                if type(key) is not str:
                    _fail()
                visit(key, depth + 1)
                charge(1)
                time_field = dto and (
                    kind in _TYPES
                    and key in ("checked_at", "assessed_at", "verified_at", "evaluated_at")
                    or kind is ref.ValidUntil
                    and key == "value"
                )
                result[key] = visit(child, depth + 1, allow_time=time_field)
            return result
        finally:
            active.remove(id(item))

    try:
        return visit(value, 1)
    except (AttributeError, RecursionError):
        _fail()


def _load(payload):
    value = _decode(payload)
    if type(value) is not dict:
        _fail()
    return _tree(value)


def _keys(cls, data):
    if set(data) != {f.name for f in fields(cls)}:
        _fail()


def _id(value, field):
    if (
        type(value) is not str
        or not 1 <= len(value) <= 128
        or value != value.strip()
        or any(unicodedata.category(c) == "Cc" for c in value)
    ):
        _fail("INVALID_IDENTIFIER", field)
    _utf8(value)


def _choice(value, choices, field):
    if type(value) is not str or value not in choices:
        _fail(field=field)


def _version(v):
    if type(v) is not int:
        _fail(field="schema_version")
    if v != 2:
        _fail("UNSUPPORTED_VERSION", "schema_version")


def _binding(data):
    return _dependency(lambda: binding.parse_binding(data), "binding")


def _same(left, right):
    return _dependency(lambda: binding.canonical_binding_bytes(left), "binding") == _dependency(
        lambda: binding.canonical_binding_bytes(right), "binding"
    )


def _parsed(cls, payload):
    if cls not in _TYPES:
        _fail()
    data = _load(payload)
    _keys(cls, data)
    # Wire datetime conversion must not jump ahead of earlier declared fields.
    _version(data["schema_version"])
    if cls is VerificationReceiptV2:
        _id(data["receipt_id"], "receipt_id")
    if cls is EligibilityResultV2:
        _id(data["eligibility_id"], "eligibility_id")
    _binding(data["binding"])
    if cls is CoverageResultV2:
        if data["domain_id"] is not None:
            _id(data["domain_id"], "domain_id")
        _dependency(lambda: ref.RevisionSlot.from_mapping(data["domain_revision"]), "domain_revision")
        _id(data["coverage_rule"], "coverage_rule")
        _choice(
            data["outcome"],
            ("complete_clear", "complete_disclosable_conflict", "restricted_ineligible", "incomplete"),
            "outcome",
        )
    elif cls is VerificationReceiptV2:
        _choice(data["status"], ("verified", "stale", "unavailable", "denied", "disputed"), "status")
        CoverageResultV2.from_mapping(data["coverage"])
    else:
        _id(data["receipt_id"], "receipt_id")
        _choice(
            data["status"],
            ("eligible", "background_only", "history_only", "excluded", "needs_verification", "denied"),
            "status",
        )
    names = {
        CoverageResultV2: ("checked_at",),
        VerificationReceiptV2: ("assessed_at", "verified_at"),
        EligibilityResultV2: ("evaluated_at",),
    }[cls]
    for name in names:
        if data[name] is not None or name not in ("checked_at", "verified_at"):
            data[name] = _wire_time(data[name], name)
    return data


class _Value:
    __slots__ = ()

    @classmethod
    def from_mapping(cls, payload: Payload) -> Self:
        return cls(**_parsed(cls, payload))


@dataclass(frozen=True, slots=True)
class CoverageResultV2(_Value):
    schema_version: Literal[2]
    binding: binding.BindingV2
    domain_id: str | None
    domain_revision: ref.RevisionSlot
    coverage_rule: str
    outcome: CoverageOutcome
    checked_at: datetime | None
    reason: InternalReason

    def __post_init__(self):
        data = _tree(self, direct=True)
        _version(self.schema_version)
        bound = _binding(data["binding"])
        if self.domain_id is not None:
            _id(self.domain_id, "domain_id")
        revision = _dependency(lambda: ref.RevisionSlot.from_mapping(data["domain_revision"]), "domain_revision")
        _id(self.coverage_rule, "coverage_rule")
        _choice(
            self.outcome,
            ("complete_clear", "complete_disclosable_conflict", "restricted_ineligible", "incomplete"),
            "outcome",
        )
        if self.checked_at is not None:
            _utc(self.checked_at, "checked_at")
        _choice(self.reason, _REASONS, "reason")
        rule = bound.context.evidence_rules.coverage_rule
        if rule is None:
            _fail("VERSION_UNAVAILABLE", "coverage_rule")
        if rule != self.coverage_rule:
            _fail("BINDING_MISMATCH", "coverage_rule")
        checked = self.domain_id is not None and revision.state == "known" and self.checked_at is not None
        unchecked = self.domain_id is None and revision.state == "missing" and self.checked_at is None
        valid = checked and (
            (self.outcome == "complete_clear" and self.reason == "OK")
            or (self.outcome == "complete_disclosable_conflict" and self.reason == "DISCLOSABLE_CONFLICT")
            or (self.outcome == "restricted_ineligible" and self.reason == "RESTRICTED_INELIGIBLE")
            or (self.outcome == "incomplete" and self.reason in _CHECKED)
        )
        valid = valid or (unchecked and self.outcome == "incomplete" and self.reason in _UNCHECKED)
        if not valid:
            _fail("MATRIX_MISMATCH", "coverage")
        object.__setattr__(self, "binding", bound)
        object.__setattr__(self, "domain_revision", revision)


def _valid(deadline, at):
    return deadline.kind == "unbounded" or deadline.kind == "instant" and deadline.value > at


def _expired(deadline, at):
    return deadline.kind == "instant" and deadline.value <= at


def _not_later(left, right):
    if left.kind == "unknown" or right.kind == "unknown":
        return False
    if right.kind == "unbounded":
        return True
    return left.kind == "instant" and left.value <= right.value


@dataclass(frozen=True, slots=True)
class VerificationReceiptV2(_Value):
    schema_version: Literal[2]
    receipt_id: str
    binding: binding.BindingV2
    status: VerificationStatus
    coverage: CoverageResultV2
    assessed_at: datetime
    verified_at: datetime | None
    valid_until: ref.ValidUntil
    reason: InternalReason

    def __post_init__(self):
        data = _tree(self, direct=True)
        _version(self.schema_version)
        _id(self.receipt_id, "receipt_id")
        bound = _binding(data["binding"])
        _choice(self.status, ("verified", "stale", "unavailable", "denied", "disputed"), "status")
        coverage = CoverageResultV2.from_mapping(data["coverage"])
        _utc(self.assessed_at, "assessed_at")
        if self.verified_at is not None:
            _utc(self.verified_at, "verified_at")
        until = _dependency(lambda: ref.ValidUntil.from_mapping(data["valid_until"]), "valid_until")
        _choice(self.reason, _REASONS, "reason")
        if not _same(bound, coverage.binding):
            _fail("BINDING_MISMATCH", "binding")
        if self.status == "verified":
            rules = json.loads(bound.context.control_snapshot.wire)["versions"]["rules"]
            if (
                any(
                    rules[n] is None
                    for n in (
                        "control_rule",
                        "context_encoding",
                        "purpose_rule",
                        "verifier_rule",
                        "eligibility_rule",
                        "delivery_rule",
                    )
                )
                or bound.context.evidence_rules.trust_rule is None
                or bound.context.evidence_rules.coverage_rule is None
            ):
                _fail("VERSION_UNAVAILABLE", "receipt")
        if coverage.checked_at is not None and coverage.checked_at > self.assessed_at:
            _fail("TIME_MISMATCH", "time")
        valid = False
        if self.reason == coverage.reason:
            if self.status == "verified":
                valid = (
                    coverage.outcome == "complete_clear"
                    and self.reason == "OK"
                    and self.verified_at == self.assessed_at
                    and _valid(until, self.assessed_at)
                )
            elif self.verified_at is None:
                if self.status == "disputed":
                    valid = (
                        coverage.outcome == "complete_disclosable_conflict"
                        and self.reason == "DISCLOSABLE_CONFLICT"
                        and until.kind == "unknown"
                    )
                elif self.status == "denied":
                    valid = (
                        coverage.outcome == "incomplete"
                        and coverage.checked_at is None
                        and self.reason in ("AUTHZ_DENIED", "DELETED")
                        and until.kind == "unknown"
                    )
                elif self.status == "stale":
                    valid = (
                        coverage.outcome == "incomplete"
                        and coverage.checked_at is None
                        and self.reason in _STALE
                        and until.kind == "unknown"
                    )
                elif self.status == "unavailable":
                    valid = (
                        (coverage.outcome == "restricted_ineligible" and self.reason == "RESTRICTED_INELIGIBLE")
                        or (
                            coverage.outcome == "incomplete"
                            and coverage.checked_at is not None
                            and self.reason in _CHECKED
                        )
                        or (
                            coverage.outcome == "incomplete"
                            and coverage.checked_at is None
                            and self.reason in _UNAVAILABLE
                        )
                    ) and until.kind == "unknown"
                    valid = valid or (
                        coverage.outcome == "incomplete"
                        and coverage.checked_at is None
                        and self.reason == "EXPIRED"
                        and _expired(until, self.assessed_at)
                    )
        if not valid:
            _fail("MATRIX_MISMATCH", "receipt")
        object.__setattr__(self, "binding", bound)
        object.__setattr__(self, "coverage", coverage)
        object.__setattr__(self, "valid_until", until)


@dataclass(frozen=True, slots=True)
class EligibilityResultV2:
    schema_version: Literal[2]
    eligibility_id: str
    binding: binding.BindingV2
    receipt_id: str
    status: EligibilityStatus
    evaluated_at: datetime
    valid_until: ref.ValidUntil
    reason: InternalReason
    _: KW_ONLY
    receipt: InitVar[VerificationReceiptV2]

    def __post_init__(self, receipt):
        data = _tree(self, direct=True)
        _version(self.schema_version)
        _id(self.eligibility_id, "eligibility_id")
        bound = _binding(data["binding"])
        _id(self.receipt_id, "receipt_id")
        _choice(
            self.status,
            ("eligible", "background_only", "history_only", "excluded", "needs_verification", "denied"),
            "status",
        )
        _utc(self.evaluated_at, "evaluated_at")
        until = _dependency(lambda: ref.ValidUntil.from_mapping(data["valid_until"]), "valid_until")
        _choice(self.reason, _REASONS, "reason")
        if type(receipt) is not VerificationReceiptV2:
            _fail("RECEIPT_REQUIRED", "receipt")
        receipt = _rebuild(receipt)
        if not _same(bound, receipt.binding):
            _fail("BINDING_MISMATCH", "binding")
        if self.receipt_id != receipt.receipt_id:
            _fail("BINDING_MISMATCH", "receipt_id")
        if receipt.assessed_at > self.evaluated_at:
            _fail("TIME_MISMATCH", "time")
        valid = False
        if receipt.status == "denied":
            valid = self.status == "denied" and self.reason == receipt.reason and until.kind == "unknown"
        elif receipt.status in ("stale", "unavailable", "disputed"):
            valid = (
                self.status == "needs_verification" and self.reason == receipt.reason and until == receipt.valid_until
            )
        elif _expired(receipt.valid_until, self.evaluated_at):
            valid = self.status == "needs_verification" and self.reason == "EXPIRED" and until == receipt.valid_until
        else:
            mode = json.loads(bound.context.control_snapshot.wire)["use"]["use_mode"]
            usable = _valid(until, self.evaluated_at) and _not_later(until, receipt.valid_until)
            if self.status == "eligible":
                valid = bound.target.kind == "canonical" and mode == "formal" and self.reason == "OK" and usable
            elif self.status == "background_only":
                valid = mode == "background" and self.reason == "USE_INELIGIBLE" and usable
            elif self.status == "history_only":
                valid = (
                    bound.target.kind == "canonical"
                    and mode == "history"
                    and self.reason == "USE_INELIGIBLE"
                    and usable
                )
            elif self.status in ("excluded", "needs_verification"):
                valid = self.reason == "USE_INELIGIBLE" and until.kind == "unknown"
        if not valid:
            _fail("MATRIX_MISMATCH", "eligibility")
        object.__setattr__(self, "binding", bound)
        object.__setattr__(self, "valid_until", until)

    @classmethod
    def from_mapping(cls, payload: Payload, *, receipt: VerificationReceiptV2) -> Self:
        if cls is not EligibilityResultV2:
            _fail()
        return cls(**_parsed(cls, payload), receipt=receipt)


_TYPES = (CoverageResultV2, VerificationReceiptV2, EligibilityResultV2)
AssessmentValue = CoverageResultV2 | VerificationReceiptV2 | EligibilityResultV2


def _rebuild(value, receipt=None):
    if type(value) not in _TYPES:
        _fail()
    if type(value) is EligibilityResultV2:
        if type(receipt) is not VerificationReceiptV2:
            _fail("RECEIPT_REQUIRED", "receipt")
        return EligibilityResultV2.from_mapping(_tree(value, direct=True), receipt=receipt)
    if receipt is not None:
        _fail()
    return type(value).from_mapping(_tree(value, direct=True))


def parse_coverage(payload: Payload) -> CoverageResultV2:
    return CoverageResultV2.from_mapping(payload)


def parse_verification_receipt(payload: Payload) -> VerificationReceiptV2:
    return VerificationReceiptV2.from_mapping(payload)


def parse_eligibility(payload: Payload, *, receipt: VerificationReceiptV2) -> EligibilityResultV2:
    return EligibilityResultV2.from_mapping(payload, receipt=receipt)


def validate_assessment_fields(value: AssessmentValue, *, receipt: VerificationReceiptV2 | None = None) -> None:
    _rebuild(value, receipt)


def canonical_assessment_bytes(
    value: AssessmentValue, *, receipt: VerificationReceiptV2 | None = None, encoding: str = _ENCODING
) -> bytes:
    if type(encoding) is not str or encoding != _ENCODING:
        _fail("UNSUPPORTED_VERSION", "encoding")
    return _dump(_tree(_rebuild(value, receipt), direct=True))
