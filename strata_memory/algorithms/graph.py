"""Bounded synthetic graph arithmetic, with no snapshot or authority claims."""

from collections import deque
from heapq import heapify, heappop, heappush


def _check_limit(value: int, maximum: int) -> None:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("INVALID_LIMIT")


def _check_id(value: str) -> None:
    if (type(value) is not str or not 1 <= len(value) <= 64
            or any(not ("a" <= c <= "z" or "A" <= c <= "Z"
                       or "0" <= c <= "9" or c in "_-.") for c in value)):
        raise ValueError("INVALID_GRAPH")


def _check_graph(nodes: tuple, edges: tuple, max_input_nodes: int,
                 max_input_edges: int) -> set:
    # Reject oversized or callback-bearing containers before materialization.
    if type(nodes) is not tuple or type(edges) is not tuple:
        raise ValueError("INVALID_GRAPH")
    if len(nodes) > max_input_nodes or len(edges) > max_input_edges:
        raise ValueError("INPUT_BUDGET")
    previous = None
    for node in nodes:
        _check_id(node)
        if previous is not None and node <= previous:
            raise ValueError("INVALID_GRAPH")
        previous = node
    node_set = set(nodes)
    edge_ids = set()
    previous = None
    for edge in edges:
        if type(edge) is not tuple or len(edge) != 3:
            raise ValueError("INVALID_GRAPH")
        for value in edge:
            _check_id(value)
        if (previous is not None and edge <= previous) or edge[2] in edge_ids:
            raise ValueError("INVALID_GRAPH")
        previous = edge
        edge_ids.add(edge[2])
    # Reference validation follows shape validation of all edges.
    for source, target, _ in edges:
        if source not in node_set or target not in node_set:
            raise ValueError("INVALID_GRAPH")
    return node_set


def _adjacency(nodes: tuple, edges: tuple, reverse: bool = False) -> dict:
    result = {node: [] for node in nodes}
    for source, target, edge_id in edges:
        if reverse:
            source, target = target, source
        result[source].append((target, edge_id))
    return result


def _dependency_closure(
    *, nodes: tuple, edges: tuple, seeds: tuple, complete: bool,
    max_input_nodes: int, max_input_edges: int,
    max_nodes: int, max_edges: int, max_depth: int,
) -> tuple[str, tuple, tuple]:
    """Return the whole required closure or an empty failure, never a prefix."""
    for value, maximum in ((max_input_nodes, 4096), (max_input_edges, 16384),
                           (max_nodes, 4096), (max_edges, 16384), (max_depth, 4096)):
        _check_limit(value, maximum)
    if type(complete) is not bool:
        raise ValueError("INVALID_GRAPH")
    if type(seeds) is not tuple:
        raise ValueError("INVALID_GRAPH")
    if len(seeds) > max_input_nodes:
        raise ValueError("INPUT_BUDGET")
    node_set = _check_graph(nodes, edges, max_input_nodes, max_input_edges)
    previous = None
    for seed in seeds:
        _check_id(seed)
        if (previous is not None and seed <= previous) or seed not in node_set:
            raise ValueError("INVALID_GRAPH")
        previous = seed
    if not complete:
        return "incomplete", (), ()
    if len(seeds) > max_nodes:
        return "node_budget", (), ()

    adjacency = _adjacency(nodes, edges)
    visited = set(seeds)
    queue = deque((seed, 0) for seed in seeds)
    edge_ids = []
    while queue:
        source, depth = queue.popleft()
        for target, edge_id in adjacency[source]:
            # Charge every examined edge, including parallel and back edges.
            if len(edge_ids) >= max_edges:
                return "edge_budget", (), ()
            edge_ids.append(edge_id)
            if target in visited:
                continue
            if depth + 1 > max_depth:
                return "depth_budget", (), ()
            if len(visited) >= max_nodes:
                return "node_budget", (), ()
            visited.add(target)
            queue.append((target, depth + 1))
    return "complete", tuple(sorted(visited)), tuple(sorted(edge_ids))


def _topology(
    *, nodes: tuple, edges: tuple, complete: bool, relation: str, projection: str,
    max_input_nodes: int, max_input_edges: int,
) -> tuple[str, tuple]:
    """Stable Kahn order and cycle conclusion for one bounded relation domain."""
    _check_limit(max_input_nodes, 4096)
    _check_limit(max_input_edges, 16384)
    if type(relation) is not str or relation not in ("depends_on", "supersedes"):
        raise ValueError("INVALID_RELATION")
    if (type(projection) is not str
            or projection not in ("source_first", "dependency_prerequisite_first")
            or projection == "dependency_prerequisite_first" and relation != "depends_on"):
        raise ValueError("INVALID_PROJECTION")
    if type(complete) is not bool:
        raise ValueError("INVALID_GRAPH")
    _check_graph(nodes, edges, max_input_nodes, max_input_edges)
    if not complete:
        return "indeterminate", ()

    reverse = projection == "dependency_prerequisite_first"
    adjacency = _adjacency(nodes, edges, reverse)
    indegree = {node: 0 for node in nodes}
    for source, target, _ in edges:
        indegree[source if reverse else target] += 1
    ready = [node for node in nodes if indegree[node] == 0]
    heapify(ready)
    order = []
    while ready:
        source = heappop(ready)
        order.append(source)
        for target, _ in adjacency[source]:
            # Match each edge's increment, including distinct parallel edges.
            indegree[target] -= 1
            if indegree[target] == 0:
                heappush(ready, target)
    if len(order) != len(nodes):
        return "cyclic", ()
    return "acyclic", tuple(order)
