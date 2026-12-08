"""E09 private arithmetic tests; synthetic data, no service integration."""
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


# Private T/C/P contracts. Expectations below use literals, path enumeration,
# transitive closure, and permutation search rather than the product algorithms.
from itertools import permutations, product
from importlib import import_module


class TupleSubclass(tuple):
    pass


VALID = ("instant", START, "instant", END)
OPEN_SYSTEM = ("instant", START, "unbounded", None)
UNKNOWN = ("unknown", None, "unknown", None)
DIAMOND = (("A", "B", "ab"), ("A", "C", "ac"),
           ("B", "D", "bd"), ("C", "D", "cd"))


class TestTemporalFilter(TestCase):
    def setUp(self):
        module = import_module("strata_memory.algorithms.temporal")
        self.assertTrue(hasattr(module, "_filter_temporal"), "T function missing")
        self.function = module._filter_temporal

    def call(self, rows=(("A", 1, VALID, OPEN_SYSTEM),), **changes):
        args = dict(rows=rows, as_of=MID, known_at=MID, max_rows=4096)
        args.update(changes)
        return self.function(**args)

    def invalid(self, code, **args):
        with self.assertRaises(ValueError) as caught:
            self.call(**args)
        self.assertEqual(str(caught.exception), code)

    def test_correction_and_append_only_rollback_half_open_system(self):
        rows = (("A", 1, VALID, ("instant", START, "instant", MID)),
                ("A", 2, ("instant", MID, "instant", END),
                 ("instant", MID, "instant", END)),
                ("A", 3, VALID, ("instant", END, "unbounded", None)))
        for at, expected in ((START, (("A", 1),)), (MID, ()), (END, (("A", 3),))):
            self.assertEqual(self.call(rows, as_of=START, known_at=at), ("complete", expected))
        self.assertEqual(self.call(rows, as_of=MID, known_at=MID), ("complete", (("A", 2),)))
        self.assertEqual(self.call(rows, as_of=END, known_at=END), ("complete", ()))

    def test_unknown_on_either_axis_outside_wins(self):
        outside = ("instant", END, "unbounded", None)
        for valid, system in ((UNKNOWN, outside), (outside, UNKNOWN)):
            self.assertEqual(self.call((("A", 1, valid, system),)), ("complete", ()))
        for valid, system in ((UNKNOWN, OPEN_SYSTEM), (VALID, UNKNOWN),
                              (VALID, ("unbounded", None, "unbounded", None))):
            self.assertEqual(self.call((("A", 1, valid, system),)), ("indeterminate", ()))
        for start, end in product(("instant", "unknown", "unbounded"), repeat=2):
            interval = (start, START if start == "instant" else None,
                        end, END if end == "instant" else None)
            expected = "indeterminate" if "unknown" in (start, end) else "complete"
            payload = () if expected == "indeterminate" else (("A", 1),)
            self.assertEqual(self.call((("A", 1, interval, OPEN_SYSTEM),)), (expected, payload))
        # Known end can exclude unknown start at the exact endpoint.
        self.assertEqual(self.call((("A", 1, ("unknown", None, "instant", MID), UNKNOWN),)),
                         ("complete", ()))

    def test_overlap_conflict_precedes_uncertainty_and_never_selects_latest(self):
        rows = (("A", 1, VALID, OPEN_SYSTEM), ("A", 2, VALID, OPEN_SYSTEM),
                ("B", 1, UNKNOWN, OPEN_SYSTEM))
        self.assertEqual(self.call(rows), ("conflict", ()))
        self.assertEqual(self.call((rows[0], rows[2])), ("indeterminate", ()))
        self.assertEqual(self.call((rows[0], ("B", 1, VALID, OPEN_SYSTEM))),
                         ("complete", (("A", 1), ("B", 1))))

    def test_empty_limits_and_time_equivalence(self):
        self.assertEqual(self.call((), max_rows=0), ("complete", ()))
        self.assertEqual(self.call(max_rows=1), ("complete", (("A", 1),)))
        self.invalid("INPUT_BUDGET", max_rows=0)
        rows = tuple((f"n{i:04}", 1, VALID, OPEN_SYSTEM) for i in range(4096))
        self.assertEqual(len(self.call(rows)[1]), 4096)
        self.invalid("INPUT_BUDGET", rows=rows + (rows[-1],))
        for offset in (-7, 8):
            zone = timezone(timedelta(hours=offset))
            self.assertEqual(self.call(as_of=MID.astimezone(zone), known_at=MID.astimezone(zone)),
                             ("complete", (("A", 1),)))

    def test_system_tag_matrix_and_no_external_state(self):
        rows = (("A", 1, VALID, OPEN_SYSTEM),)
        before = rows
        with patch("builtins.open", side_effect=AssertionError("file read")), \
                patch("os.open", side_effect=AssertionError("file read")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                patch("time.time", side_effect=AssertionError("implicit time")), \
                patch("time.monotonic", side_effect=AssertionError("implicit time")):
            for _ in range(3):
                self.assertEqual(self.call(rows), ("complete", (("A", 1),)))
        self.assertEqual(rows, before)
        for start, end in product(("instant", "unknown", "unbounded"), repeat=2):
            system = (start, START if start == "instant" else None,
                      end, END if end == "instant" else None)
            expected = (("complete", (("A", 1),)) if start == "instant" and end != "unknown"
                        else ("indeterminate", ()))
            self.assertEqual(self.call((("A", 1, VALID, system),)), expected)

    def test_type_order_interval_and_full_validation(self):
        for limit in (True, -1, 4097, 1.0, None):
            self.invalid("INVALID_LIMIT", max_rows=limit, rows=None)
        for rows in ([], iter(()), TupleSubclass(())):
            self.invalid("INVALID_TEMPORAL_INPUT", rows=rows)
        self.invalid("INVALID_POINT", rows=(), as_of=None)
        self.invalid("INVALID_POINT", rows=(), known_at=None)
        for key in ("", "a/b", "中", "x" * 65, StringSubclass("A"), 1):
            self.invalid("INVALID_TEMPORAL_INPUT", rows=((key, 1, VALID, OPEN_SYSTEM),))
        for rev in (True, 0, -1, 2**63, "1"):
            self.invalid("INVALID_TEMPORAL_INPUT", rows=(("A", rev, VALID, OPEN_SYSTEM),))
        row = ("A", 1, VALID, OPEN_SYSTEM)
        for rows in ((row, row), (("B", 1, VALID, OPEN_SYSTEM), row),
                     (["A", 1, VALID, OPEN_SYSTEM],), (("A", 1, [], OPEN_SYSTEM),)):
            self.invalid("INVALID_TEMPORAL_INPUT", rows=rows)
        self.invalid("INVALID_INTERVAL", rows=(("A", 1, VALID,
                     ("instant", END, "instant", START)),), as_of=END)
        self.invalid("INVALID_BOUND_KIND", rows=(row, ("B", 1,
                     ("secret", None, "unknown", None), OPEN_SYSTEM)))
        self.invalid("INVALID_BOUND_VALUE", rows=(("A", 1,
                     ("instant", None, "unbounded", None), OPEN_SYSTEM),))


class TestPrivateGraph(TestCase):
    def setUp(self):
        try:
            module = import_module("strata_memory.algorithms.graph")
        except ModuleNotFoundError:
            self.fail("C/P module missing")
        self.assertTrue(hasattr(module, "_dependency_closure"), "C function missing")
        self.assertTrue(hasattr(module, "_topology"), "P function missing")
        self.closure = module._dependency_closure
        self.topology = module._topology

    def c(self, **changes):
        args = dict(nodes=("A", "B", "C", "D"), edges=DIAMOND, seeds=("A",), complete=True,
                    max_input_nodes=4096, max_input_edges=16384,
                    max_nodes=4096, max_edges=16384, max_depth=4096)
        args.update(changes)
        return self.closure(**args)

    def p(self, **changes):
        args = dict(nodes=("A", "B", "C", "D"), edges=DIAMOND, complete=True,
                    relation="depends_on", projection="source_first",
                    max_input_nodes=4096, max_input_edges=16384)
        args.update(changes)
        return self.topology(**args)

    def invalid(self, function, code, **args):
        with self.assertRaises(ValueError) as caught:
            function(**args)
        self.assertEqual(str(caught.exception), code)

    def test_diamond_projection_and_shared_dependencies(self):
        self.assertEqual(self.c(), ("complete", ("A", "B", "C", "D"), ("ab", "ac", "bd", "cd")))
        self.assertEqual(self.p(), ("acyclic", ("A", "B", "C", "D")))
        self.assertEqual(self.p(projection="dependency_prerequisite_first"),
                         ("acyclic", ("D", "B", "C", "A")))
        self.assertEqual(self.c(seeds=("B", "C")), ("complete", ("B", "C", "D"), ("bd", "cd")))
        self.assertEqual(self.p(relation="supersedes"), ("acyclic", ("A", "B", "C", "D")))
        self.invalid(self.p, "INVALID_PROJECTION", relation="supersedes",
                     projection="dependency_prerequisite_first")

    def test_budget_boundaries_no_prefix_and_precedence(self):
        self.assertEqual(self.c(max_nodes=4, max_edges=4, max_depth=2)[0], "complete")
        for args, reason in ((dict(max_nodes=3), "node_budget"),
                             (dict(max_edges=3), "edge_budget"),
                             (dict(max_depth=1), "depth_budget"),
                             (dict(max_edges=0, max_nodes=1, max_depth=0), "edge_budget"),
                             (dict(max_nodes=1, max_depth=0), "depth_budget"),
                             (dict(seeds=("A", "B"), max_nodes=1), "node_budget")):
            self.assertEqual(self.c(**args), (reason, (), ()))
        self.assertEqual(self.c(seeds=(), max_nodes=0, max_edges=0, max_depth=0),
                         ("complete", (), ()))
        self.assertEqual(self.c(complete=False, max_nodes=0), ("incomplete", (), ()))
        self.assertEqual(self.c(seeds=(), complete=False), ("incomplete", (), ()))
        self.assertEqual(self.p(complete=False), ("indeterminate", ()))

    def test_parallel_edges_cycles_and_shortest_multiseed_depth(self):
        edges = (("A", "B", "ab1"), ("A", "B", "ab2"), ("B", "A", "ba"))
        self.assertEqual(self.c(nodes=("A", "B"), edges=edges, max_edges=3, max_depth=1),
                         ("complete", ("A", "B"), ("ab1", "ab2", "ba")))
        self.assertEqual(self.c(nodes=("A", "B"), edges=edges, max_edges=2),
                         ("edge_budget", (), ()))
        self.assertEqual(self.p(nodes=("A", "B"), edges=edges[:2]), ("acyclic", ("A", "B")))
        self.assertEqual(self.p(nodes=("A", "B"), edges=edges), ("cyclic", ()))
        # D is already a depth-zero seed; reaching it at the depth cap is harmless.
        self.assertEqual(self.c(seeds=("A", "D"), max_depth=1)[0], "complete")
        self.assertEqual(self.c(nodes=("A",), edges=(("A", "A", "loop"),), max_depth=0),
                         ("complete", ("A",), ("loop",)))
        self.assertEqual(self.p(nodes=("A",), edges=(("A", "A", "loop"),)), ("cyclic", ()))

    def test_batch_cycle_is_not_individual_edge_acceptance(self):
        for edge in (("A", "B", "ab"), ("B", "A", "ba")):
            self.assertEqual(self.p(nodes=("A", "B"), edges=(edge,))[0], "acyclic")
        self.assertEqual(self.p(nodes=("A", "B"), edges=(("A", "B", "ab"), ("B", "A", "ba"))),
                         ("cyclic", ()))
        self.assertEqual(self.p(nodes=("A", "B", "C"),
                               edges=(("B", "C", "bc"), ("C", "B", "cb"))), ("cyclic", ()))

    def test_empty_and_long_chain_no_recursion(self):
        self.assertEqual(self.p(nodes=(), edges=(), max_input_nodes=0, max_input_edges=0),
                         ("acyclic", ()))
        self.assertEqual(self.c(nodes=(), edges=(), seeds=(), max_input_nodes=0,
                                max_input_edges=0, max_nodes=0, max_edges=0, max_depth=0),
                         ("complete", (), ()))
        nodes = tuple(f"n{i:04}" for i in range(1501))
        edges = tuple((nodes[i], nodes[i+1], f"e{i:04}") for i in range(1500))
        self.assertEqual(self.p(nodes=nodes, edges=edges), ("acyclic", nodes))
        self.assertEqual(self.p(nodes=nodes, edges=edges, projection="dependency_prerequisite_first"),
                         ("acyclic", nodes[::-1]))
        self.assertEqual(self.c(nodes=nodes, edges=edges, seeds=(nodes[0],), max_depth=1500)[1], nodes)
        self.assertEqual(self.c(nodes=nodes, edges=edges, seeds=(nodes[0],), max_depth=1499),
                         ("depth_budget", (), ()))

    def test_validation_types_order_ids_references_and_limits(self):
        bad_graphs = [dict(nodes=["A"]), dict(nodes=TupleSubclass(("A",))),
                      dict(edges=iter(())), dict(edges=TupleSubclass(())),
                      dict(nodes=("B", "A")), dict(nodes=("A", "A")),
                      dict(edges=DIAMOND[::-1]), dict(edges=(DIAMOND[0], DIAMOND[0])),
                      dict(edges=(("A", "B", "same"), ("B", "C", "same"))),
                      dict(edges=(("A", "missing", "secret"),)),
                      dict(edges=(["A", "B", "ab"],)), dict(edges=(("A", "B"),))]
        for change in bad_graphs:
            for function in (self.c, self.p):
                self.invalid(function, "INVALID_GRAPH", **change)
        for key in ("", "中", "a/b", "x" * 65, StringSubclass("A"), True):
            self.invalid(self.p, "INVALID_GRAPH", nodes=(key,), edges=())
            self.invalid(self.p, "INVALID_GRAPH", edges=(("A", "B", key),))
        for name, bound in (("max_input_nodes", 4096), ("max_input_edges", 16384)):
            for bad in (True, -1, bound + 1, 1.0):
                for function in (self.c, self.p):
                    self.invalid(function, "INVALID_LIMIT", **{name: bad})
        for name, bound in (("max_nodes", 4096), ("max_edges", 16384), ("max_depth", 4096)):
            for bad in (True, -1, bound + 1, None):
                self.invalid(self.c, "INVALID_LIMIT", **{name: bad})
        for seeds in ([], TupleSubclass(()), ("missing",), ("B", "A"), ("A", "A")):
            self.invalid(self.c, "INVALID_GRAPH", seeds=seeds)
        self.invalid(self.c, "INPUT_BUDGET", seeds=("A",) * 4097)
        for function in (self.c, self.p):
            self.invalid(function, "INVALID_GRAPH", complete=1)
            self.invalid(function, "INPUT_BUDGET", max_input_nodes=3)
            self.invalid(function, "INPUT_BUDGET", max_input_edges=3)
            self.invalid(function, "INVALID_GRAPH", complete=False, edges=(("A", "missing", "x"),))
        self.invalid(self.p, "INVALID_RELATION", relation=StringSubclass("depends_on"))
        self.invalid(self.p, "INVALID_PROJECTION", projection="secret")
        self.invalid(self.p, "INVALID_LIMIT", max_input_nodes=False, relation="bad")
        # Reject oversized containers before inspecting invalid payloads.
        self.invalid(self.p, "INPUT_BUDGET", nodes=(None,) * 4097)
        self.invalid(self.p, "INPUT_BUDGET", edges=(None,) * 16385)

    def test_exact_hard_limits_allow_bounded_complete_graphs(self):
        nodes = tuple(f"n{i:04}" for i in range(4096))
        self.assertEqual(self.p(nodes=nodes, edges=()), ("acyclic", nodes))
        # The edge hard cap includes every parallel edge, not just new targets.
        edges = tuple(("A", "B", f"e{i:05}") for i in range(16384))
        self.assertEqual(self.p(nodes=("A", "B"), edges=edges), ("acyclic", ("A", "B")))
        self.assertEqual(self.c(nodes=("A", "B"), edges=edges, max_edges=16383),
                         ("edge_budget", (), ()))
        result = self.c(nodes=("A", "B"), edges=edges, max_edges=16384)
        self.assertEqual(result, ("complete", ("A", "B"), tuple(e[2] for e in edges)))

    def test_512_graphs_against_independent_oracles(self):
        nodes = ("A", "B", "C")
        possible = tuple(product(nodes, repeat=2))
        for mask in range(512):
            edges = tuple((a, b, a+b) for i, (a, b) in enumerate(possible) if mask & (1 << i))
            pairs = {(a, b) for a, b, _ in edges}
            reach = [[(a, b) in pairs for b in nodes] for a in nodes]
            for k in range(3):
                for i in range(3):
                    for j in range(3):
                        reach[i][j] = reach[i][j] or (reach[i][k] and reach[k][j])
            cyclic = any(reach[i][i] for i in range(3))
            for reverse in (False, True):
                constraints = {(b, a) if reverse else (a, b) for a, b in pairs}
                orders = [order for order in permutations(nodes)
                          if all(order.index(a) < order.index(b) for a, b in constraints)]
                expected = ("cyclic", ()) if cyclic else ("acyclic", min(orders))
                actual = self.p(nodes=nodes, edges=edges, projection=(
                    "dependency_prerequisite_first" if reverse else "source_first"))
                self.assertEqual(actual, expected, (mask, reverse))
            # Enumerate simple paths, not BFS/DFS, as an independent closure oracle.
            for seed in nodes:
                reachable = {seed}
                for length in (1, 2):
                    for tail in permutations(tuple(n for n in nodes if n != seed), length):
                        path = (seed,) + tail
                        if all(pair in pairs for pair in zip(path, path[1:])):
                            reachable.add(path[-1])
                expected_edges = tuple(sorted(e for a, _, e in edges if a in reachable))
                self.assertEqual(self.c(nodes=nodes, edges=edges, seeds=(seed,)),
                                 ("complete", tuple(sorted(reachable)), expected_edges), (mask, seed))

    def test_bounded_fixture_normalization_and_repeatability_without_io(self):
        # This local fixture is bounded; it is not a production snapshot builder.
        def normalized(ns, es):
            if len(ns) > 4096 or len(es) > 16384:
                raise ValueError("INPUT_BUDGET")
            return tuple(sorted(ns)), tuple(sorted(es))
        for perm in permutations(DIAMOND):
            nodes, edges = normalized(("D", "C", "B", "A"), perm)
            self.assertEqual(self.p(nodes=nodes, edges=edges,
                                   projection="dependency_prerequisite_first"),
                             ("acyclic", ("D", "B", "C", "A")))
        before = DIAMOND
        with patch("builtins.open", side_effect=AssertionError("file read")), \
                patch("os.open", side_effect=AssertionError("file read")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                patch("time.time", side_effect=AssertionError("implicit time")), \
                patch("time.monotonic", side_effect=AssertionError("implicit time")):
            for _ in range(3):
                self.assertEqual(self.c()[0], "complete")
                self.assertEqual(self.p(), ("acyclic", ("A", "B", "C", "D")))
        self.assertEqual(DIAMOND, before)
