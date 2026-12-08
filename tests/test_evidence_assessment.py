"""Untrusted assertion consistency only; passing is never real authorization."""

import copy
import json
import unittest
from pathlib import Path
from types import MappingProxyType

from strata_memory.algorithms import evidence_assessment as a
from strata_memory.algorithms import evidence_binding as b
from strata_memory.algorithms import evidence_reference as r

ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "docs/设计/E05/evidence-matrix-03"
ORACLE = json.loads((VECTORS / "matrix-oracles.json").read_bytes())


class AssessmentTests(unittest.TestCase):
    def fixture(self, name):
        return copy.deepcopy(ORACLE["fixtures"][name])

    def reject(self, code, fn, field=None):
        with self.assertRaises(a.EvidenceAssessmentError) as cm:
            fn()
        self.assertEqual(cm.exception.code, code)
        if field:
            self.assertEqual(cm.exception.field, field)

    def test_all_94_frozen_oracles(self):
        self.assertEqual(len(ORACLE["cases"]), 94)
        for case in ORACLE["cases"]:
            with self.subTest(case=case["id"]):
                values = {"value": self.fixture(case["fixture"])}
                if "receipt_fixture" in case:
                    values["receipt"] = self.fixture(case["receipt_fixture"])
                for patch in case["patches"]:
                    node = values[patch["target"]]
                    for key in patch["path"][:-1]:
                        node = node[key]
                    node[patch["path"][-1]] = copy.deepcopy(patch["value"])
                kwargs = {}
                if "receipt" in values:
                    kwargs["receipt"] = a.parse_verification_receipt(values["receipt"])

                def run():
                    return getattr(a, case["entry"])(values["value"], **kwargs)

                expected = case["expected"]
                if expected["accepted"]:
                    run()
                else:
                    self.reject(expected["code"], run, expected["field"])

    def test_full_goldens_and_explicit_receipt(self):
        receipt = a.parse_verification_receipt(self.fixture("R-OK"))
        self.assertEqual(a.canonical_assessment_bytes(receipt), (VECTORS / "receipt.canonical.json").read_bytes())
        value = a.parse_eligibility(self.fixture("E-OK"), receipt=receipt)
        self.assertEqual(
            a.canonical_assessment_bytes(value, receipt=receipt), (VECTORS / "eligibility.canonical.json").read_bytes()
        )
        with self.assertRaises(TypeError):
            a.parse_eligibility(self.fixture("E-OK"))
        for missing in (None, {}, object()):
            self.reject(
                "RECEIPT_REQUIRED", lambda: a.parse_eligibility(self.fixture("E-OK"), receipt=missing), "receipt"
            )
        for fn in (a.validate_assessment_fields, a.canonical_assessment_bytes):
            self.reject("RECEIPT_REQUIRED", lambda: fn(value), "receipt")
        self.reject("INVALID_SHAPE", lambda: a.canonical_assessment_bytes(receipt, receipt=receipt))
        object.__setattr__(receipt, "reason", "DELETED")
        self.reject("MATRIX_MISMATCH", lambda: a.canonical_assessment_bytes(value, receipt=receipt))

    def test_binding_axes_recomputed_before_mismatch(self):
        original = b.parse_binding(self.fixture("R-OK")["binding"])
        paths = [
            ("authority", ("versions", "authority_id"), "88888888-8888-4888-8888-888888888888"),
            ("generation", ("versions", "activation_generation"), 99),
            ("claim", ("use", "claim_digest"), "a" * 64),
            ("purpose", ("use", "purpose_id"), "synthetic.changed/1"),
            ("deletion", ("versions", "deletion_epoch"), 99),
            ("time", ("use", "known_at", "value"), "2026-12-08T00:00:02.000000Z"),
        ]
        variants = []
        for name, path, new in paths:
            ctx = json.loads(b.canonical_binding_bytes(original.context))
            node = ctx["control_snapshot"]
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = new
            variants.append(
                (
                    name,
                    b.build_binding(
                        schema_version=2,
                        context=b.parse_evidence_context(ctx),
                        target=original.target,
                        content_sha256=original.content_sha256,
                        sources=original.sources,
                    ),
                )
            )
        source = json.loads(r.canonical_reference_bytes(original.sources[0]))
        source["approval_ref"] = "synthetic-other"
        variants.append(
            (
                "source",
                b.build_binding(
                    schema_version=2,
                    context=original.context,
                    target=original.target,
                    content_sha256=original.content_sha256,
                    sources=[r.parse_evidence_reference(source)],
                ),
            )
        )
        receipt = a.parse_verification_receipt(self.fixture("R-OK"))
        for name, changed in variants:
            with self.subTest(axis=name):
                b.validate_binding_fields(changed)
                data = self.fixture("E-OK")
                data["binding"] = json.loads(b.canonical_binding_bytes(changed))
                self.reject("BINDING_MISMATCH", lambda: a.parse_eligibility(data, receipt=receipt), "binding")
                data = self.fixture("R-OK")
                data["binding"] = json.loads(b.canonical_binding_bytes(changed))
                self.reject("BINDING_MISMATCH", lambda: a.parse_verification_receipt(data), "binding")

    def test_proxy_and_tamper_no_callbacks(self):
        calls = []

        class Evil(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("synthetic callback")

            items = keys = values = get = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(Evil())
        for fn in (a.parse_coverage, a.parse_verification_receipt):
            self.reject("INVALID_SHAPE", lambda: fn(proxy))
        receipt = a.parse_verification_receipt(self.fixture("R-OK"))
        self.reject("INVALID_SHAPE", lambda: a.parse_eligibility(proxy, receipt=receipt))
        self.reject("RECEIPT_REQUIRED", lambda: a.parse_eligibility(self.fixture("E-OK"), receipt=proxy))
        data = self.fixture("R-OK")
        data["coverage"]["binding"]["context"] = proxy
        self.reject("INVALID_SHAPE", lambda: a.parse_verification_receipt(data))
        object.__setattr__(receipt.coverage, "domain_revision", proxy)
        self.reject("INVALID_SHAPE", lambda: a.canonical_assessment_bytes(receipt))
        self.assertEqual(calls, [])
        receipt = a.parse_verification_receipt(self.fixture("R-OK"))
        object.__setattr__(receipt.binding.context.evidence_rules, "coverage_rule", "tampered")
        self.reject("DIGEST_MISMATCH", lambda: a.canonical_assessment_bytes(receipt))

    def test_limits_shape_and_order(self):
        for raw in ['{"x":1,"x":2}', "\ufeff{}", b"\xff", '{"x":NaN}']:
            self.reject("INVALID_SHAPE", lambda: a.parse_coverage(raw))
        self.reject("LIMIT_EXCEEDED", lambda: a.parse_coverage(b" " * 1048577))
        self.reject("LIMIT_EXCEEDED", lambda: a.parse_coverage("[" * 25 + "0" + "]" * 25))
        self.reject("LIMIT_EXCEEDED", lambda: a.parse_coverage({"unused": "é" * 524288}))
        cycle = {}
        cycle["x"] = cycle
        self.reject("INVALID_SHAPE", lambda: a.parse_coverage(cycle))
        self.reject("UNSUPPORTED_VERSION", lambda: a.canonical_assessment_bytes(object(), encoding="bad"), "encoding")
        data = self.fixture("R-OK")
        data["coverage"]["checked_at"] = "2026-12-08T00:00:05.000000Z"
        data["status"] = "denied"
        self.reject("TIME_MISMATCH", lambda: a.parse_verification_receipt(data), "time")
        for key in self.fixture("C-OK"):
            data = self.fixture("C-OK")
            del data[key]
            self.reject("INVALID_SHAPE", lambda: a.parse_coverage(data))
        raw = (VECTORS / "receipt.canonical.json").read_bytes()
        self.assertEqual(
            a.parse_verification_receipt(raw + b" " * (1048576 - len(raw))), a.parse_verification_receipt(raw)
        )

    def test_field_order_and_rebuilt_declared_rules(self):
        data = self.fixture("R-OK")
        data["schema_version"] = 3
        data["assessed_at"] = "not-a-time"
        self.reject("UNSUPPORTED_VERSION", lambda: a.parse_verification_receipt(data), "schema_version")
        data = self.fixture("R-OK")
        data["receipt_id"] = ""
        data["assessed_at"] = "not-a-time"
        self.reject("INVALID_IDENTIFIER", lambda: a.parse_verification_receipt(data), "receipt_id")
        receipt = a.parse_verification_receipt(self.fixture("R-OK"))
        object.__setattr__(receipt, "schema_version", 3)
        object.__setattr__(receipt.binding, "binding_sha256", "0" * 64)
        self.reject("UNSUPPORTED_VERSION", lambda: a.canonical_assessment_bytes(receipt), "schema_version")
        original = b.parse_binding(self.fixture("R-OK")["binding"])
        ctx = json.loads(b.canonical_binding_bytes(original.context))
        ctx["control_snapshot"]["versions"]["rules"]["verifier_rule"] = None
        changed = b.build_binding(
            schema_version=2,
            context=b.parse_evidence_context(ctx),
            target=original.target,
            content_sha256=original.content_sha256,
            sources=original.sources,
        )
        data = self.fixture("R-OK")
        data["binding"] = json.loads(b.canonical_binding_bytes(changed))
        data["coverage"]["binding"] = copy.deepcopy(data["binding"])
        self.reject("VERSION_UNAVAILABLE", lambda: a.parse_verification_receipt(data), "receipt")

    def test_direct_datetime_is_not_a_generic_string_coercion(self):
        from datetime import datetime, timezone

        data = self.fixture("C-OK")
        data["checked_at"] = datetime(2026, 12, 8, 0, 0, 3, tzinfo=timezone.utc)
        data["binding"]["sources"][0]["path"] = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.reject("INVALID_SHAPE", lambda: a.CoverageResultV2(**data))
        data = self.fixture("C-OK")
        self.reject("INVALID_TIME", lambda: a.CoverageResultV2(**data), "checked_at")

    def test_exact_dict_custom_keys_are_not_observed(self):
        calls = []

        class BadKey:
            def __hash__(self):
                return hash("sources")

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic key callback")

        class BadString(str):
            def __hash__(self):
                return hash("sources")

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic string callback")

        for key in (BadKey(), BadString("sources")):
            invalid = {key: None}
            calls.clear()
            self.reject("INVALID_SHAPE", lambda: a.parse_coverage(invalid), "record")
            data = self.fixture("R-OK")
            data["coverage"]["binding"]["context"]["control_snapshot"] = invalid
            self.reject("INVALID_SHAPE", lambda: a.parse_verification_receipt(data), "record")
            value = a.parse_verification_receipt(self.fixture("R-OK"))
            object.__setattr__(value.coverage, "domain_revision", invalid)
            self.reject("INVALID_SHAPE", lambda: a.validate_assessment_fields(value), "record")
            self.reject("INVALID_SHAPE", lambda: a.canonical_assessment_bytes(value), "record")
            self.assertEqual(calls, [])
