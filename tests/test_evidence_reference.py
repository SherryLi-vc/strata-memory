import hashlib
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from strata_memory.algorithms import evidence_reference as e

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "docs/设计/E05/evidence-reference-01/golden.json").read_text())


def reference(**changes):
    value = dict(GOLDEN["vectors"][0]["input"])
    value.update(changes)
    return e.parse_evidence_reference(value)


class ReferenceTests(unittest.TestCase):
    def error(self, code, call):
        with self.assertRaises(e.EvidenceReferenceError) as cm:
            call()
        self.assertEqual(cm.exception.code, code)
        self.assertNotIn("SECRET", str(cm.exception))

    def test_golden(self):
        classes = [e.EvidenceReference, None, e.RevisionSlot, e.QueryTime, e.ValidUntil, e.ValidUntil, e.QueryTime]
        for vector, cls in zip(GOLDEN["vectors"], classes):
            with self.subTest(vector=vector["id"]):
                if cls:
                    result = e.canonical_reference_bytes(cls.from_mapping(vector["input"]))
                else:
                    result = e.canonical_reference_set_bytes([e.parse_evidence_reference(x) for x in vector["input"]])
                self.assertEqual(result, bytes.fromhex(vector["expected_hex"]))
                self.assertEqual(result.decode(), vector["expected_utf8"])
                self.assertEqual(len(result), vector["byte_length"])
                self.assertEqual(hashlib.sha256(result).hexdigest(), vector["sha256"])

    def test_frames(self):
        old = json.loads((ROOT / "docs/设计/E05/evidence-contract-01/digest-vectors.json").read_text())
        funcs = [e.content_digest, e.question_digest, e.evidence_set_digest]
        for v, fn in zip(old["vectors"], funcs):
            arg = [] if v["tag"] == "evidence-set" else bytes.fromhex(v["part_hex"]).decode()
            self.assertEqual(fn(arg), v["sha256"])
        self.assertNotEqual(e.content_digest(""), e.question_digest(""))
        self.assertNotEqual(e.content_digest("é"), e.content_digest("e\u0301"))

    def test_required_and_tags(self):
        data = dict(GOLDEN["vectors"][0]["input"])
        for key in data:
            bad = data.copy()
            del bad[key]
            self.error("INVALID_SHAPE", lambda: e.parse_evidence_reference(bad))
        self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping({"state": "missing", "value": None}))
        self.error("INVALID_REVISION", lambda: e.RevisionSlot("missing", False))
        self.error("INVALID_REVISION", lambda: e.TargetRef("canonical", "x", e.RevisionSlot("missing")))
        self.assertEqual(e.TargetRef("proposal", "x", {"state": "missing"}).revision.state, "missing")
        self.error("INVALID_TIME", lambda: e.QueryTime("unknown"))
        self.assertNotEqual(e.ValidUntil("unknown"), e.ValidUntil("unbounded"))
        for cls, tag in [(e.QueryTime, "not_applicable"), (e.ValidUntil, "unknown")]:
            self.error("INVALID_TIME", lambda: cls(tag, False))
            self.error("INVALID_SHAPE", lambda: cls.from_mapping({"kind": tag, "value": None}))

    def test_identifier_path_oid(self):
        for c in ["\0", "\n", "\x7f", "\x85"]:
            self.error("INVALID_IDENTIFIER", lambda: reference(repository_id="SECRET" + c))
            self.error("INVALID_PATH", lambda: reference(path="x" + c))
        self.assertEqual(reference(repository_id="x\u200d").repository_id, "x\u200d")
        for path in ["/a", "a//b", "./a", "a/..", "a/", "C:a", "a\\b", ""]:
            self.error("INVALID_PATH", lambda: reference(path=path))
        self.assertEqual(reference(path=" a / b ").path, " a / b ")
        for oid in ["a" * 39, "A" * 40, "main", "a" * 64]:
            self.error("INVALID_COMMIT", lambda: reference(commit=oid))
        self.assertEqual(reference(commit_algorithm="sha256", commit="a" * 64).commit_algorithm, "sha256")
        self.error("INVALID_DIGEST", lambda: reference(section_sha256="A" * 64))

    def test_revision_section(self):
        for v in [True, 0, -1, 2**63, "1", 1.0]:
            self.error("INVALID_REVISION", lambda: e.RevisionSlot("known", v))
        self.assertEqual(e.RevisionSlot("known", 2**63 - 1).value, 2**63 - 1)
        self.error("INVALID_SHAPE", lambda: e.LineSection("line_range", 2, 1, "b" * 64))

    def test_time(self):
        instant = datetime(1, 1, 1, microsecond=1, tzinfo=timezone.utc)
        self.assertEqual(
            e.QueryTime.from_mapping({"kind": "instant", "value": "0001-01-01T00:00:00.000001Z"}).value, instant
        )
        self.assertIn(b"0001-01-01", e.canonical_reference_bytes(e.QueryTime("instant", instant)))
        for value in [
            datetime(2026, 1, 1),
            datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1))),
            "2026-01-01",
        ]:
            self.error("INVALID_TIME", lambda: e.QueryTime("instant", value))
        for value in [
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00.000000+00:00",
            "2026-02-30T00:00:00.000000Z",
            "2026-01-01T00:00:60.000000Z",
        ]:
            self.error("INVALID_TIME", lambda: e.QueryTime.from_mapping({"kind": "instant", "value": value}))

    def test_alias_revalidation(self):
        section = dict(GOLDEN["vectors"][0]["input"]["section"])
        ref = reference(section=section)
        section["start_line"] = 99
        self.assertEqual(ref.section.start_line, 1)
        copied = replace(ref)
        self.assertIsNot(copied.section, ref.section)
        object.__setattr__(ref.section, "end_line", 0)
        self.error("INVALID_REVISION", lambda: e.canonical_reference_bytes(ref))
        self.error("INVALID_REVISION", lambda: e.canonical_reference_set_bytes([ref]))
        self.error("INVALID_REVISION", lambda: e.validate_reference_fields(ref))

    def test_collection(self):
        a, b = reference(path="a"), reference(path="b")
        self.assertEqual(e.canonical_reference_set_bytes([b, a]), e.canonical_reference_set_bytes((a, b)))
        self.error("DUPLICATE_REFERENCE", lambda: e.evidence_set_digest([a, a]))
        for change in [{"approval_ref": "x"}, {"document_id": "x"}, {"section_sha256": "d" * 64}]:
            self.error("REFERENCE_CONFLICT", lambda: e.evidence_set_digest([a, replace(a, **change)]))
        self.assertTrue(e.canonical_reference_set_bytes([reference(path=str(i)) for i in range(64)]))
        self.error("LIMIT_EXCEEDED", lambda: e.canonical_reference_set_bytes([object()] * 65))
        self.error("INVALID_SHAPE", lambda: e.canonical_reference_set_bytes(iter([a])))
        self.error("INVALID_SHAPE", lambda: e.canonical_reference_set_bytes([{}]))
        self.error("UNSUPPORTED_VERSION", lambda: e.canonical_reference_bytes(object(), encoding="bad"))

    def test_exact_nested_types_and_bounded_objects(self):
        self.error("INVALID_SHAPE", lambda: reference(section=json.dumps(GOLDEN["vectors"][0]["input"]["section"])))

        class ReferenceSubclass(e.EvidenceReference):
            pass

        self.error("INVALID_SHAPE", lambda: ReferenceSubclass(**GOLDEN["vectors"][0]["input"]))
        bad = reference()
        object.__delattr__(bad, "commit")
        self.error("INVALID_SHAPE", lambda: e.validate_reference_fields(bad))
        nested = {}
        cursor = nested
        for _ in range(16):
            cursor["x"] = {}
            cursor = cursor["x"]
        self.error("LIMIT_EXCEEDED", lambda: e.RevisionSlot.from_mapping(nested))
        self.error("LIMIT_EXCEEDED", lambda: e.RevisionSlot.from_mapping({"x": "é" * 524288}))
        self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping({"state": "known", "value": float("inf")}))
        self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping({"state": "missing", "SECRET": object()}))
        self.error("INVALID_SHAPE", lambda: e.parse_evidence_reference(MappingProxyType(GOLDEN["vectors"][0]["input"])))

    def test_proxy_rejected_before_callbacks(self):
        calls = []

        class CallbackDict(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("SECRET callback must not run")

            items = keys = values = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(CallbackDict())
        for cls in (e.LineSection, e.EvidenceReference, e.RevisionSlot, e.QueryTime, e.ValidUntil, e.TargetRef):
            with self.subTest(cls=cls.__name__):
                with self.assertRaises(e.EvidenceReferenceError) as cm:
                    cls.from_mapping(proxy)
                self.assertEqual((cm.exception.code, cm.exception.field), ("INVALID_SHAPE", "record"))
        for operation in (
            lambda: e.parse_evidence_reference(proxy),
            lambda: reference(section=proxy),
            lambda: e.TargetRef("proposal", "x", proxy),
            lambda: e.TargetRef.from_mapping({"kind": "proposal", "id": "x", "revision": proxy}),
            lambda: e.RevisionSlot.from_mapping({"state": "known", "value": proxy}),
            lambda: e.canonical_reference_set_bytes([proxy]),
        ):
            self.error("INVALID_SHAPE", operation)
        value = reference()
        object.__setattr__(value, "section", proxy)
        for operation in (
            lambda: e.validate_reference_fields(value),
            lambda: e.canonical_reference_bytes(value),
            lambda: e.canonical_reference_set_bytes([value]),
            lambda: e.evidence_set_digest([value]),
        ):
            self.error("INVALID_SHAPE", operation)
        self.assertEqual(calls, [])
        data = GOLDEN["vectors"][0]["input"]
        self.assertEqual(e.parse_evidence_reference(json.dumps(data)), reference())
        self.assertEqual(e.parse_evidence_reference(json.dumps(data).encode()), reference())

    def test_payload_and_limits(self):
        for payload in [
            '{"state":"missing","state":"missing"}',
            "\ufeff{}",
            b"\xef\xbb\xbf{}",
            '{"state":NaN}',
            '{"state":Infinity}',
            b"\xff",
            "{}",
            "[]",
        ]:
            self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping(payload))
        self.error(
            "INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping(MappingProxyType({"state": "known", "value": 1}))
        )
        wire = '{"state":"missing"}'
        self.assertEqual(e.RevisionSlot.from_mapping(wire + " " * (1048576 - len(wire))).state, "missing")
        self.error("LIMIT_EXCEEDED", lambda: e.RevisionSlot.from_mapping(wire + " " * 1048576))
        self.error("LIMIT_EXCEEDED", lambda: e.RevisionSlot.from_mapping("[" * 17 + "0" + "]" * 17))
        cycle = {}
        cycle["x"] = cycle
        self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping(cycle))

        class Evil(dict):
            def items(self):
                raise AssertionError("must not run custom callback")

        self.error("INVALID_SHAPE", lambda: e.RevisionSlot.from_mapping(Evil()))
        self.assertEqual(len(e.content_digest("x" * 1048576)), 64)
        self.error("LIMIT_EXCEEDED", lambda: e.content_digest("é" * 524289))
        self.error("INVALID_SHAPE", lambda: e.content_digest("SECRET\0"))
        self.error("INVALID_SHAPE", lambda: e.question_digest("\ud800"))
        self.assertEqual(len(e.content_digest("\r\n\t\x85")), 64)


if __name__ == "__main__":
    unittest.main()
