"""Tests for managed markdown drift checks."""

import datetime
import hashlib
import json
import tracemalloc
import unittest

from strata_memory.algorithms.markdown_check import compare

_FILENAMES = (
    "L0_profile.md",
    "factual_truth.md",
    "user_preference.md",
    "procedure_rule.md",
    "episodic_event.md",
    "decision_record.md",
)
_MAX_BYTES = 8 * 1024 * 1024


def _scope(tenant, user):
    return "strata_scope: " + json.dumps([tenant, user], ensure_ascii=True)


def _kind(filename):
    if filename == "L0_profile.md":
        return "layer: L0"
    return "memory_type: " + filename[:-3]


def _stamp(ids, original):
    compact = json.dumps(ids, ensure_ascii=True, separators=(",", ":"))
    digest = hashlib.sha256(compact.encode("ascii") + b"\x00" + original.encode("utf-8")).hexdigest()
    return "<!-- strata_md_v1 " + digest + " " + compact + " -->"


def _build(filename, tenant, user, ids, body, date="2026-12-31", user_header=None, scope_line=None):
    scope_line = _scope(tenant, user) if scope_line is None else scope_line
    shown_user = user if user_header is None else user_header
    front = "\n".join(
        (
            "---",
            "strata_projection: true",
            scope_line,
            _kind(filename),
            "user_id: " + shown_user,
            "generated: " + date,
            "read_only: true",
            "---",
        )
    )
    original = front + "\n" + body
    stamp = _stamp(ids, original)
    return front + "\n" + stamp + "\n" + body, scope_line


class MarkdownCheckTests(unittest.TestCase):
    def test_both_absent_is_current(self):
        state, hits = compare(
            None,
            scope_line=_scope("tenant", "alice"),
            filename="factual_truth.md",
            expected=None,
            deleted=frozenset({"alice"}),
        )
        self.assertEqual(state, "current")
        self.assertEqual(hits, frozenset())

    def test_invalid_caller_is_unverified(self):
        valid_scope = _scope("tenant", "alice")
        samples = (
            dict(
                text=None,
                scope_line="strata_scope: nope",
                filename="factual_truth.md",
                expected=None,
                deleted=frozenset(),
            ),
            dict(
                text=None,
                scope_line=_scope("tenant", ""),
                filename="factual_truth.md",
                expected=None,
                deleted=frozenset(),
            ),
            dict(
                text=None,
                scope_line='strata_scope: ["t",  "u"]',
                filename="factual_truth.md",
                expected=None,
                deleted=frozenset(),
            ),
            dict(
                text=None,
                scope_line=_scope("t\n", "u"),
                filename="factual_truth.md",
                expected=None,
                deleted=frozenset(),
            ),
            dict(text=None, scope_line=valid_scope, filename="notes.md", expected=None, deleted=frozenset()),
            dict(text=None, scope_line=valid_scope, filename="factual_truth.md", expected=None, deleted={"a"}),
            dict(text=None, scope_line=valid_scope, filename="factual_truth.md", expected=None, deleted=frozenset({1})),
            dict(text=b"x", scope_line=valid_scope, filename="factual_truth.md", expected=None, deleted=frozenset()),
            dict(text="", scope_line=valid_scope, filename="factual_truth.md", expected="", deleted=frozenset()),
        )
        for kwargs in samples:
            state, hits = compare(**kwargs)
            self.assertEqual(state, "unverified")
            self.assertEqual(hits, frozenset())
            self.assertIsInstance(hits, frozenset)

    def test_missing_original_when_expected_present_is_stale_without_hits(self):
        expected, scope = _build("factual_truth.md", "tenant", "alice", ["a", "b"], "body\n")
        state, hits = compare(
            None,
            scope_line=scope,
            filename="factual_truth.md",
            expected=expected,
            deleted=frozenset({"a", "b"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset())

    def test_expected_absent_is_stale_with_hits_from_text(self):
        text, scope = _build("decision_record.md", "tenant", "alice", ["a", "b"], "body\n")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="decision_record.md",
            expected=None,
            deleted=frozenset({"b", "missing"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"b"}))

    def test_current_stale_and_deleted(self):
        text, scope = _build("procedure_rule.md", "tenant", "alice", ["a", "b", "c"], "keep\n", date="2026-01-02")
        same, _ = _build("procedure_rule.md", "tenant", "alice", ["a", "b", "c"], "keep\n", date="2024-02-29")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="procedure_rule.md",
            expected=same,
            deleted=frozenset({"c", "z"}),
        )
        self.assertEqual(state, "current")
        self.assertEqual(hits, frozenset({"c"}))

        reordered, _ = _build("procedure_rule.md", "tenant", "alice", ["c", "b", "a"], "keep\n", date="2026-01-02")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="procedure_rule.md",
            expected=reordered,
            deleted=frozenset({"a"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"a"}))

        changed, _ = _build("procedure_rule.md", "tenant", "alice", ["a", "b", "c"], "changed\n", date="2026-01-02")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="procedure_rule.md",
            expected=changed,
            deleted=frozenset({"b", "c"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"b", "c"}))

        other_ids, _ = _build("procedure_rule.md", "tenant", "alice", ["b", "c", "d"], "keep\n", date="2026-01-02")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="procedure_rule.md",
            expected=other_ids,
            deleted=frozenset({"b", "d"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"b"}))

    def test_false_markers_in_body(self):
        ghost = "<!-- strata_md_v1 " + ("ab" * 32) + ' ["ghost","only"] -->'
        body = "pre\n" + ghost + "\npost\n"
        text, scope = _build("episodic_event.md", "tenant", "alice", ["real"], body)
        expected, _ = _build("episodic_event.md", "tenant", "alice", ["real"], body, date="2020-01-01")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="episodic_event.md",
            expected=expected,
            deleted=frozenset({"ghost", "only", "real"}),
        )
        self.assertEqual(state, "current")
        self.assertEqual(hits, frozenset({"real"}))
        self.assertNotIn(ghost, text.split("\n")[8])

    def test_missing_legacy_and_bad_stamp(self):
        text, scope = _build("factual_truth.md", "tenant", "alice", ["a"], "body\n")
        lines = text.split("\n")
        missing = "\n".join(lines[:8] + lines[9:])
        legacy_lines = list(lines)
        legacy_lines[8] = legacy_lines[8].replace("strata_md_v1", "strata_md_v0", 1)
        legacy = "\n".join(legacy_lines)
        bad_lines = list(lines)
        bad_lines[8] = bad_lines[8][:20] + ("0" if bad_lines[8][20] != "0" else "1") + bad_lines[8][21:]
        bad = "\n".join(bad_lines)
        upper_lines = list(lines)
        upper_lines[8] = upper_lines[8].replace(upper_lines[8].split(" ")[2], upper_lines[8].split(" ")[2].upper(), 1)
        upper = "\n".join(upper_lines)
        for broken in (missing, legacy, bad, upper, ""):
            state, hits = compare(
                broken,
                scope_line=scope,
                filename="factual_truth.md",
                expected=text,
                deleted=frozenset({"a"}),
            )
            self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_noncanonical_stamp_and_bad_ids(self):
        filename = "user_preference.md"
        scope = _scope("tenant", "alice")
        front = "\n".join(
            (
                "---",
                "strata_projection: true",
                scope,
                _kind(filename),
                "user_id: alice",
                "generated: 2026-12-31",
                "read_only: true",
                "---",
            )
        )
        original = front + "\n" + "body\n"
        compact = '["a", "b"]'
        digest = hashlib.sha256(compact.encode("ascii") + b"\x00" + original.encode("utf-8")).hexdigest()
        spaced = front + "\n" + "<!-- strata_md_v1 " + digest + " " + compact + " -->\n" + "body\n"
        raw_compact = '["caf\u00e9"]'
        raw_digest = hashlib.sha256(raw_compact.encode("utf-8") + b"\x00" + original.encode("utf-8")).hexdigest()
        raw = front + "\n" + "<!-- strata_md_v1 " + raw_digest + " " + raw_compact + " -->\n" + "body\n"
        empty_ids, _ = _build(filename, "tenant", "alice", ["placeholder"], "body\n")
        empty_lines = empty_ids.split("\n")
        empty_compact = "[]"
        empty_original = _original_without_stamp("\n".join(empty_lines))
        empty_digest = hashlib.sha256(
            empty_compact.encode("ascii") + b"\x00" + empty_original.encode("utf-8")
        ).hexdigest()
        empty_lines[8] = "<!-- strata_md_v1 " + empty_digest + " " + empty_compact + " -->"
        empty_doc = "\n".join(empty_lines)
        long_id = "x" * 257
        long_doc, _ = _build(filename, "tenant", "alice", [long_id], "body\n")
        dup_doc, _ = _build(filename, "tenant", "alice", ["a", "a"], "body\n")
        blank_doc, _ = _build(filename, "tenant", "alice", [""], "body\n")
        ctrl_doc, _ = _build(filename, "tenant", "alice", ["bad\nid"], "body\n")
        for broken in (spaced, raw, empty_doc, long_doc, dup_doc, blank_doc, ctrl_doc):
            state, hits = compare(
                broken,
                scope_line=scope,
                filename=filename,
                expected=broken,
                deleted=frozenset({"a"}),
            )
            self.assertEqual((state, hits), ("unverified", frozenset()))
        ok, _ = _build(filename, "tenant", "alice", ["x" * 256, "caf\u00e9"], "body\n")
        state, hits = compare(ok, scope_line=scope, filename=filename, expected=ok, deleted=frozenset())
        self.assertEqual(state, "current")

    def test_changed_scope_and_same_username_different_tenants(self):
        text, scope_a = _build("factual_truth.md", "alpha", "alice", ["a"], "body\n")
        other, scope_b = _build("factual_truth.md", "beta", "alice", ["a"], "body\n")
        self.assertNotEqual(scope_a, scope_b)
        self.assertIn("alice", scope_a)
        self.assertIn("alice", scope_b)
        state, hits = compare(
            text,
            scope_line=scope_b,
            filename="factual_truth.md",
            expected=text,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))
        state, hits = compare(
            text,
            scope_line=scope_a,
            filename="factual_truth.md",
            expected=other,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_mismatched_user_header_recomputed_digest(self):
        text, scope = _build(
            "L0_profile.md",
            "alpha",
            "alice",
            ["a"],
            "body\n",
            user_header="bob",
        )
        self.assertIn("user_id: bob", text.split("\n"))
        self.assertIn('"alice"', text.split("\n")[2])
        digest = text.split("\n")[8].split(" ")[2]
        self.assertEqual(len(digest), 64)
        state, hits = compare(
            text,
            scope_line=scope,
            filename="L0_profile.md",
            expected=text,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_two_layouts(self):
        profile_body = "profile\nline\n"
        fact_body = "fact\n\nsecond\n"
        profile, profile_scope = _build("L0_profile.md", "", "alice", ["p"], profile_body)
        factual, factual_scope = _build("factual_truth.md", "tenant", "alice", ["f"], fact_body)
        self.assertIn("layer: L0", profile.split("\n"))
        self.assertIn("memory_type: factual_truth", factual.split("\n"))
        self.assertNotIn("memory_type:", "\n".join(profile.split("\n")[:8]))
        for filename, doc, scope, deleted, hit in (
            ("L0_profile.md", profile, profile_scope, frozenset({"p", "f"}), frozenset({"p"})),
            ("factual_truth.md", factual, factual_scope, frozenset({"f"}), frozenset({"f"})),
        ):
            state, hits = compare(doc, scope_line=scope, filename=filename, expected=doc, deleted=deleted)
            self.assertEqual(state, "current")
            self.assertEqual(hits, hit)
        state, hits = compare(
            profile,
            scope_line=profile_scope,
            filename="factual_truth.md",
            expected=profile,
            deleted=frozenset({"p"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))
        for filename in _FILENAMES:
            doc, scope = _build(filename, "t", "u", ["id"], "x\n")
            state, hits = compare(doc, scope_line=scope, filename=filename, expected=doc, deleted=frozenset())
            self.assertEqual(state, "current")

    def test_unicode_and_exact_user_bytes(self):
        tenant = "租户"
        user = 'a"b\\c é'
        body = "本文\nline\n"
        ids = ["ユーザー", "plain"]
        text, scope = _build("factual_truth.md", tenant, user, ids, body, date="2026-12-31")
        expected, _ = _build("factual_truth.md", tenant, user, ids, body, date="1999-12-31")
        self.assertIn("user_id: " + user, text.split("\n"))
        self.assertNotIn(user, scope)
        state, hits = compare(
            text,
            scope_line=scope,
            filename="factual_truth.md",
            expected=expected,
            deleted=frozenset({"ユーザー"}),
        )
        self.assertEqual(state, "current")
        self.assertEqual(hits, frozenset({"ユーザー"}))
        drifted, _ = _build("factual_truth.md", tenant, user, ids, body + " ", date="1999-12-31")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="factual_truth.md",
            expected=drifted,
            deleted=frozenset({"plain"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"plain"}))

    def test_generated_date_ignored_only_on_its_line(self):
        body = "generated: 1999-01-01\nkeep\n"
        text, scope = _build("decision_record.md", "tenant", "alice", ["a"], body, date="2026-05-01")
        same, _ = _build("decision_record.md", "tenant", "alice", ["a"], body, date="2026-05-02")
        state, _hits = compare(
            text, scope_line=scope, filename="decision_record.md", expected=same, deleted=frozenset()
        )
        self.assertEqual(state, "current")
        other_body = "generated: 2000-01-01\nkeep\n"
        drifted, _ = _build("decision_record.md", "tenant", "alice", ["a"], other_body, date="2026-05-02")
        state, _hits = compare(
            text,
            scope_line=scope,
            filename="decision_record.md",
            expected=drifted,
            deleted=frozenset(),
        )
        self.assertEqual(state, "stale")

    def test_invalid_dates_and_crlf(self):
        scope = _scope("tenant", "alice")
        for date in ("2025-02-29", "2026-13-01", "2026-00-01", "0000-01-01", "2026-1-01"):
            broken, _ = _build("factual_truth.md", "tenant", "alice", ["a"], "b\n", date=date)
            state, hits = compare(
                broken,
                scope_line=scope,
                filename="factual_truth.md",
                expected=broken,
                deleted=frozenset({"a"}),
            )
            self.assertEqual((state, hits), ("unverified", frozenset()), date)
        valid, _ = _build("factual_truth.md", "tenant", "alice", ["a"], "b\n", date="2024-02-29")
        datetime.date(2024, 2, 29)
        state, _hits = compare(
            valid, scope_line=scope, filename="factual_truth.md", expected=valid, deleted=frozenset()
        )
        self.assertEqual(state, "current")
        crlf = valid.replace("\n", "\r\n")
        state, hits = compare(
            crlf, scope_line=scope, filename="factual_truth.md", expected=valid, deleted=frozenset({"a"})
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_malformed_supplied_document_blocks_hits(self):
        good, scope = _build("factual_truth.md", "tenant", "alice", ["a"], "body\n")
        state, hits = compare(
            good,
            scope_line=scope,
            filename="factual_truth.md",
            expected="not a document",
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))
        state, hits = compare(
            "not a document",
            scope_line=scope,
            filename="factual_truth.md",
            expected=good,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_trailing_newline_is_compared(self):
        text, scope = _build("factual_truth.md", "tenant", "alice", ["a"], "body\n")
        other, _ = _build("factual_truth.md", "tenant", "alice", ["a"], "body")
        state, hits = compare(
            text,
            scope_line=scope,
            filename="factual_truth.md",
            expected=other,
            deleted=frozenset({"a"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"a"}))

    def test_size_bound(self):
        small, scope = _build("factual_truth.md", "tenant", "alice", ["a"], "")
        room = _MAX_BYTES - len(small.encode("utf-8"))
        exact, _ = _build("factual_truth.md", "tenant", "alice", ["a"], "b" * room)
        self.assertEqual(len(exact.encode("utf-8")), _MAX_BYTES)
        state, hits = compare(
            exact,
            scope_line=scope,
            filename="factual_truth.md",
            expected=exact,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("current", frozenset({"a"})))
        over, _ = _build("factual_truth.md", "tenant", "alice", ["a"], "b" * (room + 1))
        self.assertGreater(len(over.encode("utf-8")), _MAX_BYTES)
        state, hits = compare(
            over,
            scope_line=scope,
            filename="factual_truth.md",
            expected=exact,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))
        multi_room = _MAX_BYTES - len(small.encode("utf-8")) + 1
        multi = small + ("é" * ((multi_room + 1) // 2))
        self.assertLessEqual(len(multi), _MAX_BYTES)
        self.assertGreater(len(multi.encode("utf-8")), _MAX_BYTES)
        state, hits = compare(
            multi,
            scope_line=scope,
            filename="factual_truth.md",
            expected=None,
            deleted=frozenset({"a"}),
        )
        self.assertEqual((state, hits), ("unverified", frozenset()))

    def test_bounded_header_many_body_newlines_and_stamp_lf(self):
        filename = "episodic_event.md"
        body = ("\n" * 100000) + "tail\n尾"
        text, scope = _build(filename, "tenant", "alice", ["keep", "drop"], body, date="2026-12-31")
        same, _ = _build(filename, "tenant", "alice", ["keep", "drop"], body, date="2024-02-29")
        tracemalloc.start()
        state, hits = compare(
            text,
            scope_line=scope,
            filename=filename,
            expected=same,
            deleted=frozenset({"drop", "nope"}),
        )
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(state, "current")
        self.assertEqual(hits, frozenset({"drop"}))
        self.assertLess(peak, 1500000)
        drifted, _ = _build(filename, "tenant", "alice", ["keep", "drop"], body + "x", date="2024-02-29")
        state, hits = compare(
            text,
            scope_line=scope,
            filename=filename,
            expected=drifted,
            deleted=frozenset({"keep"}),
        )
        self.assertEqual(state, "stale")
        self.assertEqual(hits, frozenset({"keep"}))

        empty, empty_scope = _build(filename, "tenant", "alice", ["a"], "")
        self.assertTrue(empty.endswith("-->\n"))
        clipped = empty[:-1]
        self.assertTrue(clipped.endswith("-->"))
        for original, regenerated in ((clipped, empty), (empty, clipped), (clipped, clipped)):
            state, hits = compare(
                original,
                scope_line=empty_scope,
                filename=filename,
                expected=regenerated,
                deleted=frozenset({"a"}),
            )
            self.assertEqual((state, hits), ("unverified", frozenset()))


def _original_without_stamp(text):
    parts = text.split("\n")
    return "\n".join(parts[:8] + parts[9:])


if __name__ == "__main__":
    unittest.main()
