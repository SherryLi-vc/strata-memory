"""Pure JEV parsing for synthetic wire bytes (strata.jev-profile/1).

No HTTP, credentials, clock reads, retries, or billing operations belong here.
Public types and validation belong exclusively to E05 decision_contracts.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from strata_memory.algorithms.decision_contracts import DecisionParseResult, DecisionRequest


class _PayloadError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _WireNumber(str):
    """Private JSON numeric token; distinct from provider JSON strings."""


def _load_payload(payload):
    if type(payload) is not bytes:
        raise _PayloadError("RESPONSE_INVALID")
    if len(payload) > 262144:
        raise _PayloadError("RESPONSE_LIMIT")
    try:
        text = payload.decode("utf-8")
        # Count nesting before allocating decoded containers. Brackets inside
        # JSON strings do not count; the JSON decoder validates syntax later.
        depth = 0
        quoted = escaped = False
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
                    raise ValueError
            elif char in "]}":
                depth -= 1

        def pairs(items):
            obj = {}
            for key, value in items:
                if key in obj:
                    raise ValueError
                obj[key] = value
            return obj

        def constant(_):
            raise ValueError

        result = json.loads(
            text, parse_int=_WireNumber, parse_float=_WireNumber, parse_constant=constant, object_pairs_hook=pairs
        )

        def scalar_strings(value):
            if isinstance(value, str):
                if any(c == "\0" or 0xD800 <= ord(c) <= 0xDFFF for c in value):
                    raise ValueError
            elif isinstance(value, dict):
                for k, v in value.items():
                    scalar_strings(k)
                    scalar_strings(v)
            elif isinstance(value, list):
                for v in value:
                    scalar_strings(v)

        scalar_strings(result)
        return result
    except (ValueError, RecursionError):
        # No provider data or exception repr in the outward error.
        raise _PayloadError("RESPONSE_INVALID") from None


def _number(value):
    if not isinstance(value, _WireNumber) or len(value) > 128:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    sign, digits, exponent = number.as_tuple()
    n = len(digits)
    # Bound fixed-point expansion BEFORE format(), including fractional zeros.
    expanded = n + exponent if exponent >= 0 else n + 1 if n + exponent > 0 else 2 - exponent
    if expanded + sign > 128:
        return None
    return number


def _cost(value):
    number = _number(value)
    if number is None or value.startswith("-"):
        return None, None
    return format(number, "f"), str(value)


def _token(value):
    if not isinstance(value, _WireNumber) or len(value) > 19:
        return None
    if re.fullmatch(r"-?(0|[1-9][0-9]*)", value) is None:
        return None
    number = int(value)
    return number if 0 <= number <= 2**63 - 1 else None


def _usage_values(value):
    if not isinstance(value, dict):
        return None, None, None, None, False
    input_tokens = _token(value.get("input_tokens"))
    output_tokens = _token(value.get("output_tokens"))
    cost, lexeme = _cost(value.get("cost"))
    complete = all(v is not None for v in (input_tokens, output_tokens, cost))
    return input_tokens, output_tokens, cost, lexeme, complete


def _answer_values(kind, labels, raw):
    """Private wire fields only; caller creates the shared, validated DTO."""
    if not isinstance(raw, dict) or raw.get("type") != kind:
        return None
    confidence = None
    if raw.get("confidence") is not None:
        confidence = _number(raw["confidence"])
        if confidence is None or not 0 <= confidence <= 1:
            return None
    value = raw.get(kind)
    if kind == "choice":
        if type(value) is not str or value not in labels:
            return None
    else:
        value = _number(value)
        upper = 1 if kind == "noul" else len(labels) - 1
        if value is None or not 0 <= value <= upper:
            return None
    fields = {kind: value, "confidence": confidence}
    if kind == "noul":
        return fields
    probabilities = raw.get("probabilities")
    fields["probabilities"] = None
    if probabilities is None:
        return fields
    if not isinstance(probabilities, dict) or set(probabilities) != set(labels):
        return None
    ordered = tuple((key, _number(probabilities[key])) for key in labels)
    if any(p is None or not 0 <= p <= 1 for _, p in ordered):
        return None
    # Rational arithmetic is independent of the process Decimal precision or
    # traps. Values are already bounded to 128 expanded characters.
    exact = tuple(Fraction(p) for _, p in ordered)
    tolerance = Fraction(1, 1000000)
    if abs(sum(exact) - 1) > tolerance:
        return None
    if kind == "choice":
        if exact[labels.index(value)] != max(exact):
            return None
    if kind == "score":
        expected = sum(i * p for i, p in enumerate(exact))
        if abs(Fraction(value) - expected) > tolerance:
            return None
    fields["probabilities"] = ordered
    return fields


def _identity(value):
    if (
        type(value) is str
        and 0 < len(value) <= 128
        and value == value.strip()
        and not any(c == "\0" or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    ):
        return value
    return None


def parse_jev_response(
    request: DecisionRequest,
    payload: bytes,
    *,
    observed_at: datetime,
) -> DecisionParseResult:
    """Parse one bounded synthetic response using the frozen shared contract.

    The returned provider/model/usage values remain untrusted claims. In
    particular, unavailable never means that a sent reservation may be freed.
    """
    from strata_memory.algorithms import decision_contracts as dc

    dc.validate_jev_request(request)
    # The sole shared encoder checks the FINAL wire-byte cap as well. Do not
    # reconstruct JSON here or silently choose a different canonical encoding.
    dc.encode_jev_request(request)
    if type(observed_at) is not datetime or observed_at.tzinfo is None or observed_at.utcoffset() != timedelta(0):
        raise dc.DecisionContractError("INPUT_INVALID", "generated_at")

    reason = None
    raw = None
    try:
        raw = _load_payload(payload)
    except _PayloadError as error:
        reason = error.code
    if reason is None and not isinstance(raw, dict):
        reason = "RESPONSE_INVALID"

    usage = None
    lexeme = None
    usage_complete = False
    actual_model = provider = revision = calibration = None
    identity_invalid = False
    answers = ()
    if isinstance(raw, dict):
        actual_model = _identity(raw.get("model"))
        provider = _identity(raw.get("provider"))
        revision = _identity(raw.get("model_revision"))
        calibration = _identity(raw.get("calibration_revision"))
        identity_invalid = any(
            raw.get(field) is not None and parsed is None
            for field, parsed in (("model_revision", revision), ("calibration_revision", calibration))
        )
        # Extract usable billing observations before choosing a business error.
        # Only a fully decoded object may contribute such observations.
        if isinstance(raw.get("usage"), dict):
            inputs, outputs, cost, lexeme, usage_complete = _usage_values(raw["usage"])
            usage = dc.Usage(input_tokens=inputs, output_tokens=outputs, cost=cost)
        raw_answers = raw.get("answers")
        expected_ids = {q.id for q in request.questions}
        if raw_answers is not None and not isinstance(raw_answers, dict):
            reason = "RESPONSE_INVALID"
        elif isinstance(raw_answers, dict) and any(
            isinstance(raw_answers.get(qid), dict) and raw_answers[qid].get("type") == "refusal" for qid in expected_ids
        ):
            reason = "ANSWER_REFUSED"
        elif not isinstance(raw_answers, dict) or set(raw_answers) != expected_ids:
            reason = "DECISION_MISMATCH"
        else:
            built = []
            for question in request.questions:
                if question.type == "choice":
                    labels = tuple(c.label for c in question.criteria)
                elif question.type == "score":
                    labels = tuple(str(i) for i in range(len(question.criteria)))
                else:
                    labels = ()
                fields = _answer_values(question.type, labels, raw_answers[question.id])
                if fields is None:
                    reason = "DECISION_MISMATCH"
                    break
                if fields.get("probabilities") is not None:
                    fields["probabilities"] = tuple(dc.Probability(key=k, value=v) for k, v in fields["probabilities"])
                constructor = {"noul": dc.NoulAnswer, "choice": dc.ChoiceAnswer, "score": dc.ScoreAnswer}
                built.append(constructor[question.type](id=question.id, type=question.type, **fields))
            if reason is None:
                answers = tuple(built)

        if reason is None:
            if actual_model is not None and actual_model != request.model.requested_model:
                reason = "MODEL_MISMATCH"
            elif actual_model is None or provider is None or identity_invalid:
                reason = "VERSION_UNVERIFIED"
            elif not usage_complete:
                reason = "USAGE_UNVERIFIED"

    response = dc.DecisionResponse(
        request=request,
        profile="strata.jev-profile/1",
        contract_version="strata.decision/1",
        request_id=request.request_id,
        status="unavailable" if reason else "ok",
        reason=reason,
        answers=() if reason else answers,
        model=dc.ModelIdentity(
            gateway=request.model.gateway,
            requested_model=request.model.requested_model,
            actual_model=actual_model,
            provider=provider,
            model_revision=revision,
            calibration_revision=calibration,
        ),
        usage=usage,
        generated_at=observed_at,
    )
    dc.validate_decision_response(request, response, profile="strata.jev-profile/1")
    observation = dc.CostObservation(
        request_id=request.request_id,
        reported_model=actual_model,
        usage=usage,
        raw_cost_lexeme=lexeme,
        cost_state="known" if lexeme is not None else "unknown",
        origin="untrusted_provider_claim",
    )
    return dc.DecisionParseResult(response=response, cost_observation=observation)
