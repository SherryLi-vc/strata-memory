"""Synthetic structural checks only: no credentials or authorization proof."""

import importlib
import json
import unittest
from dataclasses import FrozenInstanceError


def scope():
    return dict(tenant_id="", user_id="u", binding_id="b", project_id="p", memory_space_id="m")


def temporal():
    return {name: {"start": {"kind": "unknown"}, "end": {"kind": "unbounded"}} for name in ("valid", "system")}


def candidate():
    return dict(proposal_id="proposal", kind="fact", content="synthetic", scope=scope(), temporal=temporal())


class ContractCase(unittest.TestCase):
    def setUp(self):
        try:
            self.c = importlib.import_module("strata_memory.algorithms.contracts")
        except ModuleNotFoundError:
            self.fail("approved contracts module is not implemented yet")

    def reject(self, payload, code=None):
        with self.assertRaises(self.c.ContractError) as caught:
            self.c.parse_candidate(payload)
        if code:
            self.assertEqual(caught.exception.code, code)
        self.assertNotIn("synthetic", str(caught.exception))


class CandidateTests(ContractCase):
    def test_candidate_is_not_approved(self):
        record = self.c.parse_candidate(candidate())
        self.assertEqual(
            (record.record_type, record.review_status, record.validity_status),
            ("candidate", "pending", "pending_validation"),
        )
        self.assertFalse(hasattr(record, "revision"))
        with self.assertRaises(FrozenInstanceError):
            record.content = "changed"
        self.c.validate_fields(record)

    def test_reject_authority_and_unknown_fields(self):
        for key, value in [
            ("review_status", "approved"),
            ("record_type", "fact"),
            ("revision", 1),
            ("verified_at", "2026-12-08T00:00:00Z"),
            ("kind", "invented"),
            ("retention_status", "pinned"),
        ]:
            with self.subTest(key=key):
                self.reject(dict(candidate(), **{key: value}))
        self.reject(dict(candidate(), subject={"key": "subject", "provenance": "verified"}))

    def test_deep_copy_and_evidence_not_trust(self):
        data = candidate()
        evidence = dict(repository_id="r", document_id="d", path="a.md", revision="sha", approval_ref="claim")
        data["provenance"] = dict(origin="document", evidence_refs=[evidence])
        record = self.c.parse_candidate(data)
        evidence["path"] = "changed"
        self.assertEqual(record.provenance.evidence_refs[0].path, "a.md")
        self.assertEqual(record.review_status, "pending")
        with self.assertRaises(FrozenInstanceError):
            record.provenance.evidence_refs[0].path = "changed"
        evidence["verified_at"] = "claimed"
        self.reject(data)

    def test_signal_numeric_and_unverified_calibration(self):
        data = candidate()
        signal = dict(
            purpose="relevance",
            value_kind="probability",
            value=0.5,
            identity=dict(gateway="g", requested_model="m"),
            generated_at="2026-12-08T00:00:00Z",
        )
        data["signals"] = [signal]
        record = self.c.parse_candidate(data)
        self.assertEqual(record.signals[0].calibration_status, "unverified")
        for value in (True, float("nan"), float("inf"), -0.1, 1.1):
            signal["value"] = value
            self.reject(data)
        signal.update(value_kind="score", value=1.84)
        self.assertEqual(self.c.parse_candidate(data).signals[0].value, 1.84)

    def test_json_duplicate_nonfinite_and_size(self):
        self.reject('{"proposal_id":"a","proposal_id":"b"}')
        self.reject('{"value":NaN}')
        self.reject(b"\xff")
        self.reject("x" * (1048576 + 1))
        self.reject(dict(candidate(), content="x" * 4001))
        self.reject(dict(candidate(), content="bad\x00value"))
        self.assertEqual(self.c.parse_candidate(json.dumps(candidate())).kind, "fact")

    def test_sequences_depth_cycles_and_limits(self):
        data = candidate()
        data["signals"] = (x for x in [])
        self.reject(data)
        data["signals"] = [None] * 65
        self.reject(data)
        deep = {}
        for _ in range(34):
            deep = {"nested": deep}
        self.reject(dict(candidate(), extra=deep))
        cycle = []
        cycle.append(cycle)
        self.reject(dict(candidate(), extra=cycle))

    def test_temporal_tags_and_order(self):
        for kind in ("unknown", "unbounded"):
            bound = self.c.TimeBound(kind)
            self.assertIsNone(bound.value)
            for value in ("", False, "2026-12-08T00:00:00Z"):
                with self.assertRaises(self.c.ContractError):
                    self.c.TimeBound(kind, value)
            for value in (None, ""):
                with self.assertRaises(self.c.ContractError):
                    self.c.TimeBound.from_mapping({"kind": kind, "value": value})
        start = self.c.TimeBound("instant", "2026-12-08T00:00:00Z")
        end = self.c.TimeBound("instant", "2026-12-08T01:00:00+00:00")
        self.c.Interval(start, end)
        for pair in ((start, start), (end, start)):
            with self.assertRaises(self.c.ContractError):
                self.c.Interval(*pair)
        for value in ("2026-12-08T00:00:00", "bad", "2026-12-08"):
            with self.assertRaises(self.c.ContractError):
                self.c.TimeBound("instant", value)
        self.c.Interval(self.c.TimeBound("unknown"), start)
        self.assertEqual(self.c.parse_candidate(candidate()).temporal.valid.start.kind, "unknown")

    def test_direct_construction_rejects_invalid_nested_values(self):
        with self.assertRaises(self.c.ContractError):
            self.c.Scope(**dict(scope(), user_id=True))
        with self.assertRaises(self.c.ContractError):
            self.c.CandidateRecord(**dict(candidate(), review_status="approved"))
        self.assertEqual(self.c.CandidateRecord(**candidate()).scope.user_id, "u")
        with self.assertRaises(self.c.ContractError):
            self.c.validate_fields(object())


if __name__ == "__main__":
    unittest.main()


class LegacyRelationTests(ContractCase):
    def row(self):
        from pathlib import Path

        return json.loads((Path(__file__).resolve().parents[1] / "docs/设计/E05/fixtures.json").read_text())[
            "schema5_row"
        ]

    def relation(self):
        return dict(
            relation_id="edge",
            source_id="a",
            target_id="b",
            type="supports",
            status="proposed",
            scope=scope(),
            provenance={"origin": "agent_proposal"},
            temporal=temporal(),
        )

    def endpoints(self):
        return [self.c.Endpoint("a", scope()), self.c.Endpoint("b", scope())]

    def test_legacy_lossless_and_no_invented_state(self):
        row = self.row()
        binding = dict(scope(), user_id="synthetic-user")
        row.update(
            layer="scratch", is_scratch=1, session_id="session", valid_from="same-second", valid_to="same-second"
        )
        result = self.c.project_schema5(row, binding, {"reason": None, "source": None})
        self.assertEqual(dict(result.legacy_fields), row)
        self.assertIsNone(result.review_status)
        self.assertIsNone(result.validity_status)
        self.assertIsNone(result.retention_status)
        self.assertIsNone(result.revision)
        self.assertEqual(result.layer, "scratch")
        self.assertIsNone(result.subject_key)
        self.assertIsNotNone(result.annotations)
        row["fact_claim"] = "changed"
        self.assertNotEqual(result.content, row["fact_claim"])
        with self.assertRaises(TypeError):
            result.legacy_fields["id"] = "changed"
        absent = self.c.project_schema5(self.row(), binding, None)
        self.assertIsNone(absent.annotations)
        self.c.validate_fields(result)

    def test_legacy_binding_and_invalid_rows(self):
        row = self.row()
        for binding, code in ((None, "LEGACY_UNBOUND"), (scope(), "SCOPE_MISMATCH")):
            with self.assertRaises(self.c.ContractError) as caught:
                self.c.project_schema5(row, binding, None)
            self.assertEqual(caught.exception.code, code)
        binding = dict(scope(), user_id="synthetic-user")
        for change in ({"memory_type": "unknown"}, {"usage_count": True}, {"confidence": float("nan")}, {"extra": 1}):
            with self.assertRaises(self.c.ContractError):
                self.c.project_schema5(dict(row, **change), binding, None)
        annotations = {"reason": "synthetic", "source": {"nested": ["source"]}}
        result = self.c.project_schema5(row, binding, annotations)
        annotations["source"]["nested"].append("changed")
        self.assertEqual(result.annotations["source"]["nested"], ("source",))

    def test_relation_structure_is_not_authorization(self):
        context = dict(synthetic_only=True, authorization_proven=False)
        rel = self.c.Relation(**self.relation())
        self.assertIsNone(self.c.validate_relations([rel], self.endpoints()))
        self.assertFalse(context["authorization_proven"])
        # All inputs are fabricable. Success must not produce an approval/receipt.
        payload = dict(candidate(), relations=[self.relation()])
        self.assertEqual(self.c.parse_candidate(payload).relations[0].status, "proposed")
        payload["relations"][0]["status"] = "verified"
        self.reject(payload)
        with self.assertRaises(self.c.ContractError):
            self.c.Relation(**dict(self.relation(), provenance=None))

    def test_relation_unavailable_uniform_across_scope_and_delete(self):
        rel = self.c.Relation(**self.relation())
        cases = [
            [],
            [self.c.Endpoint("a", scope())],
            [self.c.Endpoint("a", scope()), self.c.Endpoint("b", scope(), True)],
        ]
        for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id"):
            cases.append([self.c.Endpoint("a", scope()), self.c.Endpoint("b", dict(scope(), **{name: "other"}))])
        for endpoints in cases:
            with self.subTest(endpoints=endpoints):
                with self.assertRaises(self.c.ContractError) as caught:
                    self.c.validate_relations([rel], endpoints)
                self.assertEqual(str(caught.exception), "REFERENCE_UNAVAILABLE:record")

    def test_relation_duplicates_self_edges_and_limits(self):
        rel = self.c.Relation(**self.relation())
        for relations, endpoints in (
            ([rel, rel], self.endpoints()),
            ([rel] * 257, self.endpoints()),
            ([rel], self.endpoints() * 5001),
            ([rel], [self.c.Endpoint("a", scope()), self.c.Endpoint("a", scope())]),
        ):
            with self.assertRaises(self.c.ContractError):
                self.c.validate_relations(relations, endpoints)
        with self.assertRaises(self.c.ContractError):
            self.c.Relation(**dict(self.relation(), target_id="a"))
        with self.assertRaises(self.c.ContractError):
            self.c.validate_relations(iter([rel]), self.endpoints())

    def test_fake_version_change_only_controls_test_flow(self):
        def synthetic_delivery(before, after):
            return "structurally_ready" if before == after else "rejected"

        self.assertEqual(synthetic_delivery(3, 4), "rejected")
        self.assertEqual(synthetic_delivery(3, 3), "structurally_ready")
        self.assertFalse(hasattr(self.c, "FakeGuard"))
        self.assertFalse(hasattr(self.c, "VerificationReceipt"))


class ReviewRegressionTests(ContractCase):
    def test_tampered_legacy_derived_fields_rejected(self):
        from pathlib import Path

        row = json.loads((Path(__file__).resolve().parents[1] / "docs/设计/E05/fixtures.json").read_text())[
            "schema5_row"
        ]
        for name, value in [("review_status", "approved"), ("revision", 1), ("content", "forged"), ("kind", "fact")]:
            record = self.c.project_schema5(row, dict(scope(), user_id="synthetic-user"), None)
            object.__setattr__(record, name, value)
            with self.assertRaises(self.c.ContractError):
                self.c.validate_fields(record)

    def test_existing_dto_does_not_retain_mutable_alias(self):
        refs = []
        provenance = self.c.Provenance()
        object.__setattr__(provenance, "evidence_refs", refs)
        record = self.c.CandidateRecord(**dict(candidate(), provenance=provenance))
        refs.append("invalid")
        self.assertEqual(record.provenance.evidence_refs, ())

    def test_mapping_limit_counts_json_escapes(self):
        from pathlib import Path

        row = json.loads((Path(__file__).resolve().parents[1] / "docs/设计/E05/fixtures.json").read_text())[
            "schema5_row"
        ]
        row["detail"] = chr(92) * 600000
        with self.assertRaises(self.c.ContractError) as caught:
            self.c.project_schema5(row, dict(scope(), user_id="synthetic-user"), None)
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")

    def test_limit_checked_before_visiting_sequence_items(self):
        for field, count in [("signals", 65), ("relations", 257)]:
            with self.assertRaises(self.c.ContractError) as caught:
                self.c.parse_candidate(dict(candidate(), **{field: [object()] * count}))
            self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")
        with self.assertRaises(self.c.ContractError) as caught:
            self.c.Provenance(evidence_refs=[object()] * 65)
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")


class RelationPreflightRegressionTests(ContractCase):
    def test_nested_relation_limit_precedes_copy(self):
        relation = dict(relation_id="r", source_id="a", target_id="b", type="supports",
                        status="proposed", scope=scope(), temporal=temporal(),
                        provenance={"origin": "document", "evidence_refs": [object()] * 65})
        with self.assertRaises(self.c.ContractError) as caught:
            self.c.validate_relations([relation], [])
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")
