"""Frozen strata.decision/1 and jev-wire/1 pure contracts.

Structural validity is not authorization, calibrated confidence, or billing proof.
No wire response parser (E07), clock, transport, credentials, or budget operations.
"""

from __future__ import annotations

import json
import re
from dataclasses import InitVar, dataclass, fields
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, localcontext
from enum import Enum
from typing import Literal

MAX_BYTES = 1_048_576
PROFILE = "strata.jev-profile/1"
MODEL = "typesafe/jev-1.14"
_TYPES = set()


class DecisionReason(str, Enum):
    INPUT_INVALID = "INPUT_INVALID"
    INPUT_LIMIT = "INPUT_LIMIT"
    RESPONSE_LIMIT = "RESPONSE_LIMIT"
    RESPONSE_INVALID = "RESPONSE_INVALID"
    DECISION_MISMATCH = "DECISION_MISMATCH"
    MODEL_MISMATCH = "MODEL_MISMATCH"
    VERSION_UNVERIFIED = "VERSION_UNVERIFIED"
    ANSWER_REFUSED = "ANSWER_REFUSED"
    USAGE_UNVERIFIED = "USAGE_UNVERIFIED"
    TRANSPORT_UNAVAILABLE = "TRANSPORT_UNAVAILABLE"


class DecisionContractError(ValueError):
    def __init__(self, code="INPUT_INVALID", field="record"):
        self.code = code.value if isinstance(code, DecisionReason) else code
        self.field = field
        super().__init__(f"{self.code}:{field}")


def _fail(code="INPUT_INVALID", field="record"):
    raise DecisionContractError(code, field)


def _text(value, limit=128, *, empty=False, trimmed=True):
    if type(value) is not str or (not value and not empty) or "\x00" in value:
        _fail()
    if len(value) > limit:
        _fail("INPUT_LIMIT")
    if trimmed and value != value.strip():
        _fail()
    try:
        value.encode("utf-8")
    except UnicodeError:
        _fail()
    return value


def _nullable_id(value):
    return None if value is None else _text(value)


def _constant(value, choices):
    if type(value) is not str or value not in choices:
        _fail()
    return value


def _number(value):
    if type(value) not in (int, Decimal):
        _fail()
    if type(value) is int and value.bit_length() > 426:
        _fail("INPUT_LIMIT")
    value = Decimal(value)
    if not value.is_finite():
        _fail()
    sign, digits, exponent = value.as_tuple()
    # Bound exponent before fixed-point expansion, including zero with huge scale.
    if len(digits) > 128 or abs(exponent) > 128 or len(str(value)) > 128:
        _fail("INPUT_LIMIT")
    integer_digits = max(1, len(digits) + exponent)
    size = sign + integer_digits + (1 - exponent if exponent < 0 else 0)
    if size > 128:
        _fail("INPUT_LIMIT")
    return value


def _raw_decimal(raw):
    if len(raw) > 128:
        _fail("INPUT_LIMIT")
    exponent = re.split("[eE]", raw)
    if len(exponent) > 1 and abs(int(exponent[1])) > 128:
        _fail("INPUT_LIMIT")
    try:
        return _number(Decimal(raw))
    except (DecimalException, ValueError):
        _fail()


def _probability(value):
    value = _number(value)
    if not Decimal(0) <= value <= Decimal(1):
        _fail()
    return value


def _optional_probability(value):
    return None if value is None else _probability(value)


def _usd(value):
    if type(value) is not str or len(value) > 128:
        _fail()
    if re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]+)?", value, flags=re.ASCII) is None:
        _fail()
    return value


def _tokens(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
        _fail()
    return value


def _utc(value):
    if type(value) is str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value, flags=re.ASCII):
            _fail()
        try:
            value = datetime.fromisoformat(value[:-1] + "+00:00")
        except ValueError:
            _fail()
    if type(value) is not datetime or type(value.tzinfo) is not timezone or value.utcoffset().total_seconds() != 0:
        _fail()
    return value


def _seq(value, minimum=0, maximum=32):
    if type(value) not in (list, tuple):
        _fail()
    if not minimum <= len(value) <= maximum:
        _fail("INPUT_LIMIT")
    return value


def _measure(value):
    """Size/depth/cycle guard with no output container allocation."""
    budget = MAX_BYTES
    active = set()

    def charge(n):
        nonlocal budget
        budget -= n
        if budget < 0:
            _fail("INPUT_LIMIT")

    def visit(item, depth):
        if depth > 16:
            _fail("INPUT_LIMIT")
        kind = type(item)
        if kind is str:
            if len(item) > budget:
                _fail("INPUT_LIMIT")
            _text(item, MAX_BYTES, empty=True, trimmed=False)
            charge(len(json.dumps(item, ensure_ascii=False).encode("utf-8")))
        elif item is None or kind is bool:
            charge(4 if item is None or item is True else 5)
        elif kind in (int, Decimal):
            charge(len(format(_number(item), "f")))
        elif kind is datetime:
            visit(_utc(item).isoformat(), depth + 1)
        elif kind is DecisionReason:
            visit(item.value, depth + 1)
        elif kind in (dict, list, tuple) or kind in _TYPES:
            if id(item) in active:
                _fail()
            active.add(id(item))
            try:
                if kind in _TYPES:
                    pairs = [(f.name, getattr(item, f.name)) for f in fields(item)]
                    charge(2 + max(0, len(pairs) - 1) + len(pairs))
                    for key, child in pairs:
                        visit(key, depth + 1)
                        visit(child, depth + 1)
                else:
                    if len(item) > budget:
                        _fail("INPUT_LIMIT")
                    charge(2 + max(0, len(item) - 1))
                    if kind is dict:
                        charge(len(item))
                        for key, child in item.items():
                            if type(key) is not str:
                                _fail()
                            visit(key, depth + 1)
                            visit(child, depth + 1)
                    else:
                        for child in item:
                            visit(child, depth + 1)
            finally:
                active.remove(id(item))
        else:
            _fail()

    visit(value, 0)


def _plain_keys(value):
    # Exact dict may still contain callback-bearing collision keys. Iterating
    # key types does not hash/compare them; do it before named lookup or sets.
    if type(value) is not dict or any(type(key) is not str for key in value):
        _fail()


def _preflight(value, depth=0):
    if depth > 16:
        _fail("INPUT_LIMIT")
    if type(value) is dict:
        _plain_keys(value)
        # Only called on DTO structures, not arbitrary provider metadata.
        for key in ("questions", "answers", "criteria", "probabilities"):
            if key in value and value[key] is not None:
                _seq(value[key])
        for key in ("questions", "answers", "criteria", "probabilities"):
            children = value.get(key)
            if type(children) in (list, tuple):
                for child in children:
                    if type(child) is dict:
                        _preflight(child, depth + 1)


def _mapping(cls, value):
    if type(value) is not dict:
        _fail()
    _preflight(value)
    allowed = {f.name for f in fields(cls)}
    if len(value) != len(allowed) or set(value) != allowed:
        _fail()
    _measure(value)
    return value


def _typed(cls, value):
    if type(value) is cls:
        if cls is DecisionResponse:
            return cls.from_mapping(
                {f.name: getattr(value, f.name) for f in fields(value)},
                request=value._bound_request,
                profile=value._bound_profile,
            )
        return cls(**{f.name: getattr(value, f.name) for f in fields(value)})
    return cls.from_mapping(value)


class _DTO:
    def __init_subclass__(cls):
        _TYPES.add(cls)

    @classmethod
    def from_mapping(cls, value):
        value = _mapping(cls, value)
        return cls(**value)

    def __post_init__(self):
        _preflight({f.name: getattr(self, f.name) for f in fields(self)})
        _measure(self)
        self._validate()

    def _put(self, name, value):
        object.__setattr__(self, name, value)


@dataclass(frozen=True)
class DecisionScope(_DTO):
    tenant_id: str
    user_id: str
    binding_id: str
    project_id: str
    memory_space_id: str
    module_id: str | None

    def _validate(self):
        _text(self.tenant_id, empty=True)
        for name in ("user_id", "binding_id", "project_id", "memory_space_id"):
            _text(getattr(self, name))
        _nullable_id(self.module_id)


@dataclass(frozen=True)
class RequestedModel(_DTO):
    gateway: str
    requested_model: str

    def _validate(self):
        _text(self.gateway)
        _text(self.requested_model)


@dataclass(frozen=True)
class ChoiceCriterion(_DTO):
    label: str
    description: str

    def _validate(self):
        _text(self.label)
        _text(self.description, 1024, trimmed=False)


@dataclass(frozen=True)
class NoulQuestion(_DTO):
    id: str
    type: str
    instructions: str

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("noul",))
        _text(self.instructions, 4000, trimmed=False)


@dataclass(frozen=True)
class ChoiceQuestion(_DTO):
    id: str
    type: str
    instructions: str
    criteria: tuple[ChoiceCriterion, ...]

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("choice",))
        _text(self.instructions, 4000, trimmed=False)
        values = tuple(_typed(ChoiceCriterion, x) for x in _seq(self.criteria, 2))
        if len({x.label for x in values}) != len(values):
            _fail()
        self._put("criteria", values)


@dataclass(frozen=True)
class ScoreQuestion(_DTO):
    id: str
    type: str
    instructions: str
    criteria: tuple[str, ...]

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("score",))
        _text(self.instructions, 4000, trimmed=False)
        values = tuple(_text(x, 1024, trimmed=False) for x in _seq(self.criteria, 2))
        if len(set(values)) != len(values):
            _fail()
        self._put("criteria", values)


def _question(value):
    if type(value) in (NoulQuestion, ChoiceQuestion, ScoreQuestion):
        return _typed(type(value), value)
    if type(value) is not dict:
        _fail()
    _plain_keys(value)
    tag = value.get("type")
    if type(tag) is not str:
        _fail()
    cls = {"noul": NoulQuestion, "choice": ChoiceQuestion, "score": ScoreQuestion}.get(tag)
    if cls is None:
        _fail()
    return cls.from_mapping(value)


@dataclass(frozen=True)
class DecisionRequest(_DTO):
    contract_version: str
    request_id: str
    purpose: str
    state: str
    questions: tuple
    model: RequestedModel
    scope: DecisionScope
    authz_snapshot_ref: str | None
    reservation_id: str | None

    def _validate(self):
        _constant(self.contract_version, ("strata.decision/1",))
        _text(self.request_id)
        _text(self.purpose)
        _text(self.state, 16000, empty=True, trimmed=False)
        questions = tuple(_question(x) for x in _seq(self.questions, 1))
        if len({x.id for x in questions}) != len(questions):
            _fail()
        self._put("questions", questions)
        self._put("model", _typed(RequestedModel, self.model))
        self._put("scope", _typed(DecisionScope, self.scope))
        _nullable_id(self.authz_snapshot_ref)
        _nullable_id(self.reservation_id)


@dataclass(frozen=True)
class ModelIdentity(_DTO):
    gateway: str
    requested_model: str
    actual_model: str | None
    provider: str | None
    model_revision: str | None
    calibration_revision: str | None

    def _validate(self):
        _text(self.gateway)
        _text(self.requested_model)
        for name in ("actual_model", "provider", "model_revision", "calibration_revision"):
            _nullable_id(getattr(self, name))


@dataclass(frozen=True)
class Usage(_DTO):
    input_tokens: int | None
    output_tokens: int | None
    cost: str | None

    def _validate(self):
        _tokens(self.input_tokens)
        _tokens(self.output_tokens)
        if self.cost is not None:
            _usd(self.cost)


@dataclass(frozen=True)
class Probability(_DTO):
    key: str
    value: Decimal

    def _validate(self):
        _text(self.key)
        self._put("value", _probability(self.value))


def _distribution(value):
    if value is None:
        return None
    result = tuple(_typed(Probability, x) for x in _seq(value, 2))
    if len({x.key for x in result}) != len(result):
        _fail()
    return result


@dataclass(frozen=True)
class NoulAnswer(_DTO):
    id: str
    type: str
    noul: Decimal
    confidence: Decimal | None

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("noul",))
        self._put("noul", _probability(self.noul))
        self._put("confidence", _optional_probability(self.confidence))


@dataclass(frozen=True)
class ChoiceAnswer(_DTO):
    id: str
    type: str
    choice: str
    confidence: Decimal | None
    probabilities: tuple[Probability, ...] | None

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("choice",))
        _text(self.choice)
        self._put("confidence", _optional_probability(self.confidence))
        self._put("probabilities", _distribution(self.probabilities))


@dataclass(frozen=True)
class ScoreAnswer(_DTO):
    id: str
    type: str
    score: Decimal
    confidence: Decimal | None
    probabilities: tuple[Probability, ...] | None

    def _validate(self):
        _text(self.id)
        _constant(self.type, ("score",))
        self._put("score", _number(self.score))
        self._put("confidence", _optional_probability(self.confidence))
        self._put("probabilities", _distribution(self.probabilities))


def _answer(value):
    if type(value) in (NoulAnswer, ChoiceAnswer, ScoreAnswer):
        return _typed(type(value), value)
    if type(value) is not dict:
        _fail()
    _plain_keys(value)
    tag = value.get("type")
    if type(tag) is not str:
        _fail()
    cls = {"noul": NoulAnswer, "choice": ChoiceAnswer, "score": ScoreAnswer}.get(tag)
    if cls is None:
        _fail()
    return cls.from_mapping(value)


@dataclass(frozen=True)
class DecisionResponse(_DTO):
    contract_version: str
    request_id: str
    status: str
    reason: DecisionReason | None
    answers: tuple
    model: ModelIdentity
    usage: Usage | None
    generated_at: datetime
    request: InitVar[DecisionRequest]
    profile: InitVar[Literal["generic", "strata.jev-profile/1"]]

    def __post_init__(self, request, profile):
        super().__post_init__()
        bound = _typed(DecisionRequest, request)
        _constant(profile, ("generic", PROFILE))
        object.__setattr__(self, "_bound_request", bound)
        object.__setattr__(self, "_bound_profile", profile)
        _validate_association(bound, self, profile)

    @classmethod
    def from_mapping(cls, value, *, request, profile):
        value = _mapping(cls, value)
        return cls(**value, request=request, profile=profile)

    def _validate(self):
        _constant(self.contract_version, ("strata.decision/1",))
        _text(self.request_id)
        _constant(self.status, ("ok", "unavailable"))
        if self.reason is not None:
            try:
                if type(self.reason) not in (str, DecisionReason):
                    _fail()
                self._put("reason", DecisionReason(self.reason))
            except ValueError:
                _fail()
        self._put("answers", tuple(_answer(x) for x in _seq(self.answers)))
        self._put("model", _typed(ModelIdentity, self.model))
        self._put("usage", None if self.usage is None else _typed(Usage, self.usage))
        self._put("generated_at", _utc(self.generated_at))
        if self.status == "ok" and self.reason is not None:
            _fail("DECISION_MISMATCH")
        if self.status == "unavailable" and (self.reason is None or self.answers):
            _fail("DECISION_MISMATCH")


@dataclass(frozen=True)
class CostObservation(_DTO):
    request_id: str
    reported_model: str | None
    usage: Usage | None
    raw_cost_lexeme: str | None
    cost_state: str
    origin: str

    def _validate(self):
        _text(self.request_id)
        _nullable_id(self.reported_model)
        _constant(self.cost_state, ("known", "unknown"))
        _constant(self.origin, ("untrusted_provider_claim",))
        self._put("usage", None if self.usage is None else _typed(Usage, self.usage))
        if self.cost_state == "known":
            raw = self.raw_cost_lexeme
            if (
                type(raw) is not str
                or len(raw) > 128
                or re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?", raw, flags=re.ASCII) is None
            ):
                _fail("DECISION_MISMATCH")
            if self.usage is None or self.usage.cost is None:
                _fail("DECISION_MISMATCH")
            if _raw_decimal(raw) != Decimal(self.usage.cost):
                _fail("DECISION_MISMATCH")
        elif self.raw_cost_lexeme is not None or (self.usage is not None and self.usage.cost is not None):
            _fail("DECISION_MISMATCH")


@dataclass(frozen=True)
class DecisionParseResult(_DTO):
    response: DecisionResponse
    cost_observation: CostObservation

    def _validate(self):
        if type(self.response) is not DecisionResponse:
            _fail()
        self._put("response", _typed(DecisionResponse, self.response))
        self._put("cost_observation", _typed(CostObservation, self.cost_observation))
        obs, response = self.cost_observation, self.response
        if (
            obs.request_id != response.request_id
            or obs.usage != response.usage
            or obs.reported_model != response.model.actual_model
        ):
            _fail("DECISION_MISMATCH")


def _validate_association(request, response, profile):
    if (
        response.request_id != request.request_id
        or response.model.gateway != request.model.gateway
        or response.model.requested_model != request.model.requested_model
    ):
        _fail("DECISION_MISMATCH")
    if profile == PROFILE:
        validate_jev_request(request)
    if response.status == "unavailable":
        return
    if len(response.answers) != len(request.questions):
        _fail("DECISION_MISMATCH")
    for question, answer in zip(request.questions, response.answers, strict=True):
        if (answer.id, answer.type) != (question.id, question.type):
            _fail("DECISION_MISMATCH")
        if type(question) is NoulQuestion:
            continue
        if type(question) is ChoiceQuestion:
            keys = tuple(x.label for x in question.criteria)
            if answer.choice not in keys:
                _fail("DECISION_MISMATCH")
        else:
            keys = tuple(str(i) for i in range(len(question.criteria)))
            if not 0 <= answer.score <= len(keys) - 1:
                _fail("DECISION_MISMATCH")
        if answer.probabilities is None:
            continue
        if tuple(x.key for x in answer.probabilities) != keys:
            _fail("DECISION_MISMATCH")
        with localcontext() as ctx:
            # <=32 values, each expanded <=128 chars: enough for exact sum/product/subtraction.
            ctx.prec = 512
            values = tuple(x.value for x in answer.probabilities)
            if abs(sum(values, Decimal(0)) - 1) > Decimal("0.000001"):
                _fail("DECISION_MISMATCH")
            if type(question) is ChoiceQuestion:
                if values[keys.index(answer.choice)] != max(values):
                    _fail("DECISION_MISMATCH")
            elif abs(answer.score - sum((i * v for i, v in enumerate(values)), Decimal(0))) > Decimal("0.000001"):
                _fail("DECISION_MISMATCH")
    if profile == PROFILE:
        if response.model.actual_model is None or response.model.provider is None:
            _fail("VERSION_UNVERIFIED")
        if response.model.actual_model != MODEL:
            _fail("MODEL_MISMATCH")
        if response.usage is None or any(
            getattr(response.usage, name) is None for name in ("input_tokens", "output_tokens", "cost")
        ):
            _fail("USAGE_UNVERIFIED")


def validate_decision_response(request: DecisionRequest, response: DecisionResponse, *, profile) -> None:
    request = _typed(DecisionRequest, request)
    if type(response) is not DecisionResponse:
        _fail("DECISION_MISMATCH")
    response = _typed(DecisionResponse, response)
    _constant(profile, ("generic", PROFILE))
    _validate_association(request, response, profile)


def _jev(request):
    if request.model.gateway != "openrouter" or request.model.requested_model != MODEL:
        _fail()
    if len(request.state) > 8192:
        _fail("INPUT_LIMIT")
    questions = {}
    for q in request.questions:
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", q.id, flags=re.ASCII) is None:
            _fail()
        if len(q.instructions) > 1024:
            _fail("INPUT_LIMIT")
        spec = dict(type=q.type, instructions=q.instructions)
        if type(q) is ChoiceQuestion:
            spec["criteria"] = {x.label: x.description for x in q.criteria}
        elif type(q) is ScoreQuestion:
            spec["criteria"] = list(q.criteria)
        questions[q.id] = spec
    wire = json.dumps(
        dict(model=request.model.requested_model, state=request.state, questions=questions),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(wire) > 65536:
        _fail("INPUT_LIMIT")
    return wire


def validate_jev_request(request: DecisionRequest) -> None:
    _jev(_typed(DecisionRequest, request))


def encode_jev_request(request: DecisionRequest) -> bytes:
    return _jev(_typed(DecisionRequest, request))


def parse_decision_request(payload) -> DecisionRequest:
    if type(payload) in (str, bytes):
        if len(payload) > MAX_BYTES:
            _fail("INPUT_LIMIT")
        if type(payload) is bytes:
            try:
                payload = payload.decode("utf-8")
            except UnicodeError:
                _fail()
        if payload.startswith("\ufeff"):
            _fail()
        try:
            if len(payload.encode("utf-8")) > MAX_BYTES:
                _fail("INPUT_LIMIT")
        except UnicodeError:
            _fail()
        depth, quoted, escaped = 0, False, False
        for ch in payload:
            if quoted:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    quoted = False
            elif ch == '"':
                quoted = True
            elif ch in "[{":
                depth += 1
                if depth > 16:
                    _fail("INPUT_LIMIT")
            elif ch in "]}":
                depth -= 1

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    _fail()
                result[key] = value
            return result

        def number(raw):
            if len(raw) > 128:
                _fail("INPUT_LIMIT")
            return _raw_decimal(raw)

        try:
            payload = json.loads(
                payload, object_pairs_hook=pairs, parse_float=number, parse_int=number, parse_constant=lambda _: _fail()
            )
        except (ValueError, RecursionError):
            _fail()
    return DecisionRequest.from_mapping(payload)
