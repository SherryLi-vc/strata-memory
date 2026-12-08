"""strata.evidence-reference/1: pure, untrusted values, encoding and digest frames.

No Git, IO, clock, approval, coverage, context or authorization operations.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from typing import Literal, Self

_ENCODING = "evidence-reference-json/1"
_LIMIT = 1_048_576
_TYPES: tuple[type, ...] = ()
Payload = dict | str | bytes


class EvidenceReferenceError(ValueError):
    """Fixed schema paths only; untrusted input is never included in diagnostics."""

    def __init__(self, code: str, field: str = "record"):
        self.code, self.field = code, field
        super().__init__(f"{code}:{field}")


def _fail(code="INVALID_SHAPE", field="record"):
    raise EvidenceReferenceError(code, field) from None


def _utf8(value, code="INVALID_SHAPE", field="record"):
    try:
        return value.encode("utf-8")
    except UnicodeError:
        _fail(code, field)


def _bounded(value, *, direct=False):
    """Charge compact JSON bytes before copying, with bounded depth and no callbacks."""
    budget = _LIMIT
    active = set()

    def charge(n):
        nonlocal budget
        budget -= n
        if budget < 0:
            _fail("LIMIT_EXCEEDED")

    def walk(v, depth):
        t = type(v)
        if t is str:
            if len(v) > _LIMIT:
                _fail("LIMIT_EXCEEDED")
            charge(len(_utf8(json.dumps(v, ensure_ascii=False))))
        elif v is None or t is bool:
            charge(4 if v is None or v is True else 5)
        elif t is int:
            if v.bit_length() > _LIMIT * 4:
                _fail("LIMIT_EXCEEDED")
            try:
                charge(len(str(v)))
            except ValueError:
                _fail()
        elif t is float and math.isfinite(v):
            charge(len(str(v)))
        elif direct and t is datetime:
            charge(29)  # quoted canonical instant, checked by field validator
        elif t in (dict, list, tuple) or direct and t in _TYPES:
            if depth > 16:
                _fail("LIMIT_EXCEEDED")
            if id(v) in active:
                _fail()
            active.add(id(v))
            charge(2)
            if t in (list, tuple):
                for i, child in enumerate(v):
                    if i:
                        charge(1)
                    walk(child, depth + 1)
            else:
                items = ((f.name, getattr(v, f.name)) for f in fields(v)) if t in _TYPES else v.items()
                for i, (key, child) in enumerate(items):
                    if type(key) is not str:
                        _fail()
                    if i:
                        charge(1)
                    walk(key, depth + 1)
                    charge(1)
                    walk(child, depth + 1)
            active.remove(id(v))
        else:
            _fail()

    try:
        walk(value, 1)
    except (AttributeError, RecursionError):
        _fail()


def _pairs(items):
    result = {}
    for k, v in items:
        if k in result:
            _fail()
        result[k] = v
    return result


def _payload(value):
    if type(value) in (str, bytes):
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
        # Bound nesting before json.loads, without interpreting brackets in strings.
        depth, quoted, escaped = 0, False, False
        for char in text:
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                depth += 1
                if depth > 16:
                    _fail("LIMIT_EXCEEDED")
            elif char in "]}":
                depth -= 1
        try:
            value = json.loads(text, object_pairs_hook=_pairs, parse_constant=lambda _: _fail())
        except (ValueError, RecursionError):
            _fail()
    if type(value) is not dict:
        _fail()
    _bounded(value)
    return value


def _keys(value, expected):
    if set(value) != set(expected):
        _fail()


def _choice(value, choices, code="INVALID_SHAPE", field="record"):
    if type(value) is not str or value not in choices:
        _fail(code, field)


def _identifier(value, field):
    if (
        type(value) is not str
        or not 1 <= len(value) <= 128
        or value != value.strip()
        or any(unicodedata.category(c) == "Cc" for c in value)
    ):
        _fail("INVALID_IDENTIFIER", field)
    _utf8(value, "INVALID_IDENTIFIER", field)


def _positive(value, field):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        _fail("INVALID_REVISION", field)


def _hex(value, width, code, field):
    if type(value) is not str or re.fullmatch("[0-9a-f]{" + str(width) + "}", value) is None:
        _fail(code, field)


def _path(value):
    if (
        type(value) is not str
        or not 1 <= len(value) <= 512
        or any(unicodedata.category(c) == "Cc" for c in value)
        or value.startswith("/")
        or "\\" in value
        or re.match(r"^[A-Za-z]:", value)
        or any(x in ("", ".", "..") for x in value.split("/"))
    ):
        _fail("INVALID_PATH", "path")
    _utf8(value, "INVALID_PATH", "path")


def _instant(value):
    if type(value) is not datetime or type(value.tzinfo) is not timezone or value.utcoffset() != timedelta(0):
        _fail("INVALID_TIME", "value")


def _time_parse(value):
    if (
        type(value) is not str
        or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value) is None
    ):
        _fail("INVALID_TIME", "value")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        _fail("INVALID_TIME", "value")


def _time_wire(v):
    return f"{v.year:04d}-{v.month:02d}-{v.day:02d}T{v.hour:02d}:{v.minute:02d}:{v.second:02d}.{v.microsecond:06d}Z"


class _Value:
    __slots__ = ()

    @classmethod
    def from_mapping(cls, payload: Payload) -> Self:
        if cls not in _TYPES:
            _fail()
        value = _payload(payload)
        if cls is RevisionSlot:
            if "state" not in value or not set(value) <= {"state", "value"}:
                _fail()
            _choice(value.get("state"), ("known", "missing"), "INVALID_REVISION", "revision")
            expected = ("state", "value") if value["state"] == "known" else ("state",)
        elif cls in (QueryTime, ValidUntil):
            if "kind" not in value or not set(value) <= {"kind", "value"}:
                _fail()
            choices = ("instant", "not_applicable") if cls is QueryTime else ("instant", "unbounded", "unknown")
            _choice(value.get("kind"), choices, "INVALID_TIME", "value")
            expected = ("kind", "value") if value["kind"] == "instant" else ("kind",)
        else:
            expected = tuple(f.name for f in fields(cls))
        _keys(value, expected)
        data = dict(value)
        if cls in (QueryTime, ValidUntil) and data["kind"] == "instant":
            data["value"] = _time_parse(data["value"])
        return cls(**data)


def _nested(value, cls):
    if type(value) is cls:
        try:
            return cls(**{f.name: getattr(value, f.name) for f in fields(cls)})
        except AttributeError:
            _fail()
    if type(value) is not dict:
        _fail()
    return cls.from_mapping(value)


@dataclass(frozen=True, slots=True)
class LineSection(_Value):
    kind: Literal["line_range"]
    start_line: int
    end_line: int
    blob_sha256: str

    def __post_init__(self):
        _bounded(self, direct=True)
        _choice(self.kind, ("line_range",), field="section")
        _positive(self.start_line, "section.start_line")
        _positive(self.end_line, "section.end_line")
        _hex(self.blob_sha256, 64, "INVALID_DIGEST", "section.blob_sha256")
        if self.start_line > self.end_line:
            _fail("INVALID_SHAPE", "section")


@dataclass(frozen=True, slots=True)
class EvidenceReference(_Value):
    repository_id: str
    document_id: str
    commit_algorithm: Literal["sha1", "sha256"]
    commit: str
    path: str
    section: LineSection
    section_sha256: str
    approval_ref: str | None

    def __post_init__(self):
        _bounded(self, direct=True)
        _identifier(self.repository_id, "repository_id")
        _identifier(self.document_id, "document_id")
        _choice(self.commit_algorithm, ("sha1", "sha256"), "INVALID_COMMIT", "commit_algorithm")
        _hex(self.commit, 40 if self.commit_algorithm == "sha1" else 64, "INVALID_COMMIT", "commit")
        _path(self.path)
        object.__setattr__(self, "section", _nested(self.section, LineSection))
        _hex(self.section_sha256, 64, "INVALID_DIGEST", "section_sha256")
        if self.approval_ref is not None:
            _identifier(self.approval_ref, "approval_ref")


@dataclass(frozen=True, slots=True)
class RevisionSlot(_Value):
    state: Literal["known", "missing"]
    value: int | None = None

    def __post_init__(self):
        _bounded(self, direct=True)
        _choice(self.state, ("known", "missing"), "INVALID_REVISION", "revision")
        if self.state == "known":
            _positive(self.value, "value")
        elif self.value is not None:
            _fail("INVALID_REVISION", "value")


@dataclass(frozen=True, slots=True)
class QueryTime(_Value):
    kind: Literal["instant", "not_applicable"]
    value: datetime | None = None

    def __post_init__(self):
        _bounded(self, direct=True)
        _choice(self.kind, ("instant", "not_applicable"), "INVALID_TIME", "value")
        if self.kind == "instant":
            _instant(self.value)
        elif self.value is not None:
            _fail("INVALID_TIME", "value")


@dataclass(frozen=True, slots=True)
class ValidUntil(_Value):
    kind: Literal["instant", "unbounded", "unknown"]
    value: datetime | None = None

    def __post_init__(self):
        _bounded(self, direct=True)
        _choice(self.kind, ("instant", "unbounded", "unknown"), "INVALID_TIME", "value")
        if self.kind == "instant":
            _instant(self.value)
        elif self.value is not None:
            _fail("INVALID_TIME", "value")


@dataclass(frozen=True, slots=True)
class TargetRef(_Value):
    kind: Literal["canonical", "proposal"]
    id: str
    revision: RevisionSlot

    def __post_init__(self):
        _bounded(self, direct=True)
        _choice(self.kind, ("canonical", "proposal"))
        _identifier(self.id, "record")
        object.__setattr__(self, "revision", _nested(self.revision, RevisionSlot))
        if self.kind == "canonical" and self.revision.state != "known":
            _fail("INVALID_REVISION", "revision")


_TYPES = (LineSection, EvidenceReference, RevisionSlot, QueryTime, ValidUntil, TargetRef)
Value = LineSection | EvidenceReference | RevisionSlot | QueryTime | ValidUntil | TargetRef


def _rebuild(value):
    if type(value) not in _TYPES:
        _fail()
    return _nested(value, type(value))


def parse_evidence_reference(payload: Payload) -> EvidenceReference:
    return EvidenceReference.from_mapping(payload)


def validate_reference_fields(value: Value) -> None:
    _rebuild(value)


def _wire(value):
    if type(value) is datetime:
        return _time_wire(value)
    if type(value) in _TYPES:
        result = {f.name: _wire(getattr(value, f.name)) for f in fields(value)}
        if (
            type(value) is RevisionSlot
            and value.state == "missing"
            or type(value) in (QueryTime, ValidUntil)
            and value.kind != "instant"
        ):
            del result["value"]
        return result
    return value


def _encode(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _LIMIT:
        _fail("LIMIT_EXCEEDED")
    return raw


def _encoding(encoding):
    if type(encoding) is not str or encoding != _ENCODING:
        _fail("UNSUPPORTED_VERSION", "encoding")


def canonical_reference_bytes(value: Value, *, encoding: str = _ENCODING) -> bytes:
    _encoding(encoding)
    return _encode(_wire(_rebuild(value)))


def canonical_reference_set_bytes(
    references: list[EvidenceReference] | tuple[EvidenceReference, ...], *, encoding: str = _ENCODING
) -> bytes:
    if type(references) not in (list, tuple):
        _fail()
    if len(references) > 64:
        _fail("LIMIT_EXCEEDED", "references")
    _encoding(encoding)
    validated = []
    for ref in references:
        if type(ref) is not EvidenceReference:
            _fail()
        item = _rebuild(ref)
        validated.append((item, _encode(_wire(item))))
    # Validate every item before testing duplicates/conflicts; never silently deduplicate.
    seen, locators = set(), set()
    for item, encoded in validated:
        if encoded in seen:
            _fail("DUPLICATE_REFERENCE", "references")
        seen.add(encoded)
    for item, _ in validated:
        locator = (
            item.repository_id,
            item.commit_algorithm,
            item.commit,
            item.path,
            item.section.start_line,
            item.section.end_line,
        )
        if locator in locators:
            _fail("REFERENCE_CONFLICT", "references")
        locators.add(locator)
    raw = b"[" + b",".join(sorted(seen)) + b"]"
    if len(raw) > _LIMIT:
        _fail("LIMIT_EXCEEDED", "references")
    return raw


def _text(value, field):
    if type(value) is not str:
        _fail(field=field)
    if len(value) > _LIMIT:
        _fail("LIMIT_EXCEEDED", field)
    raw = _utf8(value, field=field)
    if len(raw) > _LIMIT:
        _fail("LIMIT_EXCEEDED", field)
    if "\x00" in value:
        _fail(field=field)
    return raw


def _digest(tag, part):
    frame = b"STRATA-EVIDENCE/1\x00" + tag + b"\x00" + len(part).to_bytes(8, "big") + part
    return hashlib.sha256(frame).hexdigest()


def content_digest(content: str) -> str:
    return _digest(b"content", _text(content, "content"))


def question_digest(question: str) -> str:
    return _digest(b"question", _text(question, "question"))


def evidence_set_digest(references: list[EvidenceReference] | tuple[EvidenceReference, ...]) -> str:
    return _digest(b"evidence-set", canonical_reference_set_bytes(references))
