"""Offline contract tests; no provider clients, keys, or billing actions."""

import asyncio
import importlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest


@pytest.fixture
def parser():
    return importlib.import_module("strata_memory.intelligence.providers.openrouter_jev")


@pytest.mark.parametrize(
    "payload",
    [
        b'{"x":1,"x":2}',
        b'{"x":NaN}',
        b'{"x":Infinity}',
        b'{"x":-Infinity}',
        b"\xef\xbb\xbf{}",
        b"\xff",
        b'{"x":"\\ud800"}',
        b'{"x":"\\u0000"}',
        b"{} trailing",
        b"[" * 17 + b"0" + b"]" * 17,
    ],
)
def test_untrusted_json_rejected_before_any_observation(parser, payload):
    with pytest.raises(parser._PayloadError) as exc:
        parser._load_payload(payload)
    assert exc.value.code == "RESPONSE_INVALID"


def test_response_limit_precedes_json_error(parser):
    with pytest.raises(parser._PayloadError) as exc:
        parser._load_payload(b"!" * 262145)
    assert exc.value.code == "RESPONSE_LIMIT"
    assert parser._load_payload(b"{}" + b" " * 262142) == {}


@pytest.mark.parametrize(
    "lexeme,cost",
    [
        ("4.2e-6", "0.0000042"),
        ("0.10", "0.10"),
        ("0", "0"),
        ("1e+2", "100"),
        ("0." + "0" * 125 + "1", "0." + "0" * 125 + "1"),
    ],
)
def test_cost_lexeme_exact_without_float_roundtrip(parser, lexeme, cost):
    obj = parser._load_payload(('{"cost":' + lexeme + "}").encode())
    assert parser._cost(obj["cost"]) == (cost, lexeme)


@pytest.mark.parametrize(
    "lexeme",
    [
        "-0",
        "-0.0",
        "-1",
        '"0.1"',
        "true",
        "null",
        "1e999999999",
        "1e-999999999",
        "0." + "0" * 126 + "1",
    ],
)
def test_invalid_cost_does_not_expand_or_become_zero(parser, lexeme):
    obj = parser._load_payload(('{"cost":' + lexeme + "}").encode())
    assert parser._cost(obj["cost"]) == (None, None)


def test_partial_usage_retains_known_cost_when_tokens_invalid(parser):
    obj = parser._load_payload(b'{"input_tokens":true,"output_tokens":0,"cost":0.12345678901234567890123456789}')
    assert parser._usage_values(obj) == (
        None,
        0,
        "0.12345678901234567890123456789",
        "0.12345678901234567890123456789",
        False,
    )


@pytest.mark.parametrize(
    "lexeme,expected",
    [
        ("9223372036854775807", 9223372036854775807),
        ("9223372036854775808", None),
        ("1.0", None),
        ("1e0", None),
        ("true", None),
        ('"1"', None),
        ("-1", None),
    ],
)
def test_token_type_and_boundaries(parser, lexeme, expected):
    value = parser._load_payload(('{"v":' + lexeme + "}").encode())["v"]
    assert parser._token(value) == expected


def test_raw_number_retains_decimal_exactness(parser):
    value = parser._load_payload(b'{"v":0.12345678901234567890123456789}')["v"]
    assert parser._number(value) == Decimal("0.12345678901234567890123456789")


@pytest.mark.parametrize(
    "kind,labels,raw,valid",
    [
        ("noul", (), '{"type":"noul","noul":0.9}', True),
        ("noul", (), '{"type":"noul","noul":true}', False),
        ("noul", (), '{"type":"noul","noul":"0.9"}', False),
        ("noul", (), '{"type":"noul","noul":-0.1}', False),
        ("noul", (), '{"type":"noul","noul":0.9,"confidence":1.1}', False),
        ("choice", ("z", "a"), '{"type":"choice","choice":"z","probabilities":{"a":0.5,"z":0.5}}', True),
        ("choice", ("z", "a"), '{"type":"choice","choice":"a","probabilities":{"a":0.4999999,"z":0.5000001}}', False),
        ("choice", ("z", "a"), '{"type":"choice","choice":"z","probabilities":{"a":0.2,"z":0.800001}}', True),
        ("choice", ("z", "a"), '{"type":"choice","choice":"z","probabilities":{"a":0.2,"z":0.8000011}}', False),
        ("choice", ("z", "a"), '{"type":"choice","choice":"z","probabilities":{"z":1}}', False),
        ("score", ("0", "1", "2"), '{"type":"score","score":1.7,"probabilities":{"2":0.8,"1":0.1,"0":0.1}}', True),
        ("score", ("0", "1", "2"), '{"type":"score","score":1.700001,"probabilities":{"2":0.8,"1":0.1,"0":0.1}}', True),
        (
            "score",
            ("0", "1", "2"),
            '{"type":"score","score":1.7000011,"probabilities":{"2":0.8,"1":0.1,"0":0.1}}',
            False,
        ),
        ("score", ("0", "1", "2"), '{"type":"score","score":2.1}', False),
    ],
)
def test_answer_validation_exact_probability_boundaries(parser, kind, labels, raw, valid):
    fields = parser._answer_values(kind, labels, parser._load_payload(raw.encode()))
    assert (fields is not None) is valid
    if fields is not None and fields.get("probabilities") is not None:
        assert tuple(k for k, _ in fields["probabilities"]) == labels


def test_probabilities_missing_remain_unknown(parser):
    fields = parser._answer_values("score", ("0", "1"), parser._load_payload(b'{"type":"score","score":0.7}'))
    assert fields["probabilities"] is None
    assert fields["confidence"] is None


VECTORS = Path(__file__).resolve().parents[1] / "docs/测试/E07/20261208-04-parser"
OBSERVED = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
VALID = b"""{"model":"typesafe/jev-1.14","provider":"TypeSafe","answers":{
"m_score":{"type":"score","score":1.7,"probabilities":{"2":0.8,"1":0.1,"0":0.1}},
"a_choice":{"type":"choice","choice":"z_last","probabilities":{"a_first":0.2,"z_last":0.8}},
"z_check":{"type":"noul","noul":0.9}},
"usage":{"input_tokens":100,"output_tokens":0,"cost":0.10}}"""


@pytest.fixture
def contracts():
    # Real E05 implementation only. Missing dependency is an execution blocker,
    # never replaced with a local DTO or silently skipped integration test.
    return importlib.import_module("strata_memory.algorithms.decision_contracts")


@pytest.fixture
def request_dto(contracts):
    return contracts.parse_decision_request((VECTORS / "three-types.request.json").read_bytes())


def test_public_result_order_exact_cost_and_association(parser, contracts, request_dto):
    result = parser.parse_jev_response(request_dto, VALID, observed_at=OBSERVED)
    response, cost = result.response, result.cost_observation
    assert response.status == "ok" and response.reason is None
    assert tuple(a.id for a in response.answers) == ("z_check", "a_choice", "m_score")
    assert response.answers[2].score == Decimal("1.7")
    assert tuple(p.key for p in response.answers[1].probabilities) == ("z_last", "a_first")
    assert response.usage.cost == "0.10"
    assert cost.usage == response.usage and cost.raw_cost_lexeme == "0.10"
    assert cost.request_id == response.request_id == request_dto.request_id
    assert cost.reported_model == response.model.actual_model == "typesafe/jev-1.14"
    assert cost.origin == "untrusted_provider_claim" and cost.cost_state == "known"
    assert response.generated_at == OBSERVED
    assert response.model.model_revision is None
    assert response.model.calibration_revision is None
    contracts.validate_decision_response(request_dto, response, profile="strata.jev-profile/1")


ERROR_ORACLES = json.loads((VECTORS / "error-oracles.json").read_bytes())["cases"]


@pytest.mark.parametrize("case", ERROR_ORACLES, ids=lambda c: c["id"])
def test_frozen_error_precedence_and_independent_cost(parser, request_dto, case):
    obj = json.loads(VALID)
    for path, value in case.get("changes", {}).items():
        parts = path.split(".")
        target = obj
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    for key in case.get("remove", []):
        del obj[key]
    payload = case["raw"].encode() if "raw" in case else json.dumps(obj).encode()
    result = parser.parse_jev_response(request_dto, payload, observed_at=OBSERVED)
    assert result.response.status == "unavailable"
    assert result.response.reason == case["reason"]
    assert result.response.answers == ()
    assert result.cost_observation.cost_state == case["cost_state"]
    assert result.response.usage == result.cost_observation.usage
    if case["cost_state"] == "known":
        assert Decimal(result.cost_observation.usage.cost) == Decimal("0.10")


@pytest.mark.parametrize(
    "payload,reason",
    [
        (b"[]", "RESPONSE_INVALID"),
        (b'{"usage":{"cost":0.1},"answers":{},"answers":{}}', "RESPONSE_INVALID"),
        (b"!" * 262145, "RESPONSE_LIMIT"),
        (b"\xff", "RESPONSE_INVALID"),
    ],
)
def test_bad_envelope_cannot_salvage_partial_bill(parser, request_dto, payload, reason):
    result = parser.parse_jev_response(request_dto, payload, observed_at=OBSERVED)
    assert result.response.reason == reason
    assert result.response.answers == ()
    assert result.cost_observation.usage is None
    assert result.cost_observation.raw_cost_lexeme is None
    assert result.cost_observation.cost_state == "unknown"


def test_invalid_token_preserves_known_exact_cost_in_both_outputs(parser, request_dto):
    payload = VALID.replace(b'"input_tokens":100', b'"input_tokens":true')
    result = parser.parse_jev_response(request_dto, payload, observed_at=OBSERVED)
    assert result.response.reason == "USAGE_UNVERIFIED"
    assert result.response.usage.input_tokens is None
    assert result.response.usage.output_tokens == 0
    assert result.response.usage.cost == "0.10"
    assert result.cost_observation.cost_state == "known"
    assert result.cost_observation.raw_cost_lexeme == "0.10"


def test_low_decimal_context_cannot_change_probability_tolerance(parser, request_dto):
    from decimal import localcontext

    with localcontext() as ctx:
        ctx.prec = 2
        result = parser.parse_jev_response(request_dto, VALID, observed_at=OBSERVED)
    assert result.response.status == "ok"


def test_invalid_request_rejected_before_response_decode(parser, contracts, request_dto, monkeypatch):
    from dataclasses import replace

    invalid = replace(request_dto, state="x" * 8193)

    def forbidden(_):
        pytest.fail("response decoded before request validation")

    monkeypatch.setattr(parser, "_load_payload", forbidden)
    with pytest.raises(contracts.DecisionContractError):
        parser.parse_jev_response(invalid, VALID, observed_at=OBSERVED)


def test_pure_parser_never_reads_environment_or_network(parser, request_dto, monkeypatch):
    import os
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("pure parser attempted environment or network access")

    monkeypatch.setattr(os, "getenv", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    result = parser.parse_jev_response(request_dto, VALID, observed_at=OBSERVED)
    assert result.response.status == "ok"


def test_explicit_observation_time_required(parser, contracts, request_dto):
    with pytest.raises(contracts.DecisionContractError):
        parser.parse_jev_response(request_dto, VALID, observed_at=datetime(2026, 12, 8))


LEGACY = json.loads((VECTORS.parent / "fixtures/jev-cases.json").read_bytes())


@pytest.mark.parametrize("case", LEGACY["cases"], ids=lambda c: c["id"])
def test_existing_jev_oracles_without_rewriting_prior_batches(parser, contracts, case):
    public = json.loads((VECTORS / "three-types.request.json").read_bytes())
    public["state"] = LEGACY["request"]["state"]
    public["questions"] = []
    for qid, spec in LEGACY["request"]["questions"].items():
        question = dict(id=qid, **spec)
        if spec["type"] == "choice":
            question["criteria"] = [dict(label=k, description=v) for k, v in spec["criteria"].items()]
        public["questions"].append(question)
    request = contracts.parse_decision_request(public)
    wire = case["raw_response"].encode() if "raw_response" in case else json.dumps(case["response"]).encode()
    result = parser.parse_jev_response(request, wire, observed_at=OBSERVED)
    assert result.response.status == case["public_status"]
    # Original invalid JSON/duplicate-key cases keep RESPONSE_INVALID; valid
    # decoded answer errors map to DECISION_MISMATCH in the frozen contract.
    expected = case["public_reason"]
    if "raw_response" in case:
        expected = "RESPONSE_INVALID"
    assert result.response.reason == expected
    if case["id"] == "boolean_tokens":
        # Explicit E11-approved correction; original fixture stays unchanged.
        assert result.cost_observation.cost_state == "known"
        assert result.cost_observation.usage.input_tokens is None
        assert result.cost_observation.usage.cost is not None


class FakeTransport:
    """Test-local bytes/status/fault harness, not a production transport."""

    def __init__(self, payload=VALID, status=200, fault=None):
        self.payload, self.status, self.fault = payload, status, fault
        self.sent = []

    async def send(self, wire):
        self.sent.append(wire)
        if self.fault is not None:
            raise self.fault
        return self.status, self.payload


async def fake_roundtrip(contracts, parser, request, transport):
    # This orchestration is a declared test harness only. It does not prove
    # Router gates, real HTTP cancellation, retries, or billing settlement.
    wire = contracts.encode_jev_request(request)
    status, payload = await transport.send(wire)
    if status != 200:
        raise RuntimeError("TRANSPORT_UNAVAILABLE")
    return parser.parse_jev_response(request, payload, observed_at=OBSERVED)


def test_fake_roundtrip_consumes_canonical_bytes(parser, contracts, request_dto):
    transport = FakeTransport()
    result = asyncio.run(fake_roundtrip(contracts, parser, request_dto, transport))
    assert result.response.status == "ok"
    assert transport.sent == [(VECTORS / "three-types.wire.json").read_bytes()]


@pytest.mark.parametrize("status", [301, 400, 401, 403, 429, 500, 503])
def test_fake_fault_status_is_single_attempt(parser, contracts, request_dto, status):
    transport = FakeTransport(status=status)
    with pytest.raises(RuntimeError, match="^TRANSPORT_UNAVAILABLE$"):
        asyncio.run(fake_roundtrip(contracts, parser, request_dto, transport))
    assert len(transport.sent) == 1


@pytest.mark.parametrize("fault", [TimeoutError(), asyncio.CancelledError()])
def test_fake_cancellation_timeout_propagate_without_retry(parser, contracts, request_dto, fault):
    transport = FakeTransport(fault=fault)
    with pytest.raises(type(fault)):
        asyncio.run(fake_roundtrip(contracts, parser, request_dto, transport))
    assert len(transport.sent) == 1


def test_invalid_request_zero_fake_sends(parser, contracts, request_dto):
    from dataclasses import replace

    invalid = replace(request_dto, state="x" * 8193)
    transport = FakeTransport()
    with pytest.raises(contracts.DecisionContractError):
        asyncio.run(fake_roundtrip(contracts, parser, invalid, transport))
    assert transport.sent == []


def test_fake_oversize_reply_is_not_decoded(parser, contracts, request_dto, monkeypatch):
    transport = FakeTransport(payload=b"!" * 262145)

    def forbidden(*args, **kwargs):
        pytest.fail("oversize response reached JSON decode")

    # Shared encoder still uses dumps; only the response decoder is blocked.
    monkeypatch.setattr(parser.json, "loads", forbidden)
    result = asyncio.run(fake_roundtrip(contracts, parser, request_dto, transport))
    assert result.response.reason == "RESPONSE_LIMIT"
    assert result.cost_observation.cost_state == "unknown"
    assert len(transport.sent) == 1


@pytest.mark.parametrize(
    "lexeme,expected",
    [
        ("0", "0"),
        ("0.0000000001", "0.0000000001"),
        ("0.123456789012345678901234567890123456789", "0.123456789012345678901234567890123456789"),
        ("4.2e-6", "0.0000042"),
        ("1e999999999", None),
        ("-0", None),
    ],
)
def test_exact_cost_survives_invalid_answer(parser, request_dto, lexeme, expected):
    wire = VALID.replace(b'"noul":0.9', b'"noul":true').replace(b'"cost":0.10', b'"cost":' + lexeme.encode())
    result = parser.parse_jev_response(request_dto, wire, observed_at=OBSERVED)
    assert result.response.reason == "DECISION_MISMATCH"
    assert result.response.usage.cost == expected
    assert result.cost_observation.raw_cost_lexeme == (lexeme if expected is not None else None)
    assert result.cost_observation.cost_state == ("known" if expected is not None else "unknown")


def test_metadata_cannot_create_answers_or_leak_into_public_result(parser, request_dto):
    obj = json.loads(VALID)
    obj["metadata"] = {"secret": "synthetic-canary"}
    obj["answers"]["z_check"]["metadata"] = "synthetic-canary"
    result = parser.parse_jev_response(request_dto, json.dumps(obj).encode(), observed_at=OBSERVED)
    assert result.response.status == "ok"
    assert "synthetic-canary" not in repr(result)


def test_final_request_byte_cap_before_fake_send(parser, contracts):
    public = json.loads((VECTORS / "three-types.request.json").read_bytes())
    public["questions"] = [
        dict(
            id=f"q{i}",
            type="choice",
            instructions="x" * 1024,
            criteria=[dict(label=f"l{j}", description="x" * 1024) for j in range(32)],
        )
        for i in range(2)
    ]
    request = contracts.parse_decision_request(public)
    transport = FakeTransport()
    with pytest.raises(contracts.DecisionContractError) as exc:
        asyncio.run(fake_roundtrip(contracts, parser, request, transport))
    assert exc.value.code == "INPUT_LIMIT"
    assert transport.sent == []


def test_response_byte_limit_is_inclusive_with_valid_json(parser, request_dto):
    payload = VALID + b" " * (262144 - len(VALID))
    result = parser.parse_jev_response(request_dto, payload, observed_at=OBSERVED)
    assert result.response.status == "ok"
    limited = parser.parse_jev_response(request_dto, payload + b" ", observed_at=OBSERVED)
    assert limited.response.reason == "RESPONSE_LIMIT"
    assert limited.cost_observation.usage is None


def test_second_golden_unicode_vector_through_fake_transport(parser, contracts):
    request = contracts.parse_decision_request((VECTORS / "unicode-escapes.request.json").read_bytes())
    payload = (
        '{"model":"typesafe/jev-1.14","provider":"TypeSafe",'
        '"answers":{"z":{"type":"choice","choice":"后"}},'
        '"usage":{"input_tokens":1,"output_tokens":0,"cost":0}}'
    ).encode()
    transport = FakeTransport(payload=payload)
    result = asyncio.run(fake_roundtrip(contracts, parser, request, transport))
    assert result.response.answers[0].choice == "后"
    assert result.cost_observation.usage.cost == "0"
    assert transport.sent == [(VECTORS / "unicode-escapes.wire.json").read_bytes()]
