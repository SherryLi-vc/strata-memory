"""Private arithmetic tests; no actual authorization, tokenizer or delivery."""

import json
import random
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from strata_memory.algorithms import recovery_optimizer as opt


def C(key, cost=1, value=1, deps=(), cover=(), eligible=True):
    return opt._Candidate(key, cost, value, deps, cover, eligible)


def run(items=(), required=(), coverage=(), conflicts=(), budget=100):
    return opt._select_budget(items, required=required, required_coverage=coverage, conflicts=conflicts, budget=budget)


def exhaustive(items, required, coverage, conflicts, budget):
    """Independent subset + transitive matrix oracle, never calls product helpers."""
    feasible = {}
    for mask in range(1 << len(items)):
        selected = [item for i, item in enumerate(items) if mask & (1 << i)]
        ids = {item.id for item in selected}
        if not set(required) <= ids or any(not item.eligible for item in selected):
            continue
        if any(not set(item.dependencies) <= ids for item in selected):
            continue
        if any(set(pair) <= ids for pair in conflicts):
            continue
        covered = set().union(*(set(item.coverage) for item in selected))
        if not set(coverage) <= covered or sum(item.cost for item in selected) > budget:
            continue
        index = {item.id: i for i, item in enumerate(selected)}
        lengths = [[-1] * len(selected) for _ in selected]
        for item in selected:
            for dep in item.dependencies:
                lengths[index[item.id]][index[dep]] = 1
        for k in range(len(selected)):
            for i in range(len(selected)):
                for j in range(len(selected)):
                    if lengths[i][k] >= 0 and lengths[k][j] >= 0:
                        lengths[i][j] = max(lengths[i][j], lengths[i][k] + lengths[k][j])
        if any(lengths[i][i] >= 0 for i in range(len(selected))):
            continue
        if any(length > 32 for row in lengths for length in row):
            continue
        feasible[tuple(sorted(ids))] = sum(item.value for item in selected)
    return feasible


class SelectionTests(unittest.TestCase):
    def test_fixture_feasibility_and_optimum_gap(self):
        data = json.loads((Path(__file__).parents[1] / "docs/设计/E10/fixtures.json").read_text())
        gaps = {}
        for case in data["cases"]:
            items = tuple(
                C(x["id"], x["cost"], x["value"], tuple(x["dependencies"]), tuple(x["coverage"]), x["eligible"])
                for x in case["items"]
            )
            args = (
                tuple(case["required"]),
                tuple(case["required_coverage"]),
                tuple(tuple(p) for p in case["conflicts"]),
                case["budget"],
            )
            feasible = exhaustive(items, *args)
            result = run(items, *args)
            self.assertEqual(result.feasible, bool(feasible), case["name"])
            if result.feasible:
                self.assertIn(result.selected_ids, feasible)
                gaps[case["name"]] = max(feasible.values()) - feasible[result.selected_ids]
        self.assertEqual(gaps["greedy_counterexample"], 1)
        print("FIXTURE_OPTIMUM_GAPS=" + json.dumps(gaps, sort_keys=True))

    def test_optional_failures_and_required_failures(self):
        for bad in [(C("X", deps=("Y",)), C("Y", deps=("X",))), (C("X", deps=("absent",)),), (C("X", eligible=False),)]:
            result = run((C("A"),) + bad, ("A",))
            self.assertTrue(result.feasible)
            self.assertEqual(result.selected_ids, ("A",))
            result = run((C("A", deps=("X",)),) + bad, ("A",))
            self.assertFalse(result.feasible)
            self.assertEqual(result.selected_ids, ())
        self.assertTrue(run((C("X", deps=("X",)),)).feasible)
        self.assertFalse(run((), ("missing",)).feasible)

    def test_diamond_shared_cost_and_negative_required(self):
        items = (C("A", deps=("B", "C")), C("B", deps=("D",)), C("C", deps=("D",)), C("D", value=-50))
        result = run(items, ("A",), budget=4)
        self.assertTrue(result.feasible)
        self.assertEqual(result.cost, 4)
        self.assertEqual(result.dependency_order, ("D", "B", "C", "A"))
        self.assertFalse(run(items, ("A",), budget=3).feasible)

    def test_longest_shared_dag_depth(self):
        # A direct edge visits Z first; a later path to that same Z is longer.
        for edges in (32, 33):
            items = [C("root", deps=("Z", "n01"))]
            items += [C("n%02d" % i, deps=(("Z" if i == edges - 1 else "n%02d" % (i + 1)),)) for i in range(1, edges)]
            items += [C("Z")]
            result = run(tuple(items), ("root",), budget=100)
            self.assertEqual(result.feasible, edges == 32)
            if edges == 33:
                self.assertEqual(result.stop_reason, "DEPTH_LIMIT")

    def test_zero_cost_ties_and_coverage(self):
        result = run((C("b", 1, 1), C("a", 1, 1), C("z", 0, 3)), budget=1)
        self.assertEqual(result.selected_ids, ("a", "z"))
        self.assertFalse(run((C("a", cover=("req",)),), coverage=("req",)).feasible)
        self.assertTrue(run((C("a", value=0, cover=("req",)),), ("a",), ("req",)).feasible)
        self.assertTrue(run().feasible)
        self.assertTrue(run().nonoptimal)

    def test_input_rejection(self):
        for items in [
            [C("a")],
            iter(()),
            (C("a"), C("a")),
            (C(" bad"),),
            (C("a", cost=True),),
            (C("a", cost=-1),),
            (C("a", value=2**63),),
            (C("a", deps=["b"]),),
            (C("a", deps=("b", "b")),),
            (C("a", cover=("r", "r")),),
            (C("a", eligible=1),),
            (C("a", cost=2**63),),
            (C("a", value=-(2**63) - 1),),
            (C("a\0"),),
            (C("a" * 129),),
        ]:
            self.assertEqual(run(items).stop_reason, "INVALID_INPUT")
        for budget in (True, -1, 2**63, float("nan"), 1.0):
            self.assertEqual(run(budget=budget).stop_reason, "INVALID_INPUT")
        for required in (["a"], ("a", "a"), ("",)):
            self.assertEqual(run((C("a"),), required).stop_reason, "INVALID_INPUT")
        for pairs in ((("a", "a"),), (("a", "b"), ("b", "a")), (("a", "missing"),)):
            self.assertEqual(run((C("a"), C("b")), conflicts=pairs).stop_reason, "INVALID_INPUT")
        with self.assertRaises(FrozenInstanceError):
            C("a").cost = 5

    def test_input_limits(self):
        self.assertEqual(run(tuple(C(str(i)) for i in range(201))).stop_reason, "INPUT_LIMIT")
        self.assertTrue(run(tuple(C(str(i), value=0) for i in range(200))).feasible)
        items = tuple(C(str(i), deps=tuple(str(j) for j in range(200))) for i in range(6))
        self.assertEqual(run(items).stop_reason, "INPUT_LIMIT")
        items = tuple(C(str(i), cover=tuple(str(j) for j in range(200))) for i in range(6))
        self.assertEqual(run(items).stop_reason, "INPUT_LIMIT")
        self.assertEqual(run((), required=tuple(str(i) for i in range(201))).stop_reason, "INPUT_LIMIT")

    def test_work_exhaustion_and_final_reserve(self):
        with patch.object(opt, "_MAIN_STEPS", 1):
            self.assertEqual(run((C("a"),), ("a",)).stop_reason, "WORK_LIMIT")
        with patch.object(opt, "_FINAL_STEPS", 0):
            result = run((C("a"),), ("a",))
            self.assertFalse(result.feasible)
            self.assertEqual(result.stop_reason, "WORK_LIMIT")
        # With an artificial internal low limit, only the validated mandatory set survives.
        with patch.object(opt, "_MAIN_STEPS", 40):
            result = run((C("a"), C("b", deps=("a",)), C("c", deps=("a",))), ("a",))
            self.assertTrue(result.feasible)
            self.assertEqual(result.stop_reason, "WORK_LIMIT")
            self.assertIn("a", result.selected_ids)
        meters = []
        original = opt._Meter

        class Observed(original):
            def __init__(self, limit):
                super().__init__(limit)
                meters.append(self)

        dense = tuple(C(str(i), value=1) for i in range(200))
        with patch.object(opt, "_Meter", Observed):
            result = run(dense, budget=200)
        self.assertTrue(result.feasible)
        self.assertEqual(result.stop_reason, "WORK_LIMIT")
        self.assertLessEqual(sum(m.used for m in meters), 100000)

    def test_all_three_node_graphs_against_matrix_oracle(self):
        # Includes every self-loop and cycle, with mandatory and optional contexts.
        edges = [(i, j) for i in range(3) for j in range(3)]
        for mask in range(1 << len(edges)):
            items = tuple(
                C(str(i), deps=tuple(str(j) for k, (src, j) in enumerate(edges) if src == i and mask & (1 << k)))
                for i in range(3)
            )
            for required in ((), ("0",)):
                feasible = exhaustive(items, required, (), (), 3)
                result = run(items, required, budget=3)
                self.assertEqual(result.feasible, bool(feasible), (mask, required))
                if result.feasible:
                    self.assertIn(result.selected_ids, feasible, (mask, required))

    def test_exact_collection_caps_and_final_recheck(self):
        items = tuple(C(str(i), value=0, cover=tuple("r" + str(j) for j in range(200))) for i in range(5))
        self.assertTrue(run(items, tuple(str(i) for i in range(5))).feasible)
        edges = tuple(C(str(i), value=0, deps=tuple(str(j) for j in range(200))) for i in range(5)) + tuple(
            C(str(i), value=0) for i in range(5, 200)
        )
        self.assertTrue(run(edges).feasible)  # 1000 legal edges, optional cycles excluded
        items = tuple(C(str(i), value=0) for i in range(46))
        pairs = tuple((str(i), str(j)) for i in range(46) for j in range(i + 1, 46))
        self.assertTrue(run(items, conflicts=pairs[:1000]).feasible)
        self.assertEqual(run(items, conflicts=pairs[:1001]).stop_reason, "INPUT_LIMIT")
        self.assertEqual(run(coverage=tuple(str(i) for i in range(201))).stop_reason, "INPUT_LIMIT")
        self.assertEqual(run((C("a", deps=tuple(str(i) for i in range(201))),)).stop_reason, "INPUT_LIMIT")
        # Corrupt intermediate selections never bypass the separately budgeted final guard.
        scenarios = [
            ({"a"}, {"a": C("a", deps=("b",))}, (), (), (), 10),
            ({"a"}, {"a": C("a", eligible=False)}, (), (), (), 10),
            ({"a"}, {"a": C("a")}, (), (), (), 0),
            ({"a"}, {"a": C("a")}, (), ("b",), (), 10),
            ({"a"}, {"a": C("a")}, (), (), ("r",), 10),
            ({"a"}, {"a": C("a", deps=("a",))}, (), (), (), 10),
            ({"a", "b"}, {"a": C("a"), "b": C("b")}, (("a", "b"),), (), (), 10),
        ]
        for args in scenarios:
            self.assertFalse(opt._final(*args, "NO_IMPROVEMENT").feasible)

    def test_random_feasibility_and_permutation(self):
        rng = random.Random(20261208)
        for _ in range(70):
            n = rng.randint(1, 7)
            items = tuple(
                C(
                    str(i),
                    rng.randrange(4),
                    rng.randrange(-2, 6),
                    tuple(str(j) for j in range(n) if rng.random() < 0.13),
                    eligible=rng.random() > 0.1,
                )
                for i in range(n)
            )
            required = ("0",) if rng.random() < 0.5 else ()
            pairs = tuple((str(i), str(j)) for i in range(n) for j in range(i + 1, n) if rng.random() < 0.1)
            budget = rng.randrange(12)
            feasible = exhaustive(items, required, (), pairs, budget)
            result = run(items, required, (), pairs, budget)
            if result.feasible:
                self.assertIn(result.selected_ids, feasible)
                pos = {k: i for i, k in enumerate(result.dependency_order)}
                for item in items:
                    if item.id in pos:
                        for dep in item.dependencies:
                            self.assertLess(pos[dep], pos[item.id])
            else:
                self.assertFalse(feasible)
            self.assertEqual(result, run(tuple(reversed(items)), required, (), tuple(reversed(pairs)), budget))
