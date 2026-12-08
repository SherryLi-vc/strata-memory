"""E09-A scalar interval tests; no graph, identity, or service integration."""
from datetime import datetime, timedelta, timezone, tzinfo
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from strata_memory.algorithms.temporal import interval_relation

UTC = timezone.utc
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 3, tzinfo=UTC)
MID = datetime(2026, 1, 2, tzinfo=UTC)


class StringSubclass(str):
    pass


class DatetimeSubclass(datetime):
    pass


class TrapTimezone(tzinfo):
    def utcoffset(self, dt):
        raise AssertionError("untrusted timezone callback must not run")


class TestIntervalRelation(TestCase):
    def call(self, **changes):
        args = dict(start_kind="instant", start_value=START,
                    end_kind="instant", end_value=END, point=MID)
        args.update(changes)
        return interval_relation(**args)

    def assert_invalid(self, code, **changes):
        with self.assertRaises(ValueError) as raised:
            self.call(**changes)
        self.assertEqual(str(raised.exception), code)

    def test_all_nine_tag_combinations(self):
        # Literal expectations: unknown never silently means an open boundary.
        cases = [
            ("instant", "instant", "contains"),
            ("instant", "unbounded", "contains"),
            ("instant", "unknown", "indeterminate"),
            ("unbounded", "instant", "contains"),
            ("unbounded", "unbounded", "contains"),
            ("unbounded", "unknown", "indeterminate"),
            ("unknown", "instant", "indeterminate"),
            ("unknown", "unbounded", "indeterminate"),
            ("unknown", "unknown", "indeterminate"),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                self.assertEqual(self.call(start_kind=start, end_kind=end,
                                           start_value=START if start == "instant" else None,
                                           end_value=END if end == "instant" else None), expected)

    def test_half_open_microsecond_boundaries(self):
        for point, expected in [
            (START - timedelta(microseconds=1), "outside"),
            (START, "contains"), (MID, "contains"),
            (END - timedelta(microseconds=1), "contains"),
            (END, "outside"), (END + timedelta(microseconds=1), "outside"),
        ]:
            with self.subTest(point=point):
                self.assertEqual(self.call(point=point), expected)

    def test_known_boundary_can_exclude_despite_unknown_other_end(self):
        cases = [
            (dict(start_kind="unknown", start_value=None, point=END), "outside"),
            (dict(start_kind="unknown", start_value=None, point=MID), "indeterminate"),
            (dict(end_kind="unknown", end_value=None, point=START), "indeterminate"),
            (dict(end_kind="unknown", end_value=None,
                  point=START - timedelta(microseconds=1)), "outside"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(self.call(**args), expected)

    def test_offset_equivalence_and_normalized_order(self):
        for hours in (-7, 8):
            zone = timezone(timedelta(hours=hours))
            with self.subTest(hours=hours):
                self.assertEqual(self.call(start_value=START.astimezone(zone),
                                           end_value=END.astimezone(zone), point=START), "contains")
                self.assertEqual(self.call(point=END.astimezone(zone)), "outside")
        # Local wall clocks are not the ordering: 01:00+02 is before 00:00 UTC.
        self.assertEqual(self.call(start_value=datetime(2026, 1, 1, 1,
                                                       tzinfo=timezone(timedelta(hours=2))),
                                   end_value=START, point=START), "outside")
        self.assert_invalid("INVALID_INTERVAL", start_value=START,
                            end_value=START.astimezone(timezone(timedelta(hours=8))))

    def test_invalid_kind_and_payload_matrix(self):
        for side in ("start", "end"):
            for kind in (None, True, 1, [], "secret-invalid-tag", StringSubclass("instant")):
                with self.subTest(side=side, kind=kind):
                    self.assert_invalid("INVALID_BOUND_KIND", **{side + "_kind": kind})
            for value in (None, True, 0, "secret-date", START.replace(tzinfo=None),
                          DatetimeSubclass(2026, 1, 1, tzinfo=UTC),
                          START.replace(tzinfo=ZoneInfo("UTC")),
                          START.replace(tzinfo=TrapTimezone())):
                with self.subTest(side=side, value_type=type(value).__name__):
                    self.assert_invalid("INVALID_BOUND_VALUE", **{side + "_value": value})
            for kind in ("unknown", "unbounded"):
                for value in (START, False, 0, "secret-date"):
                    with self.subTest(side=side, kind=kind, value_type=type(value).__name__):
                        self.assert_invalid("INVALID_BOUND_VALUE",
                                            **{side + "_kind": kind, side + "_value": value})

    def test_invalid_points(self):
        for point in (None, True, 0, "secret-point", MID.replace(tzinfo=None),
                      DatetimeSubclass(2026, 1, 2, tzinfo=UTC),
                      MID.replace(tzinfo=TrapTimezone()), MID.replace(tzinfo=ZoneInfo("UTC"))):
            with self.subTest(point_type=type(point).__name__):
                self.assert_invalid("INVALID_POINT", point=point)

    def test_normalization_overflow_and_utc_extremes(self):
        low = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
        high = datetime.max.replace(tzinfo=timezone(timedelta(hours=-1)))
        for extreme in (low, high):
            for side in ("start", "end"):
                with self.subTest(extreme=extreme, side=side):
                    self.assert_invalid("INVALID_BOUND_VALUE", **{side + "_value": extreme})
            self.assert_invalid("INVALID_POINT", point=extreme)
        for point in (datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)):
            self.assertEqual(self.call(start_kind="unbounded", start_value=None,
                                       end_kind="unbounded", end_value=None, point=point), "contains")

    def test_invalid_interval_and_validation_precedence(self):
        self.assert_invalid("INVALID_INTERVAL", end_value=START)
        self.assert_invalid("INVALID_INTERVAL", end_value=START - timedelta(microseconds=1))
        self.assert_invalid("INVALID_BOUND_KIND", start_value=None, end_kind="invalid", point=None)
        self.assert_invalid("INVALID_BOUND_VALUE", end_value=None, point=None)
        # Validate both bounds even when the first one already excludes point.
        self.assert_invalid("INVALID_BOUND_VALUE", point=START - timedelta(days=1), end_value=None)
        overflow = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
        self.assert_invalid("INVALID_POINT", start_value=overflow, point=None)
        self.assert_invalid("INVALID_BOUND_VALUE", start_value=overflow,
                            point=datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))))
        self.assert_invalid("INVALID_POINT", start_value=END, end_value=START,
                            point=datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))))

    def test_real_module_calls_are_repeatable_and_do_not_read_external_state(self):
        import strata_memory.algorithms.temporal as module

        # Import occurred normally above. Guard external state during actual calls.
        args = dict(start_kind="instant", start_value=START,
                    end_kind="instant", end_value=END, point=MID)
        before = args.copy()
        with patch("builtins.open", side_effect=AssertionError("file read")), \
                patch("os.open", side_effect=AssertionError("file read")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                patch("time.time", side_effect=AssertionError("implicit time")), \
                patch("time.monotonic", side_effect=AssertionError("implicit time")):
            for _ in range(3):
                self.assertEqual(module.interval_relation(**args), "contains")
        self.assertEqual(args, before)
