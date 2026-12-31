"""Unittest coverage for advisory decision revision windows."""

import unittest
from datetime import datetime, timedelta, timezone

from strata_memory.algorithms.decision_windows import revision_windows

UTC = timezone.utc
_EPOCH = datetime(2020, 1, 1, tzinfo=UTC)


def at(hours):
    return _EPOCH + timedelta(hours=hours)


def _rows(specs):
    """Build rows from ``(effective_hour, recorded_hour)`` in revision order."""
    return tuple((index, at(effective), at(recorded)) for index, (effective, recorded) in enumerate(specs, start=1))


class RevisionWindowTests(unittest.TestCase):
    def test_single_open_revision_is_active_at_and_after_start(self):
        rows = _rows([(5, 1)])
        self.assertEqual(
            revision_windows(rows, as_of=at(5), known_at=at(1)),
            ((1, "active", None),),
        )
        self.assertEqual(
            revision_windows(rows, as_of=at(8), known_at=at(1)),
            ((1, "active", None),),
        )

    def test_single_revision_is_future_before_start(self):
        rows = _rows([(5, 1)])
        self.assertEqual(
            revision_windows(rows, as_of=at(5) - timedelta(microseconds=1), known_at=at(1)),
            ((1, "future", None),),
        )

    def test_no_active_before_earliest_effective_start(self):
        rows = _rows([(10, 1), (30, 2), (20, 3)])
        got = revision_windows(rows, as_of=at(10) - timedelta(microseconds=1), known_at=at(3))
        self.assertEqual(
            got,
            (
                (1, "future", at(20)),
                (2, "future", None),
                (3, "future", at(30)),
            ),
        )
        self.assertNotIn("active", [status for _rev, status, _end in got])

    def test_chain_closes_at_next_distinct_start(self):
        rows = _rows([(0, 1), (10, 2), (25, 3)])
        self.assertEqual(
            revision_windows(rows, as_of=at(10), known_at=at(3)),
            (
                (1, "past", at(10)),
                (2, "active", at(25)),
                (3, "future", None),
            ),
        )

    def test_boundary_end_is_past_and_next_start_is_active(self):
        rows = _rows([(0, 1), (10, 2)])
        on_end = revision_windows(rows, as_of=at(10), known_at=at(2))
        self.assertEqual(on_end, ((1, "past", at(10)), (2, "active", None)))

        just_before = revision_windows(
            rows,
            as_of=at(10) - timedelta(microseconds=1),
            known_at=at(2),
        )
        self.assertEqual(just_before, ((1, "active", at(10)), (2, "future", None)))

    def test_microsecond_gap_is_a_distinct_effective_start(self):
        start = at(0)
        nxt = start + timedelta(microseconds=1)
        rows = (
            (1, start, at(0)),
            (2, nxt, at(1)),
        )
        self.assertEqual(
            revision_windows(rows, as_of=start, known_at=at(1)),
            ((1, "active", nxt), (2, "future", None)),
        )
        self.assertEqual(
            revision_windows(rows, as_of=nxt, known_at=at(1)),
            ((1, "past", nxt), (2, "active", None)),
        )

    def test_tie_latest_revision_wins_and_earlier_is_shadowed(self):
        rows = _rows([(10, 1), (10, 2), (20, 3)])
        known = at(3)
        before = revision_windows(rows, as_of=at(9), known_at=known)
        at_start = revision_windows(rows, as_of=at(10), known_at=known)
        at_end = revision_windows(rows, as_of=at(20), known_at=known)
        self.assertEqual(before[0], (1, "shadowed", None))
        self.assertEqual(
            at_start,
            (
                (1, "shadowed", None),
                (2, "active", at(20)),
                (3, "future", None),
            ),
        )
        self.assertEqual(
            at_end,
            (
                (1, "shadowed", None),
                (2, "past", at(20)),
                (3, "active", None),
            ),
        )

    def test_three_way_tie_only_last_has_an_interval(self):
        rows = _rows([(4, 1), (4, 2), (4, 3)])
        got = revision_windows(rows, as_of=at(4), known_at=at(3))
        self.assertEqual(
            got,
            (
                (1, "shadowed", None),
                (2, "shadowed", None),
                (3, "active", None),
            ),
        )

    def test_nonadjacent_tie_shadows_earlier_same_time(self):
        rows = _rows([(0, 1), (10, 2), (0, 3)])
        got = revision_windows(rows, as_of=at(3), known_at=at(3))
        self.assertEqual(
            got,
            (
                (1, "shadowed", None),
                (2, "future", None),
                (3, "active", at(10)),
            ),
        )

    def test_late_effective_date_stays_future_until_its_start(self):
        rows = _rows([(0, 1), (100, 2)])
        self.assertEqual(
            revision_windows(rows, as_of=at(5), known_at=at(2)),
            ((1, "active", at(100)), (2, "future", None)),
        )
        self.assertEqual(
            revision_windows(rows, as_of=at(100), known_at=at(2)),
            ((1, "past", at(100)), (2, "active", None)),
        )

    def test_older_effective_time_does_not_regress_current_winner(self):
        # Arrival order is 30, then 20, then 10. The open winner stays revision 1.
        rows = _rows([(30, 1), (20, 2), (10, 3)])
        self.assertEqual(
            revision_windows(rows, as_of=at(30), known_at=at(3)),
            (
                (1, "active", None),
                (2, "past", at(30)),
                (3, "past", at(20)),
            ),
        )
        self.assertEqual(
            revision_windows(rows, as_of=at(15), known_at=at(3)),
            (
                (1, "future", None),
                (2, "future", at(30)),
                (3, "active", at(20)),
            ),
        )

    def test_late_arrival_inserts_between_existing_winners(self):
        rows = _rows([(0, 1), (30, 2), (10, 3)])
        self.assertEqual(
            revision_windows(rows, as_of=at(10), known_at=at(3)),
            (
                (1, "past", at(10)),
                (2, "future", None),
                (3, "active", at(30)),
            ),
        )
        self.assertEqual(
            revision_windows(rows, as_of=at(29), known_at=at(3)),
            (
                (1, "past", at(10)),
                (2, "future", None),
                (3, "active", at(30)),
            ),
        )

    def test_recorded_at_equal_known_at_is_allowed(self):
        rows = _rows([(2, 5)])
        self.assertEqual(
            revision_windows(rows, as_of=at(2), known_at=at(5)),
            ((1, "active", None),),
        )

    def test_as_of_after_known_at_still_projects(self):
        rows = _rows([(1, 1), (4, 2)])
        got = revision_windows(rows, as_of=at(4), known_at=at(2))
        self.assertEqual(got, ((1, "past", at(4)), (2, "active", None)))

    def test_output_follows_input_revision_order(self):
        rows = _rows([(5, 1), (1, 2), (9, 3), (5, 4)])
        got = revision_windows(rows, as_of=at(6), known_at=at(4))
        self.assertEqual([item[0] for item in got], [1, 2, 3, 4])
        self.assertEqual(
            got,
            (
                (1, "shadowed", None),
                (2, "past", at(5)),
                (3, "future", None),
                (4, "active", at(9)),
            ),
        )

    def test_exactly_one_active_on_or_after_earliest_start(self):
        rows = _rows([(0, 1), (5, 2), (5, 3), (2, 4), (9, 5)])
        known = at(5)
        for hour in range(-3, 14):
            got = revision_windows(rows, as_of=at(hour), known_at=known)
            active = [rev for rev, status, _end in got if status == "active"]
            if hour < 0:
                self.assertEqual(active, [])
            else:
                self.assertEqual(len(active), 1)
            self.assertEqual(got[1], (2, "shadowed", None))

    def test_projection_is_pure(self):
        rows = _rows([(1, 1), (1, 2), (3, 3)])
        first = revision_windows(rows, as_of=at(2), known_at=at(3))
        second = revision_windows(rows, as_of=at(2), known_at=at(3))
        self.assertEqual(first, second)
        self.assertEqual(rows, _rows([(1, 1), (1, 2), (3, 3)]))

    def test_max_rows_is_accepted(self):
        rows = _rows([(index, index) for index in range(1, 257)])
        got = revision_windows(rows, as_of=at(10), known_at=at(256))
        self.assertEqual(len(got), 256)
        self.assertEqual(got[0], (1, "past", at(2)))
        self.assertEqual(got[8], (9, "past", at(10)))
        self.assertEqual(got[9], (10, "active", at(11)))
        self.assertEqual(got[10], (11, "future", at(12)))
        self.assertEqual(got[255], (256, "future", None))
        self.assertEqual([status for _rev, status, _end in got].count("active"), 1)

    def test_over_max_rows_is_rejected(self):
        rows = _rows([(index, index) for index in range(1, 258)])
        with self.assertRaises(ValueError) as caught:
            revision_windows(rows, as_of=at(1), known_at=at(257))
        self.assertEqual(caught.exception.args, ("DECISION_UNAVAILABLE",))

    def test_revision_gaps_duplicates_and_order_are_rejected(self):
        valid_time = ((1, at(1), at(1)),)
        cases = [
            (),
            ((0, at(1), at(1)),),
            ((2, at(1), at(1)),),
            ((1, at(1), at(1)), (3, at(2), at(2))),
            ((1, at(1), at(1)), (2, at(2), at(2)), (2, at(3), at(3))),
            ((1, at(1), at(1)), (3, at(2), at(2)), (2, at(3), at(3))),
            ((1, at(1), at(1)), (2, at(2), at(2)), (4, at(3), at(3))),
            valid_time + ((True, at(2), at(2)),),
            ((True, at(1), at(1)),),
            ((False, at(0), at(0)),),
        ]
        for rows in cases:
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError) as caught:
                    revision_windows(rows, as_of=at(1), known_at=at(10))
                self.assertEqual(caught.exception.args, ("DECISION_UNAVAILABLE",))

    def test_invalid_shapes_and_types_are_rejected(self):
        good = (1, at(1), at(1))
        cases = [
            None,
            [good],
            "rows",
            (None,),
            (("1", at(1), at(1)),),
            ((1.0, at(1), at(1)),),
            ((1,),),
            ((1, at(1)),),
            ((1, at(1), at(1), at(1)),),
            ([1, at(1), at(1)],),
            ((1, at(1), at(1)), [2, at(2), at(2)]),
        ]

        class SubTuple(tuple):
            pass

        class SubInt(int):
            pass

        cases.append(SubTuple((good,)))
        cases.append((SubTuple(good),))
        cases.append(((SubInt(1), at(1), at(1)),))
        # A list of one valid row is already covered; keyword cutoffs use a valid row below.
        for rows in cases:
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError) as caught:
                    revision_windows(rows, as_of=at(1), known_at=at(1))
                self.assertEqual(caught.exception.args, ("DECISION_UNAVAILABLE",))

    def test_invalid_times_are_rejected(self):
        class SubDateTime(datetime):
            pass

        naive = datetime(2020, 1, 1)
        zoned = datetime(2020, 1, 1, tzinfo=timezone(timedelta(hours=1)))
        sub = SubDateTime(2020, 1, 1, tzinfo=UTC)
        valid = at(1)

        row_cases = [
            (((1, naive, valid),), valid, valid),
            (((1, zoned, valid),), valid, valid),
            (((1, sub, valid),), valid, valid),
            (((1, valid, naive),), valid, valid),
            (((1, valid, zoned),), valid, valid),
            (((1, valid, at(2)),), valid, at(1)),  # recorded_at > known_at
            (((1, valid, valid),), naive, valid),
            (((1, valid, valid),), zoned, valid),
            (((1, valid, valid),), sub, valid),
            (((1, valid, valid),), valid, naive),
            (((1, valid, valid),), valid, zoned),
            (((1, valid, valid),), valid, None),
            (((1, valid, valid),), None, valid),
            (((1, None, valid),), valid, valid),
            (((1, valid, None),), valid, valid),
        ]
        for rows, as_of, known_at in row_cases:
            with self.subTest(rows=rows, as_of=as_of, known_at=known_at):
                with self.assertRaises(ValueError) as caught:
                    revision_windows(rows, as_of=as_of, known_at=known_at)
                self.assertEqual(caught.exception.args, ("DECISION_UNAVAILABLE",))

        decreasing = (
            (1, at(1), at(2)),
            (2, at(2), at(1)),
        )
        equal_recorded = (
            (1, at(1), at(2)),
            (2, at(2), at(2)),
        )
        for rows in (decreasing, equal_recorded):
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError) as caught:
                    revision_windows(rows, as_of=at(2), known_at=at(2))
                self.assertEqual(caught.exception.args, ("DECISION_UNAVAILABLE",))

    def test_cutoffs_are_keyword_only(self):
        rows = _rows([(1, 1)])
        with self.assertRaises(TypeError):
            revision_windows(rows, at(1), at(1))


if __name__ == "__main__":
    unittest.main()
