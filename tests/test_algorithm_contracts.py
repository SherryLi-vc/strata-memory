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
        relation = dict(
            relation_id="r",
            source_id="a",
            target_id="b",
            type="supports",
            status="proposed",
            scope=scope(),
            temporal=temporal(),
            provenance={"origin": "document", "evidence_refs": [object()] * 65},
        )
        with self.assertRaises(self.c.ContractError) as caught:
            self.c.validate_relations([relation], [])
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")


def test_mir_candidate_roundtrip_preserves_signals_time_and_utf8():
    c = importlib.import_module("strata_memory.algorithms.contracts")
    data = candidate()
    data.update(
        content="Synthetic 记忆 🌊",
        temporal={
            "valid": {"start": {"kind": "unknown"}, "end": {"kind": "unbounded"}},
            "system": {
                "start": {"kind": "instant", "value": "2026-12-08T01:02:03.123456+01:00"},
                "end": {"kind": "instant", "value": "2026-12-09T00:02:03.123456Z"},
            },
        },
        signals=[
            dict(
                purpose="relevance",
                value=0.5,
                value_kind="probability",
                identity=dict(gateway="synthetic", requested_model="model"),
                generated_at="2026-12-08T00:00:00.654321Z",
            )
        ],
    )
    record = c.parse_candidate(data)
    wire = c.dump_mir(record)
    assert type(wire) is bytes
    assert wire == c.dump_mir(record)
    assert not wire.startswith(b"\xef\xbb\xbf")
    assert "Synthetic 记忆 🌊" in wire.decode("utf-8")
    envelope = json.loads(wire)
    assert set(envelope) == {"version", "type", "payload"}
    assert envelope["version"] == "strata.mir/1"
    assert envelope["type"] == "candidate"
    payload = envelope["payload"]
    assert payload["contract_version"] == "MIR-v1-proposed"
    assert payload["temporal"]["valid"]["start"] == {"kind": "unknown"}
    assert payload["temporal"]["valid"]["end"] == {"kind": "unbounded"}
    assert payload["temporal"]["system"]["start"]["value"] == "2026-12-08T00:02:03.123456Z"
    assert payload["signals"][0]["generated_at"] == "2026-12-08T00:00:00.654321Z"
    assert "calibration_status" not in payload["signals"][0]
    restored = c.load_mir(wire, expected_scope=c.Scope(**scope()))
    assert type(restored) is c.CandidateRecord
    assert restored == record
    assert restored.review_status == "pending"
    assert c.dump_mir(restored) == wire


def test_mir_legacy_roundtrip_preserves_schema5_annotations_and_scope():
    from pathlib import Path

    c = importlib.import_module("strata_memory.algorithms.contracts")
    row = json.loads((Path(__file__).resolve().parents[1] / "docs/设计/E05/fixtures.json").read_text())["schema5_row"]
    binding = dict(scope(), user_id="synthetic-user", module_id="synthetic-module")
    annotations = {"reason": "Synthetic 注記", "source": {"nested": ["雪", 1, None, True]}}
    record = c.project_schema5(row, binding, annotations)
    wire = c.dump_mir(record)
    envelope = json.loads(wire)
    assert envelope["type"] == "legacy"
    assert set(envelope["payload"]) == {"legacy_fields", "scope", "annotations"}
    assert "memory_id" not in envelope["payload"]
    assert "Synthetic 注記" in wire.decode("utf-8")
    restored = c.load_mir(wire, expected_scope=c.Scope(**binding))
    assert type(restored) is c.LegacyProjection
    assert restored == record
    assert restored.legacy_fields == record.legacy_fields
    assert restored.annotations["source"]["nested"] == ("雪", 1, None, True)
    assert restored.scope.module_id == "synthetic-module"
    assert c.dump_mir(restored) == wire
    absent = c.project_schema5(row, binding, None)
    assert c.load_mir(c.dump_mir(absent), expected_scope=c.Scope(**binding)).annotations is None


def test_mir_load_rejects_malformed_duplicate_nonfinite_and_bad_envelopes():
    c = importlib.import_module("strata_memory.algorithms.contracts")
    valid = c.dump_mir(c.parse_candidate(candidate()))
    envelope = json.loads(valid)
    changed = []
    for key, value in (("version", "strata.mir/2"), ("type", "fact")):
        item = dict(envelope)
        item[key] = value
        changed.append(json.dumps(item).encode("utf-8"))
    changed.append(json.dumps(dict(envelope, extra=True)).encode("utf-8"))
    changed.append(json.dumps({"version": "strata.mir/1", "type": "candidate"}).encode("utf-8"))
    duplicate = (
        valid.decode("utf-8").replace('"kind":"unknown"', '"kind":"unknown","kind":"unbounded"', 1).encode("utf-8")
    )
    nonfinite = b'{"version":"strata.mir/1","type":"candidate","payload":{"contract_version":1e999}}'
    invalid = [
        b"\xff",
        b"\xef\xbb\xbf" + valid,
        valid[:-1],
        duplicate,
        nonfinite,
        b'{"version":"strata.mir/1","type":"candidate","payload":NaN}',
        *changed,
    ]
    for item in invalid:
        with unittest.TestCase().assertRaises(c.ContractError) as caught:
            c.load_mir(item, expected_scope=c.Scope(**scope()))
        assert "synthetic" not in str(caught.exception)
        assert "proposal" not in str(caught.exception)
    for item in (valid.decode("utf-8"), bytearray(valid), memoryview(valid)):
        with unittest.TestCase().assertRaises(c.ContractError):
            c.load_mir(item, expected_scope=c.Scope(**scope()))


def test_mir_candidate_requires_explicit_version_and_rejects_authority_or_derived_fields():
    c = importlib.import_module("strata_memory.algorithms.contracts")
    payload = json.loads(c.dump_mir(c.parse_candidate(candidate())))["payload"]

    def encode(value):
        return json.dumps(
            {"version": "strata.mir/1", "type": "candidate", "payload": value},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

    missing = dict(payload)
    del missing["contract_version"]
    approved = dict(payload, review_status="approved")
    derived = dict(payload, revision=1)
    verified = dict(payload, subject={"key": None, "provenance": "verified"})
    for item in (missing, approved, derived, verified):
        with unittest.TestCase().assertRaises(c.ContractError):
            c.load_mir(encode(item), expected_scope=c.Scope(**scope()))


def test_mir_scope_mismatch_checks_every_dimension_and_expected_scope_type():
    c = importlib.import_module("strata_memory.algorithms.contracts")
    wire = c.dump_mir(c.parse_candidate(candidate()))
    for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id"):
        other = dict(scope(), **{name: "other"})
        with unittest.TestCase().assertRaises(c.ContractError) as caught:
            c.load_mir(wire, expected_scope=c.Scope(**other))
        assert caught.exception.code == "SCOPE_MISMATCH"
    with unittest.TestCase().assertRaises(c.ContractError):
        c.load_mir(wire, expected_scope=scope())


def test_mir_export_rejects_projection_drift_approval_and_size_overflow():
    from pathlib import Path

    c = importlib.import_module("strata_memory.algorithms.contracts")
    candidate_record = c.parse_candidate(candidate())
    object.__setattr__(candidate_record, "review_status", "approved")
    with unittest.TestCase().assertRaises(c.ContractError):
        c.dump_mir(candidate_record)
    row = json.loads((Path(__file__).resolve().parents[1] / "docs/设计/E05/fixtures.json").read_text())["schema5_row"]
    legacy = c.project_schema5(row, dict(scope(), user_id="synthetic-user"), None)
    object.__setattr__(legacy, "content", "forged")
    with unittest.TestCase().assertRaises(c.ContractError):
        c.dump_mir(legacy)
    with unittest.TestCase().assertRaises(c.ContractError):
        c.dump_mir(candidate())
    with unittest.TestCase().assertRaises(c.ContractError) as caught:
        c.load_mir(b" " * (c.MAX_BYTES + 1), expected_scope=c.Scope(**scope()))
    assert caught.exception.code == "LIMIT_EXCEEDED"
