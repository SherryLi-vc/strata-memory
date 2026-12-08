"""Pure frozen Decision contract tests; synthetic data, no transport or ledger."""

import importlib
import json
import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

VECTORS = Path(__file__).resolve().parents[1] / "docs/设计/E05/decision-profile-01"


class DecisionCase(unittest.TestCase):
    def setUp(self):
        try:
            self.c = importlib.import_module("strata_memory.algorithms.decision_contracts")
        except ModuleNotFoundError:
            self.fail("Decision contract implementation does not exist yet")

    def request(self):
        return self.c.parse_decision_request((VECTORS / "three-types.request.json").read_bytes())


class DecisionTests(DecisionCase):
    def test_proxy_input_boundary(self):
        c = self.c
        calls = []

        class CallbackDict(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("synthetic proxy callback must not run")

            items = keys = values = get = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(CallbackDict())

        def reject(operation):
            with self.assertRaises(c.DecisionContractError) as cm:
                operation()
            self.assertEqual((cm.exception.code, cm.exception.field), ("INPUT_INVALID", "record"))

        req = self.request()
        for cls in c._TYPES:
            if cls is c.DecisionResponse:
                reject(lambda: cls.from_mapping(proxy, request=req, profile="generic"))
            else:
                reject(lambda: cls.from_mapping(proxy))
        reject(
            lambda: c.RequestedModel.from_mapping(
                MappingProxyType({"gateway": "local", "requested_model": "synthetic"})
            )
        )
        reject(lambda: c.parse_decision_request(proxy))
        reject(lambda: c.RequestedModel(proxy, "synthetic"))
        for field in ("model", "scope"):
            data = json.loads((VECTORS / "three-types.request.json").read_bytes())
            data[field] = proxy
            reject(lambda: c.parse_decision_request(data))
        data = json.loads((VECTORS / "three-types.request.json").read_bytes())
        data["questions"][0] = proxy
        reject(lambda: c.parse_decision_request(data))
        data = json.loads((VECTORS / "three-types.request.json").read_bytes())
        data["questions"][1]["criteria"][0] = proxy
        reject(lambda: c.parse_decision_request(data))
        reject(lambda: c.ChoiceAnswer("q", "choice", "x", None, (proxy,)))
        object.__setattr__(req, "model", proxy)
        reject(lambda: c.encode_jev_request(req))
        reject(lambda: c.validate_jev_request(req))
        self.assertEqual(calls, [])

    def test_golden_bytes(self):
        for name in ("three-types", "unicode-escapes"):
            req = self.c.parse_decision_request((VECTORS / f"{name}.request.json").read_bytes())
            self.assertEqual(self.c.encode_jev_request(req), (VECTORS / f"{name}.wire.json").read_bytes())

    def test_strict_required_null_unknown_and_immutable(self):
        payload = json.loads((VECTORS / "three-types.request.json").read_bytes())
        req = self.c.parse_decision_request(payload)
        payload["questions"][1]["criteria"][0]["label"] = "mutated"
        self.assertEqual(req.questions[1].criteria[0].label, "z_last")
        with self.assertRaises(FrozenInstanceError):
            req.state = "changed"
        for field in ("reservation_id", "authz_snapshot_ref", "purpose"):
            bad = dict(payload)
            del bad[field]
            with self.assertRaises(self.c.DecisionContractError):
                self.c.parse_decision_request(bad)
        with self.assertRaises(self.c.DecisionContractError):
            self.c.parse_decision_request(dict(payload, authorized=True))

    def test_profile_limits_and_non_ascii_ids(self):
        payload = json.loads((VECTORS / "three-types.request.json").read_bytes())
        payload["state"] = "x" * 8193
        generic = self.c.parse_decision_request(payload)
        with self.assertRaises(self.c.DecisionContractError):
            self.c.encode_jev_request(generic)
        payload["state"] = "x"
        payload["questions"][0]["id"] = "中文"
        with self.assertRaises(self.c.DecisionContractError):
            self.c.validate_jev_request(self.c.parse_decision_request(payload))

    def test_number_cost_and_tokens(self):
        for bad in (True, 0.5, "0.5", Decimal("NaN"), Decimal("1e999999")):
            with self.assertRaises(self.c.DecisionContractError):
                self.c.NoulAnswer("q", "noul", bad, None)
        self.assertEqual(self.c.NoulAnswer("q", "noul", Decimal("0.5"), None).noul, Decimal("0.5"))
        for cost in (1, True, "-0", "1e-3", " 0", "NaN"):
            with self.assertRaises(self.c.DecisionContractError):
                self.c.Usage(1, 0, cost)
        self.c.Usage(None, None, "0.00000000000000000000000000000000001")
        for tokens in (True, -1, 1.0, 2**63):
            with self.assertRaises(self.c.DecisionContractError):
                self.c.Usage(tokens, 0, "0")

    def test_raw_json_boundaries(self):
        for value in (
            b"\xff",
            b"\xef\xbb\xbf{}",
            '{"x":1,"x":2}',
            '{"x":NaN}',
            "[" * 18 + "0" + "]" * 18,
            "x" * 1048577,
        ):
            with self.assertRaises(self.c.DecisionContractError):
                self.c.parse_decision_request(value)


class ResponseTests(DecisionCase):
    def response(self, *, profile="generic", **changes):
        c = self.c
        req = self.request()
        answers = (
            c.NoulAnswer("z_check", "noul", Decimal("0.8"), None),
            c.ChoiceAnswer(
                "a_choice",
                "choice",
                "z_last",
                None,
                (c.Probability("z_last", Decimal("0.6")), c.Probability("a_first", Decimal("0.4"))),
            ),
            c.ScoreAnswer(
                "m_score",
                "score",
                Decimal("1.7"),
                None,
                tuple(c.Probability(str(i), Decimal(v)) for i, v in enumerate(("0.1", "0.1", "0.8"))),
            ),
        )
        fields = dict(
            contract_version="strata.decision/1",
            request_id=req.request_id,
            status="ok",
            reason=None,
            answers=answers,
            model=c.ModelIdentity("openrouter", "typesafe/jev-1.14", None, None, None, None),
            usage=None,
            generated_at="2026-12-08T00:00:00Z",
        )
        fields.update(changes)
        return c.DecisionResponse(**fields, request=req, profile=profile)

    def test_response_proxy_revalidation(self):
        calls = []

        class CallbackDict(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("synthetic proxy callback must not run")

            items = keys = values = get = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(CallbackDict())

        def reject(operation):
            with self.assertRaises(self.c.DecisionContractError) as cm:
                operation()
            self.assertEqual((cm.exception.code, cm.exception.field), ("INPUT_INVALID", "record"))

        reject(lambda: self.response(model=proxy))
        reject(lambda: self.response(answers=(proxy,)))
        reject(lambda: self.response(usage=proxy))
        for field in ("model", "answers", "usage", "_bound_request"):
            response = self.response()
            object.__setattr__(response, field, (proxy,) if field == "answers" else proxy)
            reject(lambda: self.c.validate_decision_response(self.request(), response, profile="generic"))
        self.assertEqual(calls, [])

    def test_generic_unknown_vs_paid_profile(self):
        r = self.response()
        self.assertIsNone(r.model.provider)
        with self.assertRaises(self.c.DecisionContractError) as caught:
            self.c.validate_decision_response(self.request(), r, profile=self.c.PROFILE)
        self.assertEqual(caught.exception.code, "VERSION_UNVERIFIED")
        model = self.c.ModelIdentity("openrouter", self.c.MODEL, self.c.MODEL, "synthetic-provider", None, None)
        with self.assertRaises(self.c.DecisionContractError) as caught:
            self.response(profile=self.c.PROFILE, model=model)
        self.assertEqual(caught.exception.code, "USAGE_UNVERIFIED")
        r = self.response(profile=self.c.PROFILE, model=model, usage=self.c.Usage(1, 0, "0"))
        self.c.validate_decision_response(self.request(), r, profile=self.c.PROFILE)

    def test_response_request_and_answer_association(self):
        for changes in (
            {"request_id": "other"},
            {"answers": ()},
            {"answers": tuple(reversed(self.response().answers))},
            {"status": "unavailable", "reason": self.c.DecisionReason.ANSWER_REFUSED},
        ):
            with self.assertRaises(self.c.DecisionContractError):
                self.response(**changes)
        r = self.response(status="unavailable", reason="ANSWER_REFUSED", answers=())
        self.assertEqual(r.reason, self.c.DecisionReason.ANSWER_REFUSED)
        with self.assertRaises(TypeError):
            self.c.DecisionResponse(
                contract_version="strata.decision/1",
                request_id="r",
                status="ok",
                reason=None,
                answers=(),
                model=r.model,
                usage=None,
                generated_at=r.generated_at,
            )

    def test_exact_distribution_tolerance_and_choice_maximum(self):
        original = self.response()
        for score, allowed in (("1.700001", True), ("1.7000010000000000001", False), ("2.1", False)):
            answers = list(original.answers)
            answers[2] = self.c.ScoreAnswer("m_score", "score", Decimal(score), None, answers[2].probabilities)
            if allowed:
                self.response(answers=answers)
            else:
                with self.assertRaises(self.c.DecisionContractError):
                    self.response(answers=answers)
        answers = list(original.answers)
        answers[1] = self.c.ChoiceAnswer("a_choice", "choice", "a_first", None, answers[1].probabilities)
        with self.assertRaises(self.c.DecisionContractError):
            self.response(answers=answers)

    def test_cost_observation_independent_on_failure_and_exact_binding(self):
        usage = self.c.Usage(None, 0, "0.0000042")
        response = self.response(status="unavailable", reason="USAGE_UNVERIFIED", answers=(), usage=usage)
        obs = self.c.CostObservation(response.request_id, None, usage, "4.2e-6", "known", "untrusted_provider_claim")
        result = self.c.DecisionParseResult(response, obs)
        self.assertEqual(result.response.usage.cost, "0.0000042")
        for changes in (
            {"raw_cost_lexeme": "4.3e-6"},
            {"raw_cost_lexeme": None},
            {"cost_state": "unknown"},
            {"origin": "verified_receipt"},
        ):
            fields = dict(
                request_id=response.request_id,
                reported_model=None,
                usage=usage,
                raw_cost_lexeme="4.2e-6",
                cost_state="known",
                origin="untrusted_provider_claim",
            )
            fields.update(changes)
            with self.assertRaises(self.c.DecisionContractError):
                self.c.CostObservation(**fields)
        other = self.c.CostObservation("other", None, usage, "4.2e-6", "known", "untrusted_provider_claim")
        with self.assertRaises(self.c.DecisionContractError):
            self.c.DecisionParseResult(response, other)
        zero = self.c.CostObservation(
            response.request_id, None, self.c.Usage(None, None, "0"), "0", "known", "untrusted_provider_claim"
        )
        with self.assertRaises(self.c.DecisionContractError):
            self.c.DecisionParseResult(response, zero)

    def test_huge_cost_exponent_controlled_rejection(self):
        for raw in ("1e" + "9" * 120, "0e" + "9" * 120, "-0", '"0"'):
            with self.assertRaises(self.c.DecisionContractError):
                self.c.CostObservation(
                    "r", None, self.c.Usage(None, None, "0"), raw, "known", "untrusted_provider_claim"
                )

    def test_existing_dto_alias_rebuilt_and_tamper_rejected(self):
        original = self.response()
        values = list(original.answers)
        object.__setattr__(original, "answers", values)
        rebuilt = self.c.DecisionResponse.from_mapping(
            {
                f: getattr(original, f)
                for f in (
                    "contract_version",
                    "request_id",
                    "status",
                    "reason",
                    "answers",
                    "model",
                    "usage",
                    "generated_at",
                )
            },
            request=self.request(),
            profile="generic",
        )
        values.clear()
        self.assertEqual(len(rebuilt.answers), 3)
        with self.assertRaises(self.c.DecisionContractError):
            self.c.validate_decision_response(self.request(), original, profile="generic")

    def test_final_wire_bytes_limit_not_character_limit(self):
        payload = json.loads((VECTORS / "unicode-escapes.request.json").read_bytes())
        payload["questions"] = [
            dict(id=f"q{i}", type="score", instructions="I", criteria=["甲" * 1024, "乙" * 1024]) for i in range(11)
        ]
        request = self.c.parse_decision_request(payload)
        with self.assertRaises(self.c.DecisionContractError) as caught:
            self.c.encode_jev_request(request)
        self.assertEqual(caught.exception.code, "INPUT_LIMIT")

    def test_shape_errors_are_bounded_and_no_unhashable_tag_escape(self):
        payload = json.loads((VECTORS / "three-types.request.json").read_bytes())
        payload["questions"][0]["type"] = {"private-secret": "x"}
        with self.assertRaises(self.c.DecisionContractError) as caught:
            self.c.parse_decision_request(payload)
        self.assertNotIn("private-secret", str(caught.exception))


class DecisionKeyBoundaryTests(DecisionCase):
    def test_custom_keys_preflight_and_revalidation(self):
        from dataclasses import fields

        calls = []

        class BadKey:
            def __init__(self, name):
                self.name = name

            def __hash__(self):
                calls.append("hash")
                return hash(self.name)

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic key callback")

        class BadString(str):
            def __hash__(self):
                calls.append("hash")
                return hash(str(self))

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic string callback")

        def reject(fn):
            with self.assertRaises(self.c.DecisionContractError) as cm:
                fn()
            self.assertEqual((cm.exception.code, cm.exception.field), ("INPUT_INVALID", "record"))

        for kind in (BadKey, BadString):
            for name in ("questions", "answers", "type"):
                bad = {kind(name): None}
                calls.clear()
                reject(lambda: self.c.RequestedModel.from_mapping(bad))
                payload = json.loads((VECTORS / "three-types.request.json").read_bytes())
                payload["questions"][0] = bad
                reject(lambda: self.c.parse_decision_request(payload))
                req = self.request()
                args = {f.name: getattr(req, f.name) for f in fields(req)}
                args["questions"] = (bad,)
                reject(lambda: self.c.DecisionRequest(**args))
                object.__setattr__(req, "questions", (bad,))
                reject(lambda: self.c.validate_jev_request(req))
                reject(lambda: self.c.encode_jev_request(req))
                self.assertEqual(calls, [])
        # Preserve known sequence-limit priority over invalid member values.
        payload = json.loads((VECTORS / "three-types.request.json").read_bytes())
        payload["questions"] = [object()] * 33
        with self.assertRaises(self.c.DecisionContractError) as cm:
            self.c.parse_decision_request(payload)
        self.assertEqual(cm.exception.code, "INPUT_LIMIT")

    def test_answer_key_boundary(self):
        calls = []

        class BadKey:
            def __hash__(self):
                return hash("answers")

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic key callback")

        bad = {BadKey(): None}
        calls.clear()
        req = self.request()
        data = dict(
            contract_version="strata.decision/1",
            request_id=req.request_id,
            status="ok",
            reason=None,
            answers=(bad,),
            model=self.c.ModelIdentity("openrouter", self.c.MODEL, None, None, None, None),
            usage=None,
            generated_at="2026-12-08T00:00:00Z",
        )
        with self.assertRaises(self.c.DecisionContractError) as cm:
            self.c.DecisionResponse(**data, request=req, profile="generic")
        self.assertEqual((cm.exception.code, cm.exception.field), ("INPUT_INVALID", "record"))
        self.assertEqual(calls, [])
