"""Tests for reference_review.review_panel, review_actions and review_guidance."""

import json
import unittest

from strata_memory.ops.reference_review import review_actions, review_guidance, review_panel

# Malformed (count, pairs[, truncated]) inputs rejected by every builder here.
_MALFORMED = [
    (4, ()),  # count out of range
    (-1, ()),  # negative count
    (1.0, ()),  # non-int count
    ("2", ()),  # string count
    (2, []),  # pairs not a tuple
    (2, ((0, 1, ["number"]),)),  # pair not a tuple
    (2, ((0, 1),)),  # wrong arity
    (2, (0, 1, ("number",))),  # pair not nested
    (3, ((0, 3, ("number",)),)),  # j == count
    (3, ((-1, 2, ("number",)),)),  # i < 0
    (2, ((1, 1, ("number",)),)),  # i == j
    (2, ((0, 1, ()),)),  # empty flags
    (2, ((0, 1, ("number", "number")),)),  # duplicate flag
    (2, ((0, 1, ("unit", "number")),)),  # flags out of order
    (2, ((0, 1, ("color",)),)),  # flag not in set
    (2, ((0, 1, "number"),)),  # flags not a tuple
    (2, ((0, 1, ("number",)), (0, 1, ("number",)))),  # duplicate pair
    (2, ((1, 0, ("number",)),)),  # not increasing in pair
    (3, ((1, 2, ("number",)), (0, 2, ("unit",)))),  # pairs not sorted
    (2, ((0, 1, ("number",)), (0, 1, ("unit",)))),  # same pair, other flags
]


class ReviewPanelTests(unittest.TestCase):
    def assert_invalid(self, *args, **kwargs):
        with self.assertRaises(ValueError) as ctx:
            review_panel(*args, **kwargs)
        self.assertEqual(str(ctx.exception), "INVALID_REVIEW")

    def test_positive_states_and_rows(self):
        result = review_panel(2, ((0, 1, ("number",)),))
        self.assertEqual(
            result,
            {
                "state": "check_differences",
                "truncated": False,
                "auto_select": False,
                "rows": [
                    {"index": 0, "compare_with": [1], "warnings": ["number"]},
                    {"index": 1, "compare_with": [0], "warnings": ["number"]},
                ],
            },
        )
        self.assertIs(result["auto_select"], False)
        self.assertIs(result["truncated"], False)

        # single candidate, no conflicts -> verify
        self.assertEqual(review_panel(1, ())["state"], "verify")
        self.assertEqual(review_panel(1, ())["rows"], [{"index": 0, "compare_with": [], "warnings": []}])

        # two candidates, no conflicts -> compare
        compare = review_panel(2, (), truncated=True)
        self.assertEqual(compare["state"], "compare")
        self.assertIs(compare["truncated"], True)

    def test_empty(self):
        self.assertEqual(
            review_panel(0, ()),
            {
                "state": "empty",
                "truncated": False,
                "auto_select": False,
                "rows": [],
            },
        )
        # any pair is impossible when count == 0
        self.assert_invalid(0, ((0, 1, ("number",)),))

    def test_conflict_aggregation(self):
        result = review_panel(
            3,
            (
                (0, 1, ("number", "unit")),
                (0, 2, ("negation",)),
                (1, 2, ("number",)),
            ),
        )
        self.assertEqual(result["state"], "check_differences")
        self.assertEqual(
            result["rows"],
            [
                {"index": 0, "compare_with": [1, 2], "warnings": ["number", "unit", "negation"]},
                {"index": 1, "compare_with": [0, 2], "warnings": ["number", "unit"]},
                {"index": 2, "compare_with": [0, 1], "warnings": ["number", "negation"]},
            ],
        )
        # result stays plain / JSON-serializable
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_malformed_inputs(self):
        for args in _MALFORMED:
            with self.subTest(args=args):
                self.assert_invalid(*args)

    def test_bool_vs_int_exactness(self):
        # bool is an int subclass but must not be accepted anywhere
        self.assert_invalid(True, ())
        self.assert_invalid(False, ())
        self.assert_invalid(2, ((0, True, ("number",)),))
        self.assert_invalid(2, ((False, 1, ("number",)),))
        # flags must be exact str; booleans/ints are rejected
        self.assert_invalid(2, ((0, 1, (True,))))
        self.assert_invalid(2, ((0, 1, (1,))))
        # truncated must be an exact bool
        self.assert_invalid(1, (), truncated=0)
        self.assert_invalid(1, (), truncated=1)
        self.assert_invalid(1, (), truncated="no")
        self.assert_invalid(1, (), truncated=None)
        # sanity: exact int/bool forms are fine
        self.assertEqual(review_panel(0, (), truncated=False)["state"], "empty")
        self.assertIs(review_panel(2, (), truncated=True)["truncated"], True)


if __name__ == "__main__":
    unittest.main()


def test_duplicate_pair_different_warnings():
    import pytest

    with pytest.raises(ValueError, match="INVALID_REVIEW"):
        review_panel(2, ((0, 1, ("number",)), (0, 1, ("unit",))))


class ReviewActionsTests(unittest.TestCase):
    """review_actions validates like review_panel and returns a plain list."""

    def assert_invalid(self, *args, **kwargs):
        with self.assertRaises(ValueError) as ctx:
            review_actions(*args, **kwargs)
        self.assertEqual(str(ctx.exception), "INVALID_REVIEW")

    def test_priority_order_and_canonical_checks(self):
        # Input arrives strictly increasing by (i, j); output is prioritized by
        # descending check count, then left index, then right index.
        result = review_actions(
            3,
            (
                (0, 1, ("number",)),
                (0, 2, ("negation",)),
                (1, 2, ("number", "unit")),
            ),
        )
        self.assertIs(type(result), list)
        self.assertEqual(
            result,
            [
                {"left": 1, "right": 2, "checks": ["verify_values", "verify_units"]},
                {"left": 0, "right": 1, "checks": ["verify_values"]},
                {"left": 0, "right": 2, "checks": ["verify_polarity"]},
            ],
        )
        for item in result:
            self.assertIs(type(item), dict)
            self.assertEqual(list(item), ["left", "right", "checks"])
            self.assertIs(type(item["checks"]), list)
        self.assertEqual(json.loads(json.dumps(result)), result)

        # all three flags map in canonical order regardless of pair position
        full = review_actions(3, ((0, 1, ("number", "unit", "negation")), (1, 2, ("unit", "negation"))))
        self.assertEqual(
            full,
            [
                {"left": 0, "right": 1, "checks": ["verify_values", "verify_units", "verify_polarity"]},
                {"left": 1, "right": 2, "checks": ["verify_units", "verify_polarity"]},
            ],
        )
        # equal check counts fall back to (left, right) ordering; input is increasing
        tied = review_actions(3, ((0, 1, ("number",)), (0, 2, ("unit",)), (1, 2, ("negation",))))
        self.assertEqual([(a["left"], a["right"]) for a in tied], [(0, 1), (0, 2), (1, 2)])
        # ...while a pair with more checks outranks an earlier pair with fewer
        ranked = review_actions(3, ((0, 1, ("number",)), (0, 2, ("unit", "negation"))))
        self.assertEqual([(a["left"], a["right"]) for a in ranked], [(0, 2), (0, 1)])

    def test_no_warnings_yields_empty_list(self):
        self.assertEqual(review_actions(0, ()), [])
        self.assertEqual(review_actions(1, ()), [])
        self.assertEqual(review_actions(3, ()), [])
        self.assertEqual(review_actions(3, (), truncated=True), [])

    def test_truncation_is_validated_but_list_is_the_only_output(self):
        pairs = ((0, 1, ("unit",)), (0, 2, ("unit",)))
        self.assertEqual(
            review_actions(3, pairs, truncated=True),
            review_actions(3, pairs, truncated=False),
        )
        for bad in (0, 1, "no", None):
            with self.subTest(truncated=bad):
                self.assert_invalid(3, pairs, truncated=bad)

    def test_invalid_inputs_match_review_panel(self):
        for args in _MALFORMED:
            with self.subTest(args=args):
                # the same input must be rejected by both builders
                self.assert_invalid(*args)
                with self.assertRaises(ValueError):
                    review_panel(*args)
        # bool is never an exact int / str anywhere
        self.assert_invalid(True, ())
        self.assert_invalid(2, ((0, True, ("number",)),))
        self.assert_invalid(2, ((False, 1, ("number",)),))
        self.assert_invalid(2, ((0, 1, (True,))))
        self.assert_invalid(2, ((0, 1, (1,))))
        self.assert_invalid(2, ((0, 1, ("verify_values",))))  # actions are not flags
        self.assert_invalid(2, ((0, 1, ("number",)), None))  # non-tuple member

    def test_review_panel_contract_unchanged(self):
        pairs = ((0, 1, ("number", "unit")),)
        panel = review_panel(3, pairs)
        self.assertEqual(list(panel), ["state", "truncated", "auto_select", "rows"])
        self.assertIs(panel["auto_select"], False)
        # building the checklist neither changes the panel nor leaks into it
        self.assertEqual(list(review_actions(3, pairs)[0]), ["left", "right", "checks"])
        self.assertEqual(review_panel(3, pairs), panel)
        self.assertNotIn("checks", json.dumps(panel))


_GUIDANCE_ORDER = [
    "refine_search",
    "check_permission_wording",
    "check_measurement_units",
    "check_numeric_values",
    "inspect_original_sources",
]


class ReviewGuidanceTests(unittest.TestCase):
    """review_guidance validates like review_panel and returns unique step codes."""

    def assert_invalid(self, *args, **kwargs):
        with self.assertRaises(ValueError) as ctx:
            review_guidance(*args, **kwargs)
        self.assertEqual(str(ctx.exception), "INVALID_REVIEW")

    def test_empty_and_truncated_refine_search(self):
        # empty slice -> only refine_search, never inspect (nothing visible)
        self.assertEqual(review_guidance(0, ()), ["refine_search"])
        self.assertEqual(review_guidance(0, (), truncated=False), ["refine_search"])
        # truncated non-empty slice -> refine_search first, inspect last
        self.assertEqual(review_guidance(1, (), truncated=True), ["refine_search", "inspect_original_sources"])
        self.assertEqual(review_guidance(2, (), truncated=True), ["refine_search", "inspect_original_sources"])
        # single untruncated candidate with no flags -> just inspect
        self.assertEqual(review_guidance(1, ()), ["inspect_original_sources"])
        self.assertEqual(review_guidance(3, ()), ["inspect_original_sources"])

    def test_flag_to_step_mapping(self):
        self.assertEqual(
            review_guidance(2, ((0, 1, ("number",)),)), ["check_numeric_values", "inspect_original_sources"]
        )
        self.assertEqual(
            review_guidance(2, ((0, 1, ("unit",)),)), ["check_measurement_units", "inspect_original_sources"]
        )
        self.assertEqual(
            review_guidance(2, ((0, 1, ("negation",)),)), ["check_permission_wording", "inspect_original_sources"]
        )
        # all three flags on one pair -> fixed order, nothing else
        self.assertEqual(
            review_guidance(2, ((0, 1, ("number", "unit", "negation")),)),
            ["check_permission_wording", "check_measurement_units", "check_numeric_values", "inspect_original_sources"],
        )

    def test_fixed_order_independent_of_pair_order(self):
        # The only pair orders validation allows are increasing by (i, j); the
        # step order must follow the fixed sequence, not the pair sequence.
        pairs = ((0, 1, ("number",)), (0, 2, ("unit",)), (1, 2, ("negation",)))
        expected = [
            "check_permission_wording",
            "check_measurement_units",
            "check_numeric_values",
            "inspect_original_sources",
        ]
        self.assertEqual(review_guidance(3, pairs), expected)
        # same flags grouped differently across pairs -> identical output
        regrouped = ((0, 1, ("negation",)), (0, 2, ("number", "unit")))
        self.assertEqual(review_guidance(3, regrouped), expected)
        single = ((0, 1, ("number", "unit", "negation")),)
        self.assertEqual(review_guidance(3, single), expected)
        # every step is unique and every code is a known fixed step
        for steps in (review_guidance(3, pairs), review_guidance(3, regrouped)):
            self.assertEqual(len(steps), len(set(steps)))
            self.assertEqual(steps, [s for s in _GUIDANCE_ORDER if s in steps])

    def test_dedup_across_pairs(self):
        # Three pairs all raising number -> one numeric step only.
        tied = ((0, 1, ("number",)), (0, 2, ("number",)), (1, 2, ("number",)))
        self.assertEqual(review_guidance(3, tied), ["check_numeric_values", "inspect_original_sources"])
        # A flag repeated within the slice via different pairs is still one step.
        mixed = ((0, 1, ("number", "negation")), (0, 2, ("number",)), (1, 2, ("negation",)))
        self.assertEqual(
            review_guidance(3, mixed),
            ["check_permission_wording", "check_numeric_values", "inspect_original_sources"],
        )

    def test_truncation_adds_only_refine_search(self):
        pairs = ((0, 1, ("unit", "negation")),)
        self.assertEqual(
            review_guidance(2, pairs, truncated=True),
            ["refine_search", "check_permission_wording", "check_measurement_units", "inspect_original_sources"],
        )
        self.assertEqual(
            review_guidance(2, pairs, truncated=False),
            ["check_permission_wording", "check_measurement_units", "inspect_original_sources"],
        )
        # truncated=True does not alter which flag-driven steps appear
        self.assertEqual(
            review_guidance(2, pairs, truncated=True)[1:],
            review_guidance(2, pairs, truncated=False),
        )

    def test_invalid_inputs_match_review_panel(self):
        for args in _MALFORMED:
            with self.subTest(args=args):
                self.assert_invalid(*args)
                with self.assertRaises(ValueError):
                    review_panel(*args)
                with self.assertRaises(ValueError):
                    review_actions(*args)
        # bool is never an exact int / str anywhere
        self.assert_invalid(True, ())
        self.assert_invalid(2, ((0, True, ("number",)),))
        self.assert_invalid(2, ((False, 1, ("number",)),))
        self.assert_invalid(2, ((0, 1, (True,))))
        self.assert_invalid(2, ((0, 1, (1,))))
        self.assert_invalid(2, ((0, 1, ("verify_values",))))  # actions are not flags
        self.assert_invalid(2, ((0, 1, ("refine_search",))))  # steps are not flags
        self.assert_invalid(2, ((0, 1, ("number",)), None))  # non-tuple member
        # truncated is keyword-only and must be an exact bool
        for bad in (0, 1, "no", None):
            with self.subTest(truncated=bad):
                self.assert_invalid(3, (), truncated=bad)
        with self.assertRaises(TypeError):
            review_guidance(3, (), True)
        with self.assertRaises(TypeError):
            review_guidance(3, (), truncated=True, extra=None)
        # pairs is positional and required
        with self.assertRaises(TypeError):
            review_guidance(3)

    def test_output_is_plain_codes_only(self):
        result = review_guidance(3, ((0, 1, ("number", "unit")), (0, 2, ("negation",))), truncated=True)
        self.assertIs(type(result), list)
        self.assertEqual(result, _GUIDANCE_ORDER)
        for step in result:
            self.assertIs(type(step), str)
            self.assertIn(step, _GUIDANCE_ORDER)
        self.assertEqual(json.loads(json.dumps(result)), result)
        dumped = json.dumps(result)
        for leak in ("verify_", "auto_select", "left", "right", "text", "id", "authority"):
            self.assertNotIn(leak, dumped)
        self.assertNotIn(" ", "".join(result))

    def test_siblings_unchanged(self):
        pairs = ((0, 1, ("number", "negation")), (0, 2, ("unit",)))
        panel = review_panel(3, pairs)
        actions = review_actions(3, pairs)
        guidance = review_guidance(3, pairs, truncated=True)
        self.assertEqual(list(panel), ["state", "truncated", "auto_select", "rows"])
        self.assertEqual(list(actions[0]), ["left", "right", "checks"])
        # building guidance neither changes the panel/checklist nor appears in them
        self.assertEqual(review_panel(3, pairs), panel)
        self.assertEqual(review_actions(3, pairs), actions)
        for leak in ("refine_search", "inspect_original_sources", "guidance"):
            self.assertNotIn(leak, json.dumps(panel) + json.dumps(actions))
        # all three builders reject exactly the same malformed inputs
        self.assertEqual(
            guidance,
            [
                "refine_search",
                "check_permission_wording",
                "check_measurement_units",
                "check_numeric_values",
                "inspect_original_sources",
            ],
        )
