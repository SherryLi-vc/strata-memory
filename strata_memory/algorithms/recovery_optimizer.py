"""Private, bounded integer selection. No authorization or recovery-pack semantics.

`eligible` is a synthetic mathematical input. Budget is net B; neither this
module nor a successful result proves a real tokenizer or delivery constraint.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass

_MAIN_STEPS = 90000
_FINAL_STEPS = 10000


@dataclass(frozen=True)
class _Candidate:
    id: str
    cost: int
    value: int
    dependencies: tuple[str, ...]
    coverage: tuple[str, ...]
    eligible: bool


@dataclass(frozen=True)
class _Selection:
    feasible: bool
    selected_ids: tuple[str, ...]
    dependency_order: tuple[str, ...]
    cost: int
    covered: tuple[str, ...]
    missing_required_ids: tuple[str, ...]
    missing_coverage: tuple[str, ...]
    stop_reason: str
    nonoptimal: bool = True


class _Rejected(Exception):
    pass


class _Meter:
    def __init__(self, limit):
        self.limit = limit
        self.used = 0

    def tick(self):
        if self.used >= self.limit:
            raise _Rejected("WORK_LIMIT")
        self.used += 1

    def walk(self, values):
        for value in values:
            self.tick()
            yield value


def _fail(reason, required=(), coverage=()):
    return _Selection(False, (), (), 0, (), tuple(sorted(required)), tuple(sorted(coverage)), reason)


def _identifier(value):
    return type(value) is str and 1 <= len(value) <= 128 and value.strip() == value and "\0" not in value


def _sequence(value, limit):
    if type(value) is not tuple:
        raise _Rejected("INVALID_INPUT")
    if len(value) > limit:
        raise _Rejected("INPUT_LIMIT")


def _ids(values, limit, meter):
    _sequence(values, limit)
    seen = set()
    for value in meter.walk(values):
        if not _identifier(value) or value in seen:
            raise _Rejected("INVALID_INPUT")
        seen.add(value)


def _inputs(candidates, required, coverage, conflicts, budget, meter):
    _sequence(candidates, 200)
    _sequence(conflicts, 1000)
    _ids(required, 200, meter)
    _ids(coverage, 200, meter)
    if type(budget) is not int or not 0 <= budget < 2**63:
        raise _Rejected("INVALID_INPUT")
    records = {}
    edges = memberships = 0
    for item in meter.walk(candidates):
        if type(item) is not _Candidate or not _identifier(item.id) or item.id in records:
            raise _Rejected("INVALID_INPUT")
        if (
            type(item.cost) is not int
            or not 0 <= item.cost < 2**63
            or type(item.value) is not int
            or not -(2**63) <= item.value < 2**63
            or type(item.eligible) is not bool
        ):
            raise _Rejected("INVALID_INPUT")
        # Check lengths before inspecting/copying any user-provided container.
        _sequence(item.dependencies, 200)
        _sequence(item.coverage, 1000)
        edges += len(item.dependencies)
        memberships += len(item.coverage)
        if edges > 1000 or memberships > 1000:
            raise _Rejected("INPUT_LIMIT")
        _ids(item.dependencies, 200, meter)
        _ids(item.coverage, 1000, meter)
        records[item.id] = item
    pairs = set()
    for pair in meter.walk(conflicts):
        if type(pair) is not tuple or len(pair) != 2:
            raise _Rejected("INVALID_INPUT")
        _ids(pair, 2, meter)
        if pair[0] not in records or pair[1] not in records:
            raise _Rejected("INVALID_INPUT")
        normalized = tuple(sorted(pair))
        if normalized in pairs:
            raise _Rejected("INVALID_INPUT")
        pairs.add(normalized)
    return records, tuple(sorted(pairs))


def _closure(roots, records, meter):
    """Iterative DFS; postorder heights measure longest paths through shared nodes."""
    color, height = {}, {}
    for root in meter.walk(sorted(roots)):
        stack = [(root, False)]
        while stack:
            meter.tick()  # node entry/exit, including already finished nodes
            key, exiting = stack.pop()
            if exiting:
                longest = 0
                for dep in meter.walk(records[key].dependencies):
                    longest = max(longest, 1 + height[dep])
                if longest > 32:
                    raise _Rejected("DEPTH_LIMIT")
                height[key] = longest
                color[key] = 2
                continue
            if color.get(key) == 2:
                continue
            if color.get(key) == 1:
                raise _Rejected("DEPENDENCY_CYCLE")
            if key not in records:
                raise _Rejected("DEPENDENCY_MISSING")
            item = records[key]
            if not item.eligible:
                raise _Rejected("REQUIRED_UNAVAILABLE")
            color[key] = 1
            stack.append((key, True))
            for dep in meter.walk(sorted(item.dependencies, reverse=True)):
                stack.append((dep, False))
    return set(meter.walk(color))


def _totals(selected, records, meter):
    cost = value = 0
    covered = set()
    for key in meter.walk(sorted(selected)):
        item = records[key]
        cost += item.cost
        value += item.value
        for ref in meter.walk(item.coverage):
            covered.add(ref)
    return cost, value, covered


def _conflict(selected, pairs, meter):
    for a, b in meter.walk(pairs):
        if a in selected and b in selected:
            return True
    return False


def _final(selected, records, pairs, required, coverage, budget, reason):
    """Separate reserved budget: recheck actual selected nodes and edges, not caches."""
    meter = _Meter(_FINAL_STEPS)
    try:
        for key in meter.walk(required):
            if key not in selected:
                raise _Rejected("FINAL_CHECK_FAILED")
        cost, _, covered = _totals(selected, records, meter)
        if cost > budget or _conflict(selected, pairs, meter):
            raise _Rejected("FINAL_CHECK_FAILED")
        for ref in meter.walk(coverage):
            if ref not in covered:
                raise _Rejected("FINAL_CHECK_FAILED")
        indegree, outward, height = {}, {}, {}
        for key in meter.walk(sorted(selected)):
            indegree[key] = 0
            outward[key] = []
            height[key] = 0
        for key in meter.walk(sorted(selected)):
            if not records[key].eligible:
                raise _Rejected("FINAL_CHECK_FAILED")
            for dep in meter.walk(records[key].dependencies):
                if dep not in selected:
                    raise _Rejected("FINAL_CHECK_FAILED")
                # Original key -> dep becomes dep -> key for prerequisite-first output.
                outward[dep].append(key)
                indegree[key] += 1
        ready = []
        for key in meter.walk(sorted(selected)):
            if not indegree[key]:
                heapq.heappush(ready, key)
        order = []
        while ready:
            meter.tick()
            key = heapq.heappop(ready)
            order.append(key)
            for target in meter.walk(outward[key]):
                height[target] = max(height[target], height[key] + 1)
                if height[target] > 32:
                    raise _Rejected("FINAL_CHECK_FAILED")
                indegree[target] -= 1
                if not indegree[target]:
                    heapq.heappush(ready, target)
        if len(order) != len(selected):
            raise _Rejected("FINAL_CHECK_FAILED")
        return _Selection(True, tuple(sorted(selected)), tuple(order), cost, tuple(sorted(covered)), (), (), reason)
    except _Rejected as error:
        return _fail(str(error), required, coverage)


def _select_budget(candidates, *, required, required_coverage, conflicts, budget):
    """Select feasible synthetic IDs under net integer B; never certifies optimality."""
    meter = _Meter(_MAIN_STEPS)
    try:
        records, pairs = _inputs(candidates, required, required_coverage, conflicts, budget, meter)
    except _Rejected as error:
        return _fail(str(error))
    try:
        selected = _closure(required, records, meter)
        cost, _, covered = _totals(selected, records, meter)
        if _conflict(selected, pairs, meter):
            raise _Rejected("CONFLICT")
        if cost > budget:
            raise _Rejected("BUDGET_EXCEEDED")
        for ref in meter.walk(required_coverage):
            if ref not in covered:
                raise _Rejected("COVERAGE_MISSING")
    except _Rejected as error:
        return _fail(str(error), required, required_coverage)

    reason = "ITERATION_LIMIT"
    try:
        for _ in range(200):
            best = None
            for key in meter.walk(sorted(records)):
                if key in selected:
                    continue
                meter.tick()  # scoring candidate
                try:
                    closure = _closure((key,), records, meter)
                except _Rejected as error:
                    if str(error) == "WORK_LIMIT":
                        raise
                    # Bad optional closure is excluded, never partially accepted.
                    continue
                bundle = {ref for ref in meter.walk(sorted(closure)) if ref not in selected}
                addition_cost, value, _ = _totals(bundle, records, meter)
                if value <= 0 or cost + addition_cost > budget:
                    continue
                combined = set(meter.walk(sorted(selected)))
                for ref in meter.walk(sorted(bundle)):
                    combined.add(ref)
                if _conflict(combined, pairs, meter):
                    continue
                # Ascending root order resolves equal ratios; no floating point scores.
                better = best is None
                if best is not None:
                    _, previous_cost, previous_value = best
                    better = (addition_cost == 0 and previous_cost != 0) or (
                        addition_cost != 0
                        and previous_cost != 0
                        and value * previous_cost > previous_value * addition_cost
                    )
                if better:
                    best = (combined, addition_cost, value)
            if best is None:
                reason = "NO_IMPROVEMENT"
                break
            selected, addition_cost, _ = best
            cost += addition_cost
    except _Rejected as error:
        reason = str(error)
    return _final(selected, records, pairs, required, required_coverage, budget, reason)


def _packet_order(features, task, goal, *, pinned):
    """Exact priority over indivisible references, independent of serialized cost.

    A caller tests whole packets in this order. BPE costs need not be additive
    or even monotonic, so no subset can be pruned on estimated token cost.
    """
    from fractions import Fraction
    from itertools import combinations, product

    if type(features) is not tuple or len(features) > 3 or type(pinned) is not bool or (pinned and not features):
        raise ValueError("INVALID_REFERENCES")
    if any(type(group) is not frozenset for group in (*features, task, goal)):
        raise ValueError("INVALID_FEATURES")

    def priority(bits):
        selected = [terms for terms, keep in zip(features, bits, strict=True) if keep]
        terms = frozenset().union(*selected)
        overlap = sum(Fraction(len(a & b), max(1, len(a | b))) for a, b in combinations(selected, 2))
        return len(terms & task), len(terms & goal), len(selected), -overlap, bits

    subsets = (bits for bits in product((True, False), repeat=len(features)) if not pinned or bits[0])
    return tuple(sorted(subsets, key=priority, reverse=True))
