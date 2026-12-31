import unittest

from strata_memory.algorithms.reference_risk import compare_references


class CompareReferencesTests(unittest.TestCase):
    def assertInvalid(self, value):
        with self.assertRaises(ValueError) as ctx:
            compare_references(value)
        self.assertEqual(str(ctx.exception), "INVALID_REFERENCES")

    def test_empty_single_and_duplicate_inputs(self):
        self.assertEqual(compare_references(()), ())
        self.assertEqual(compare_references(("only one 1 ms not",)), ())
        self.assertEqual(compare_references(("same 1.0 s no", "same 1 s no")), ())
        self.assertEqual(compare_references(("dup 2 min", "dup 2 min", "dup 2 min")), ())

    def test_bilingual_conflicts(self):
        self.assertEqual(
            compare_references(("超时时间 1.0 秒，禁止重试", "timeout 2 s, never retry")),
            ((0, 1, ("number", "unit")),),
        )
        self.assertEqual(
            compare_references(("上限 100MB，不允许删除", "limit 100 mb, can delete")),
            ((0, 1, ("negation",)),),
        )
        self.assertEqual(
            compare_references(("保留 3 分钟，不要清理", "keep 180 s")),
            ((0, 1, ("number", "unit", "negation")),),
        )
        self.assertEqual(
            compare_references(("缓存 10 GB，不能覆盖", "cache 10 gb, do not overwrite")),
            (),
        )

    def test_exact_decimal_normalization_and_identifiers(self):
        self.assertEqual(compare_references(("node1 value=1.0", "node1 value=1")), ())
        self.assertEqual(compare_references(("ratio=.5 count=+10", "ratio=0.50 count=10")), ())
        self.assertEqual(compare_references(("ratio=5.", "ratio=5.0")), ())
        self.assertEqual(
            compare_references(("id9007199254740993", "id9007199254740992")),
            ((0, 1, ("number",)),),
        )
        self.assertEqual(
            compare_references(("精度 0.10000000000000000001", "precision 0.1")),
            ((0, 1, ("number",)),),
        )
        self.assertEqual(compare_references(("v-2.5 和 +3", "v-2.50 和 3")), ())
        self.assertEqual(
            compare_references(("seq 1 2", "seq 2 1")),
            ((0, 1, ("number",)),),
        )

    def test_units_case_spacing_and_nonmatching_suffix(self):
        self.assertEqual(compare_references(("t 100 MS", "t 100 ms")), ())
        self.assertEqual(compare_references(("t 5 毫秒", "t 5毫秒")), ())
        self.assertEqual(compare_references(("t 100 msec", "t 100")), ())
        self.assertEqual(compare_references(("t 100 mbps", "t 100")), ())
        self.assertEqual(
            compare_references(("t 100 msec", "t 100 ms")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("t 100 ms", "t 100 msec")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("t 5 minutes", "t 5 min")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("t 5 seconds", "t 5 s")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("t 1 秒", "t 1 s")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("t 1 s", "t 1000 ms")),
            ((0, 1, ("number", "unit")),),
        )

    def test_unit_attachment_moves_and_missing_units(self):
        self.assertEqual(
            compare_references(("a 1 ms b 2", "a 1 b 2 ms")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("a 1 ms b 2", "a 1 b 2")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("a 1 b 2", "a 1 b 2 ms")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("a 1 ms b 2", "a 1 b 3 ms")),
            ((0, 1, ("number", "unit")),),
        )

    def test_repeated_units_are_checked_per_numeric_position(self):
        self.assertEqual(compare_references(("a 1 ms b 2 ms", "a 1 ms b 2 ms")), ())
        self.assertEqual(
            compare_references(("a 1 ms b 2 ms", "a 1 ms b 2 s")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("a 1 ms b 2 ms", "a 1 b 2 ms")),
            ((0, 1, ("unit",)),),
        )

    def test_unequal_number_counts_keep_ordered_unit_comparison(self):
        self.assertEqual(
            compare_references(("a 1 ms b 2", "a 1 b 2 ms c 3")),
            ((0, 1, ("number",)),),
        )
        self.assertEqual(
            compare_references(("a 1 ms b 2", "a 1 b 2 c 3")),
            ((0, 1, ("number", "unit")),),
        )

    def test_additional_units_case_spacing_and_bilingual_conflicts(self):
        for left, right in (
            ("size 1 KB", "size 1 kb"),
            ("size 1 TB", "size 1 tb"),
            ("time 1 H", "time 1 h"),
            ("时间 1 秒钟", "时间 1秒钟"),
            ("时间 1 小时", "时间 1小时"),
            ("ratio 1 %", "ratio 1%"),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(compare_references((left, right)), ())
        self.assertEqual(
            compare_references(("等待 2 小时", "wait 2 h")),
            ((0, 1, ("unit",)),),
        )
        self.assertEqual(
            compare_references(("等待 2 秒钟", "wait 2 s")),
            ((0, 1, ("unit",)),),
        )
        for unit in ("KB", "TB", "h", "秒钟", "小时", "%"):
            with self.subTest(unit=unit):
                self.assertEqual(
                    compare_references((f"value 1 {unit}", "value 1")),
                    ((0, 1, ("unit",)),),
                )

    def test_additional_unit_suffix_false_positives(self):
        for left, right in (
            ("size 1 kbps", "size 1"),
            ("size 1 TB2", "size 1 B2"),
            ("size 1 KB_name", "size 1"),
            ("time 1 hour", "time 1"),
            ("时间 1 秒钟2", "时间 1 钟2"),
            ("时间 1 小时x", "时间 1"),
            ("ratio 1%value", "ratio 1"),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(compare_references((left, right)), ())

    def test_negation_standalone_and_chinese_presence(self):
        self.assertEqual(compare_references(("cannot note nothing", "plain text")), ())
        self.assertEqual(
            compare_references(("do not retry", "retry")),
            ((0, 1, ("negation",)),),
        )
        self.assertEqual(compare_references(("NEVER without NO", "禁止 不能")), ())
        self.assertEqual(
            compare_references(("不允许访问", "允许访问")),
            ((0, 1, ("negation",)),),
        )
        self.assertEqual(
            compare_references(("note 1", "not 1")),
            ((0, 1, ("negation",)),),
        )

    def test_english_contractions_with_both_apostrophes_and_case(self):
        contractions = (
            "don't",
            "doesn't",
            "didn't",
            "can't",
            "won't",
            "shouldn't",
            "mustn't",
            "isn't",
            "aren't",
            "wasn't",
            "weren't",
            "wouldn't",
            "couldn't",
            "hasn't",
            "haven't",
            "hadn't",
        )
        for contraction in contractions:
            for apostrophe in ("'", "’"):
                token = contraction.replace("'", apostrophe)
                for candidate in (token, token.upper()):
                    with self.subTest(candidate=candidate):
                        self.assertEqual(
                            compare_references((f"API clients {candidate} retry", "API clients retry")),
                            ((0, 1, ("negation",)),),
                        )

    def test_contractions_respect_ascii_identifier_boundaries(self):
        for token in ("don't", "can’t", "HAVEN'T"):
            cases = (
                (f"prefix{token}", "plain"),
                (f"{token}suffix", "plain"),
                (f"_{token}", "plain"),
                (f"{token}_", "plain"),
                (f"9{token}", "9"),
                (f"{token}9", "9"),
            )
            for left, right in cases:
                with self.subTest(left=left, right=right):
                    self.assertEqual(compare_references((left, right)), ())
        self.assertEqual(compare_references(("don‘t retry", "retry")), ())

    def test_additional_chinese_negations(self):
        for text in ("不得重试", "请勿重试", "严禁重试", "无需重试"):
            with self.subTest(text=text):
                self.assertEqual(
                    compare_references((text, "允许重试")),
                    ((0, 1, ("negation",)),),
                )

    def test_mixed_language_contraction_negation_and_flag_order(self):
        self.assertEqual(
            compare_references(("上限 10 MB，请勿重试，API clients don’t retry", "limit 20 s, retry")),
            ((0, 1, ("number", "unit", "negation")),),
        )

    def test_pair_ordering_and_flag_order(self):
        texts = ("a 1 ms no", "a 2 s not", "a 1 ms")
        self.assertEqual(
            compare_references(texts),
            (
                (0, 1, ("number", "unit")),
                (0, 2, ("negation",)),
                (1, 2, ("number", "unit", "negation")),
            ),
        )

    def test_malformed_inputs(self):
        for bad in (
            None,
            123,
            "abc",
            ["a", "b"],
            {"a": 1},
            {"a", "b"},
            ("a", "b", "c", "d"),
            (1,),
            ("a", None),
            (b"a",),
            ("",),
            ("   ",),
            ("\t\n",),
            ("ok", " "),
            ("a\nb",),
            ("a\tb",),
            ("a\rb",),
            ("a\x00b",),
            ("x" * 4097,),
        ):
            with self.subTest(bad=bad):
                self.assertInvalid(bad)

    def test_length_boundary_and_no_mutation(self):
        max_text = "1" + " " * 4095
        self.assertEqual(len(max_text), 4096)
        self.assertEqual(compare_references((max_text, max_text)), ())
        original = ("a 1 ms", "b 2 s no")
        snapshot = tuple(original)
        compare_references(original)
        self.assertEqual(original, snapshot)


if __name__ == "__main__":
    unittest.main()
