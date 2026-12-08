"""Frozen untrusted Binding ABI; no S1 service or production authorization."""

import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from strata_memory.algorithms import evidence_binding as b
from strata_memory.algorithms import evidence_reference as r

ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "docs/设计/E05/evidence-binding-02"
GOLDEN = json.loads((VECTORS / "binding.canonical.json").read_bytes())


class BindingTests(unittest.TestCase):
    def reject(self, code, operation, field=None):
        with self.assertRaises(b.EvidenceBindingError) as cm:
            operation()
        self.assertEqual(cm.exception.code, code)
        if field:
            self.assertEqual(cm.exception.field, field)

    def test_golden_and_builder(self):
        value = b.parse_binding((VECTORS / "binding.canonical.json").read_bytes())
        self.assertEqual(b.canonical_binding_bytes(value), (VECTORS / "binding.canonical.json").read_bytes())
        self.assertEqual(b.compute_binding_digest(value), GOLDEN["binding_sha256"])
        made = b.build_binding(
            schema_version=2,
            context=value.context,
            target=value.target,
            content_sha256=value.content_sha256,
            sources=value.sources,
        )
        self.assertEqual(made, value)
        self.assertIsNot(made.context, value.context)
        self.assertIsNot(made.sources[0], value.sources[0])
        b.validate_binding_fields(value)
        self.assertEqual(b.parse_binding(json.dumps(GOLDEN)), value)

    def test_proxy_zero_callbacks(self):
        calls = []

        class Evil(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("synthetic callback")

            items = keys = values = get = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(Evil())
        for cls in (b.SnapshotDeclarationV2, b.EvidenceRulesV2, b.EvidenceContextValueV2, b.BindingV2):
            self.reject("INVALID_SHAPE", lambda: cls.from_mapping(proxy))
        self.reject("INVALID_SHAPE", lambda: b.parse_binding(MappingProxyType(GOLDEN)))
        bad = copy.deepcopy(GOLDEN)
        bad["context"]["control_snapshot"]["versions"]["rules"] = proxy
        self.reject("INVALID_SHAPE", lambda: b.parse_binding(bad))
        value = b.parse_binding(GOLDEN)
        object.__setattr__(value.context.control_snapshot, "wire", proxy)
        self.reject("INVALID_SHAPE", lambda: b.canonical_binding_bytes(value))
        self.assertEqual(calls, [])

    def test_digest_rejection_and_nested_tamper(self):
        for name in ("evidence_set_sha256", "binding_sha256"):
            bad = copy.deepcopy(GOLDEN)
            bad[name] = "0" * 64
            self.reject("DIGEST_MISMATCH", lambda: b.parse_binding(bad), name)
        value = b.parse_binding(GOLDEN)
        object.__setattr__(value.sources[0], "approval_ref", "changed")
        for fn in (b.validate_binding_fields, b.canonical_binding_bytes, b.compute_binding_digest):
            self.reject("DIGEST_MISMATCH", lambda: fn(value), "evidence_set_sha256")
        value = b.parse_binding(GOLDEN)
        object.__setattr__(value.context.evidence_rules, "coverage_rule", "changed")
        self.reject("DIGEST_MISMATCH", lambda: b.canonical_binding_bytes(value), "binding_sha256")

    def test_context_snapshot_boundaries(self):
        snapshot = b.parse_snapshot_declaration((VECTORS / "snapshot-not-applicable.canonical.json").read_bytes())
        self.assertEqual(
            b.canonical_binding_bytes(snapshot), (VECTORS / "snapshot-not-applicable.canonical.json").read_bytes()
        )
        context = copy.deepcopy(GOLDEN["context"])
        context["control_snapshot"] = json.loads(snapshot.wire)
        self.reject("CAPABILITY_UNAVAILABLE", lambda: b.parse_evidence_context(context))
        context = copy.deepcopy(GOLDEN["context"])
        context["control_snapshot"]["use"]["as_of"] = {"kind": "not_applicable"}
        self.reject("CAPABILITY_UNAVAILABLE", lambda: b.parse_evidence_context(context))
        data = copy.deepcopy(GOLDEN["context"]["control_snapshot"])
        data["versions"]["purpose_revision"] += 1
        self.reject("BINDING_MISMATCH", lambda: b.parse_snapshot_declaration(data))
        data = copy.deepcopy(GOLDEN["context"]["control_snapshot"])
        data["versions"]["release_id"] = None
        self.reject("VERSION_UNAVAILABLE", lambda: b.parse_snapshot_declaration(data))
        data = copy.deepcopy(GOLDEN["context"]["control_snapshot"])
        data["scope"]["user_id"] = "synthetic\x85"
        self.reject("INVALID_IDENTIFIER", lambda: b.parse_snapshot_declaration(data))
        # An arbitrary foreign dataclass is never treated as an S1 snapshot.
        from dataclasses import dataclass

        @dataclass
        class ControlSnapshot:
            schema_version: int = 1

        context = copy.deepcopy(GOLDEN["context"])
        context["control_snapshot"] = ControlSnapshot()
        self.reject("INVALID_SHAPE", lambda: b.EvidenceContextValueV2(**context))

    def test_shape_limits_and_priority(self):
        for key in GOLDEN:
            bad = copy.deepcopy(GOLDEN)
            del bad[key]
            self.reject("INVALID_SHAPE", lambda: b.parse_binding(bad))
        self.reject("INVALID_SHAPE", lambda: b.parse_binding(dict(GOLDEN, extra=None)))
        for value in ['{"x":1,"x":2}', "\ufeff{}", b"\xff", '{"x":NaN}']:
            self.reject("INVALID_SHAPE", lambda: b.parse_binding(value))
        self.reject("LIMIT_EXCEEDED", lambda: b.parse_binding(b" " * 1048577))
        self.reject("LIMIT_EXCEEDED", lambda: b.parse_binding("[" * 25 + "0" + "]" * 25))
        bad = {}
        bad["cycle"] = bad
        self.reject("INVALID_SHAPE", lambda: b.parse_binding(bad))
        self.reject("UNSUPPORTED_VERSION", lambda: b.canonical_binding_bytes(object(), encoding="wrong"))
        bad = copy.deepcopy(GOLDEN)
        bad["sources"] = [object()] * 65
        self.reject("LIMIT_EXCEEDED", lambda: b.parse_binding(bad))
        bad = copy.deepcopy(GOLDEN)
        bad["binding_sha256"] = "0" * 64
        bad["evidence_set_sha256"] = "0" * 64
        self.reject("DIGEST_MISMATCH", lambda: b.parse_binding(bad), "evidence_set_sha256")
        raw = (VECTORS / "binding.canonical.json").read_bytes()
        self.assertEqual(b.parse_binding(raw + b" " * (1048576 - len(raw))), b.parse_binding(GOLDEN))
        self.reject("LIMIT_EXCEEDED", lambda: b.parse_binding({"unused": "é" * 524288}))

    def test_alias_and_source_conflicts(self):
        data = copy.deepcopy(GOLDEN)
        value = b.parse_binding(data)
        data["context"]["control_snapshot"]["versions"]["deletion_epoch"] = 999
        self.assertEqual(json.loads(value.context.control_snapshot.wire)["versions"]["deletion_epoch"], 7)
        self.reject(
            "DUPLICATE_REFERENCE",
            lambda: b.build_binding(
                schema_version=2,
                context=value.context,
                target=value.target,
                content_sha256=value.content_sha256,
                sources=value.sources * 2,
            ),
        )
        other = replace(value.sources[0], approval_ref="other")
        self.reject(
            "REFERENCE_CONFLICT",
            lambda: b.build_binding(
                schema_version=2,
                context=value.context,
                target=value.target,
                content_sha256=value.content_sha256,
                sources=(value.sources[0], other),
            ),
        )
        self.reject(
            "INVALID_SHAPE",
            lambda: b.build_binding(
                schema_version=2,
                context=GOLDEN["context"],
                target=value.target,
                content_sha256=value.content_sha256,
                sources=value.sources,
            ),
        )
        self.assertIsInstance(value.target, r.TargetRef)

    def test_snapshot_exact_tags_versions_and_key_shapes(self):
        data = copy.deepcopy(GOLDEN["context"]["control_snapshot"])
        for transform, code in [
            (lambda x: x.update(schema_version=2), "UNSUPPORTED_VERSION"),
            (lambda x: x["versions"].update(authority_id="not-uuid"), "INVALID_UUID"),
            (lambda x: x["use"]["as_of"].update(value="2026-12-08T00:00:00Z"), "INVALID_TIME"),
            (lambda x: x["versions"]["rules"].update(context_encoding="other"), "UNSUPPORTED_VERSION"),
            (lambda x: x["versions"].update(principal_revision=0), "INVALID_REVISION"),
            (lambda x: x["use"].update(claim_digest="x"), "INVALID_DIGEST"),
            (lambda x: x["use"]["as_of"].update(extra=None), "INVALID_SHAPE"),
        ]:
            changed = copy.deepcopy(data)
            transform(changed)
            self.reject(code, lambda: b.parse_snapshot_declaration(changed))
        for state, configured in [("unconfigured", False), ("configured", True)]:
            changed = copy.deepcopy(data)
            v = changed["versions"]
            v["trust_state"] = state
            for key in (
                "approval_config_revision",
                "registration_revision",
                "approval_revision",
                "conflict_revision",
                "release_id",
                "release_manifest_digest",
            ):
                v[key] = 1 if key == "approval_config_revision" and configured else None
            snapshot = b.parse_snapshot_declaration(changed)
            context = copy.deepcopy(GOLDEN["context"])
            context["control_snapshot"] = json.loads(snapshot.wire)
            self.reject("VERSION_UNAVAILABLE", lambda: b.parse_evidence_context(context), "context")
        changed = copy.deepcopy(GOLDEN)
        changed["context"] = object()
        changed["sources"] = [object()] * 65
        self.reject("LIMIT_EXCEEDED", lambda: b.parse_binding(changed), "sources")
        value = b.parse_binding(GOLDEN)
        object.__setattr__(value.context.control_snapshot, "wire", b'{"x":1,"x":2}')
        self.reject("INVALID_SHAPE", lambda: b.validate_binding_fields(value))

    def test_custom_keys_rejected_before_lookup(self):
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
            self.reject("INVALID_SHAPE", lambda: b.parse_binding(invalid), "record")
            data = copy.deepcopy(GOLDEN)
            data["context"]["control_snapshot"] = invalid
            self.reject("INVALID_SHAPE", lambda: b.parse_binding(data), "record")
            context = copy.deepcopy(GOLDEN["context"])
            context["control_snapshot"] = invalid
            self.reject("INVALID_SHAPE", lambda: b.EvidenceContextValueV2(**context), "record")
            data = copy.deepcopy(GOLDEN)
            data["sources"][0]["section"] = invalid
            self.reject("INVALID_SHAPE", lambda: b.parse_binding(data), "record")
            value = b.parse_binding(GOLDEN)
            object.__setattr__(value.context, "control_snapshot", invalid)
            for fn in (b.validate_binding_fields, b.canonical_binding_bytes, b.compute_binding_digest):
                self.reject("INVALID_SHAPE", lambda: fn(value), "record")
            self.reject(
                "INVALID_SHAPE",
                lambda: b.build_binding(
                    schema_version=2,
                    context=value.context,
                    target=value.target,
                    content_sha256=value.content_sha256,
                    sources=value.sources,
                ),
                "record",
            )
            self.assertEqual(calls, [])
