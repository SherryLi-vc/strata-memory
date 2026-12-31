"""Bounded synthetic graph arithmetic, with no snapshot or authority claims."""

import sqlite3
from collections import deque
from datetime import datetime, timezone
from heapq import heapify, heappop, heappush

from . import contracts


def _check_limit(value: int, maximum: int) -> None:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("INVALID_LIMIT")


def _check_id(value: str) -> None:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 64
        or any(not ("a" <= c <= "z" or "A" <= c <= "Z" or "0" <= c <= "9" or c in "_-.") for c in value)
    ):
        raise ValueError("INVALID_GRAPH")


def _check_graph(nodes: tuple, edges: tuple, max_input_nodes: int, max_input_edges: int) -> set:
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
    *,
    nodes: tuple,
    edges: tuple,
    seeds: tuple,
    complete: bool,
    max_input_nodes: int,
    max_input_edges: int,
    max_nodes: int,
    max_edges: int,
    max_depth: int,
) -> tuple[str, tuple, tuple]:
    """Return the whole required closure or an empty failure, never a prefix."""
    for value, maximum in (
        (max_input_nodes, 4096),
        (max_input_edges, 16384),
        (max_nodes, 4096),
        (max_edges, 16384),
        (max_depth, 4096),
    ):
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
    *,
    nodes: tuple,
    edges: tuple,
    complete: bool,
    relation: str,
    projection: str,
    max_input_nodes: int,
    max_input_edges: int,
) -> tuple[str, tuple]:
    """Stable Kahn order and cycle conclusion for one bounded relation domain."""
    _check_limit(max_input_nodes, 4096)
    _check_limit(max_input_edges, 16384)
    if type(relation) is not str or relation not in ("depends_on", "supersedes"):
        raise ValueError("INVALID_RELATION")
    if (
        type(projection) is not str
        or projection not in ("source_first", "dependency_prerequisite_first")
        or projection == "dependency_prerequisite_first"
        and relation != "depends_on"
    ):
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


_DECISION_CODES = frozenset(
    (
        "DECISION_CONFLICT",
        "DECISION_BUDGET",
        "DECISION_GAP",
        "DECISION_UNAVAILABLE",
    )
)
_DECISION_MAX_VERSIONS = 4096
_DECISION_MAX_DEPENDENCIES = 16384
_DECISION_META = "strata_decision_meta"
_DECISION_REVISIONS = "strata_decision_revisions"
_DECISION_DEPENDENCIES = "strata_decision_dependencies"
_DECISION_SCHEMA = (
    (
        _DECISION_META,
        "CREATE TABLE strata_decision_meta ("
        "singleton INTEGER PRIMARY KEY CHECK (singleton = 0), "
        "tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, binding_id TEXT NOT NULL, "
        "project_id TEXT NOT NULL, memory_space_id TEXT NOT NULL, module_id TEXT, "
        "epoch INTEGER NOT NULL, last_recorded_at TEXT, version_count INTEGER NOT NULL, "
        "dependency_count INTEGER NOT NULL)",
    ),
    (
        _DECISION_REVISIONS,
        "CREATE TABLE strata_decision_revisions ("
        "node_id TEXT NOT NULL, revision INTEGER NOT NULL, previous_revision INTEGER NOT NULL, "
        "effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL, epoch INTEGER NOT NULL, "
        "dependency_count INTEGER NOT NULL, PRIMARY KEY (node_id, revision))",
    ),
    (
        _DECISION_DEPENDENCIES,
        "CREATE TABLE strata_decision_dependencies ("
        "node_id TEXT NOT NULL, revision INTEGER NOT NULL, dependency_id TEXT NOT NULL, "
        "PRIMARY KEY (node_id, revision, dependency_id))",
    ),
)
# Composite primary keys create these two internal indexes. Checking every main-schema
# object prevents initialization beside foreign data and detects later schema changes.
_DECISION_OBJECTS = tuple(
    sorted(
        [("table", name, sql) for name, sql in _DECISION_SCHEMA]
        + [
            ("index", "sqlite_autoindex_strata_decision_dependencies_1", None),
            ("index", "sqlite_autoindex_strata_decision_revisions_1", None),
        ],
        key=lambda row: row[1],
    )
)


def _decision_fail(code="DECISION_UNAVAILABLE"):
    raise ValueError(code)


def _decision_connection(db):
    if type(db) is not sqlite3.Connection or db.row_factory is not None or db.in_transaction:
        _decision_fail()


def _decision_scope(scope):
    if type(scope) is not contracts.Scope:
        _decision_fail()
    contracts.validate_fields(scope)
    return (
        scope.tenant_id,
        scope.user_id,
        scope.binding_id,
        scope.project_id,
        scope.memory_space_id,
        scope.module_id,
    )


def _decision_time(value):
    # UTC is deliberately the singleton timezone.utc, not merely a zero offset.
    if type(value) is not datetime or value.tzinfo is not timezone.utc:
        _decision_fail()
    return value


def _decision_stored_time(value):
    if type(value) is not str or len(value) > 32:
        _decision_fail()
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        _decision_fail()
    if result.tzinfo is not timezone.utc or result.isoformat() != value:
        _decision_fail()
    return result


def _decision_schema(db, scope_values, initialize):
    objects = tuple(db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name LIMIT 6").fetchall())
    if not objects:
        if not initialize:
            _decision_fail()
        for _, sql in _DECISION_SCHEMA:
            db.execute(sql)
        db.execute(
            "INSERT INTO strata_decision_meta VALUES (0, ?, ?, ?, ?, ?, ?, 0, NULL, 0, 0)",
            scope_values,
        )
        return
    if objects != _DECISION_OBJECTS:
        _decision_fail()


def _decision_load(db, scope_values, initialize=False):
    """Load and validate one bounded snapshot while the caller owns a transaction."""
    _decision_schema(db, scope_values, initialize)
    metadata = db.execute(
        "SELECT singleton, tenant_id, user_id, binding_id, project_id, memory_space_id, "
        "module_id, epoch, last_recorded_at, version_count, dependency_count "
        "FROM strata_decision_meta LIMIT 2"
    ).fetchall()
    if len(metadata) != 1:
        _decision_fail()
    row = metadata[0]
    if type(row[0]) is not int or row[0] != 0 or row[1:7] != scope_values:
        _decision_fail()
    epoch = row[7]
    if (
        type(epoch) is not int
        or not 0 <= epoch <= _DECISION_MAX_VERSIONS
        or type(row[9]) is not int
        or not 0 <= row[9] <= _DECISION_MAX_VERSIONS
        or type(row[10]) is not int
        or not 0 <= row[10] <= _DECISION_MAX_DEPENDENCIES
    ):
        _decision_fail()
    if epoch == 0:
        if row[8] is not None or row[9] != 0 or row[10] != 0:
            _decision_fail()
        last_recorded = None
    else:
        last_recorded = _decision_stored_time(row[8])

    raw_versions = db.execute(
        "SELECT node_id, revision, previous_revision, effective_from, recorded_at, epoch, "
        "dependency_count FROM strata_decision_revisions "
        "ORDER BY node_id, revision LIMIT 4097"
    ).fetchall()
    if len(raw_versions) > _DECISION_MAX_VERSIONS:
        _decision_fail("DECISION_BUDGET")
    if len(raw_versions) != row[9]:
        _decision_fail()
    versions = {}
    dependency_counts = {}
    previous_key = None
    for node_id, revision, previous_revision, effective, recorded, version_epoch, dependency_count in raw_versions:
        _check_id(node_id)
        if (
            type(revision) is not int
            or not 1 <= revision <= _DECISION_MAX_VERSIONS
            or type(previous_revision) is not int
            or previous_revision != revision - 1
            or type(version_epoch) is not int
            or not 1 <= version_epoch <= _DECISION_MAX_VERSIONS
            or version_epoch > epoch
            or type(dependency_count) is not int
            or not 0 <= dependency_count <= _DECISION_MAX_DEPENDENCIES
        ):
            _decision_fail()
        key = (node_id, revision)
        if previous_key is not None and key <= previous_key:
            _decision_fail()
        previous_key = key
        versions[key] = (
            _decision_stored_time(effective),
            _decision_stored_time(recorded),
            version_epoch,
        )
        dependency_counts[key] = dependency_count

    nodes = {node_id for node_id, _ in versions}
    raw_dependencies = db.execute(
        "SELECT node_id, revision, dependency_id FROM strata_decision_dependencies "
        "ORDER BY node_id, revision, dependency_id LIMIT 16385"
    ).fetchall()
    if len(raw_dependencies) > _DECISION_MAX_DEPENDENCIES:
        _decision_fail("DECISION_BUDGET")
    if len(raw_dependencies) != row[10]:
        _decision_fail()
    dependency_lists = {key: [] for key in versions}
    previous_key = None
    for node_id, revision, dependency_id in raw_dependencies:
        _check_id(node_id)
        _check_id(dependency_id)
        key = (node_id, revision)
        if key not in versions or dependency_id not in nodes:
            _decision_fail()
        sort_key = (node_id, revision, dependency_id)
        if previous_key is not None and sort_key <= previous_key:
            _decision_fail()
        previous_key = sort_key
        dependency_lists[key].append(dependency_id)
    dependencies = {key: tuple(value) for key, value in dependency_lists.items()}
    if any(len(dependencies[key]) != dependency_counts[key] for key in versions):
        _decision_fail()

    heads = {}
    first_epochs = {}
    batch_times = {}
    for key, (_, recorded, version_epoch) in versions.items():
        node_id, revision = key
        entries = heads.setdefault(node_id, [])
        entries.append(revision)
        if revision == 1:
            first_epochs[node_id] = version_epoch
        elif version_epoch <= versions[(node_id, revision - 1)][2]:
            _decision_fail()
        if batch_times.setdefault(version_epoch, recorded) != recorded:
            _decision_fail()
    for node_id, revisions in heads.items():
        if revisions != list(range(1, len(revisions) + 1)):
            _decision_fail()
        heads[node_id] = len(revisions)
    if set(batch_times) != set(range(1, epoch + 1)):
        _decision_fail()
    ordered_times = [batch_times[number] for number in range(1, epoch + 1)]
    if any(later <= earlier for earlier, later in zip(ordered_times, ordered_times[1:])):
        _decision_fail()
    if epoch and last_recorded != ordered_times[-1]:
        _decision_fail()
    for (node_id, revision), (_, _, version_epoch) in versions.items():
        for dependency_id in dependencies[(node_id, revision)]:
            if first_epochs[dependency_id] > version_epoch:
                _decision_fail()
    return dict(
        epoch=epoch,
        last_recorded=last_recorded,
        versions=versions,
        dependencies=dependencies,
        heads=heads,
    )


def _decision_edges(dependencies, keys=None):
    # Parallel historical copies of an edge are one topological constraint.
    pairs = sorted(
        {
            (node_id, dependency_id)
            for key, values in dependencies.items()
            if keys is None or key in keys
            for node_id in (key[0],)
            for dependency_id in values
        }
    )
    if len(pairs) > _DECISION_MAX_DEPENDENCIES:
        _decision_fail("DECISION_BUDGET")
    return tuple((source, target, f"e{index:05d}") for index, (source, target) in enumerate(pairs))


def _decision_rollback(db, started):
    if started:
        try:
            if db.in_transaction:
                db.execute("ROLLBACK")
        except Exception:
            pass


def _decision_error(error):
    if type(error) is ValueError and str(error) in _DECISION_CODES:
        raise error
    raise ValueError("DECISION_UNAVAILABLE") from None


def append_decisions(db, *, scope, expected_epoch, recorded_at, changes):
    """Append one immutable batch to an already authorized dedicated sidecar."""
    started = False
    try:
        _decision_connection(db)
        scope_values = _decision_scope(scope)
        if type(expected_epoch) is not int or expected_epoch < 0:
            _decision_fail()
        recorded_at = _decision_time(recorded_at)
        if type(changes) is not tuple or not changes:
            _decision_fail()
        if len(changes) > 128:
            _decision_fail("DECISION_BUDGET")

        checked = []
        batch_nodes = set()
        batch_dependencies = 0
        for change in changes:
            if type(change) is not tuple or len(change) != 4:
                _decision_fail()
            node_id, previous_revision, effective_from, dependencies = change
            _check_id(node_id)
            if type(previous_revision) is not int or previous_revision < 0:
                _decision_fail()
            effective_from = _decision_time(effective_from)
            if type(dependencies) is not tuple:
                _decision_fail()
            if len(dependencies) > _DECISION_MAX_DEPENDENCIES:
                _decision_fail("DECISION_BUDGET")
            previous = None
            for dependency_id in dependencies:
                _check_id(dependency_id)
                if previous is not None and dependency_id <= previous:
                    _decision_fail()
                previous = dependency_id
            if node_id in batch_nodes:
                _decision_fail("DECISION_CONFLICT")
            batch_nodes.add(node_id)
            batch_dependencies += len(dependencies)
            if batch_dependencies > _DECISION_MAX_DEPENDENCIES:
                _decision_fail("DECISION_BUDGET")
            checked.append((node_id, previous_revision, effective_from, dependencies))

        db.execute("BEGIN IMMEDIATE")
        started = True
        state = _decision_load(db, scope_values, initialize=True)
        if state["epoch"] != expected_epoch:
            _decision_fail("DECISION_CONFLICT")
        if state["last_recorded"] is not None and recorded_at <= state["last_recorded"]:
            _decision_fail("DECISION_CONFLICT")
        if len(state["versions"]) + len(checked) > _DECISION_MAX_VERSIONS:
            _decision_fail("DECISION_BUDGET")
        old_dependency_count = sum(map(len, state["dependencies"].values()))
        if old_dependency_count + batch_dependencies > _DECISION_MAX_DEPENDENCIES:
            _decision_fail("DECISION_BUDGET")

        heads = state["heads"]
        for node_id, previous_revision, _, dependencies in checked:
            current = heads.get(node_id, 0)
            if previous_revision != current:
                _decision_fail("DECISION_CONFLICT")
            if any(dependency_id not in heads and dependency_id not in batch_nodes for dependency_id in dependencies):
                _decision_fail()

        new_epoch = expected_epoch + 1
        versions = dict(state["versions"])
        all_dependencies = dict(state["dependencies"])
        for node_id, previous_revision, effective_from, dependencies in checked:
            key = (node_id, previous_revision + 1)
            versions[key] = (effective_from, recorded_at, new_epoch)
            all_dependencies[key] = dependencies
        nodes = tuple(sorted({node_id for node_id, _ in versions}))
        status, _ = _topology(
            nodes=nodes,
            edges=_decision_edges(all_dependencies),
            complete=True,
            relation="depends_on",
            projection="dependency_prerequisite_first",
            max_input_nodes=_DECISION_MAX_VERSIONS,
            max_input_edges=_DECISION_MAX_DEPENDENCIES,
        )
        if status == "cyclic":
            _decision_fail("DECISION_CONFLICT")
        if status != "acyclic":
            _decision_fail()

        recorded_text = recorded_at.isoformat()
        for node_id, previous_revision, effective_from, dependencies in checked:
            revision = previous_revision + 1
            db.execute(
                "INSERT INTO strata_decision_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    node_id,
                    revision,
                    previous_revision,
                    effective_from.isoformat(),
                    recorded_text,
                    new_epoch,
                    len(dependencies),
                ),
            )
            for dependency_id in dependencies:
                db.execute(
                    "INSERT INTO strata_decision_dependencies VALUES (?, ?, ?)",
                    (node_id, revision, dependency_id),
                )
        cursor = db.execute(
            "UPDATE strata_decision_meta SET epoch = ?, last_recorded_at = ?, "
            "version_count = ?, dependency_count = ? WHERE singleton = 0",
            (new_epoch, recorded_text, len(versions), old_dependency_count + batch_dependencies),
        )
        if cursor.rowcount != 1:
            _decision_fail()
        db.execute("COMMIT")
        started = False
        return new_epoch
    except BaseException as error:
        _decision_rollback(db, started)
        if isinstance(error, Exception):
            _decision_error(error)
        raise


def decision_path(db, *, scope, root, as_of, known_at, max_nodes):
    """Return one prerequisite-first temporal snapshot from a dedicated sidecar."""
    started = False
    try:
        _decision_connection(db)
        scope_values = _decision_scope(scope)
        _check_id(root)
        as_of = _decision_time(as_of)
        known_at = _decision_time(known_at)
        if type(max_nodes) is not int or not 1 <= max_nodes <= 256:
            _decision_fail()

        db.execute("BEGIN")
        started = True
        state = _decision_load(db, scope_values)
        selected = {}
        for (node_id, revision), (effective, recorded, _) in state["versions"].items():
            if recorded > known_at or effective > as_of:
                continue
            incumbent = selected.get(node_id)
            if incumbent is None or (effective, revision) > (incumbent[1], incumbent[0]):
                selected[node_id] = (revision, effective)
        if root not in selected:
            _decision_fail("DECISION_GAP")

        selected_keys = {(node_id, value[0]) for node_id, value in selected.items()}
        # Keep nodes without a selected revision in the closure domain. Reaching one
        # proves a temporal gap; unrelated missing nodes are never reached.
        domain = tuple(sorted(state["heads"]))
        edges = _decision_edges(state["dependencies"], selected_keys)
        status, closure, closure_edge_ids = _dependency_closure(
            nodes=domain,
            edges=edges,
            seeds=(root,),
            complete=True,
            max_input_nodes=_DECISION_MAX_VERSIONS,
            max_input_edges=_DECISION_MAX_DEPENDENCIES,
            max_nodes=max_nodes,
            max_edges=_DECISION_MAX_DEPENDENCIES,
            max_depth=_DECISION_MAX_VERSIONS,
        )
        if status in ("node_budget", "edge_budget", "depth_budget"):
            _decision_fail("DECISION_BUDGET")
        if status != "complete" or any(node_id not in selected for node_id in closure):
            _decision_fail("DECISION_GAP")
        included_edges = set(closure_edge_ids)
        path_edges = tuple(edge for edge in edges if edge[2] in included_edges)
        status, order = _topology(
            nodes=closure,
            edges=path_edges,
            complete=True,
            relation="depends_on",
            projection="dependency_prerequisite_first",
            max_input_nodes=_DECISION_MAX_VERSIONS,
            max_input_edges=_DECISION_MAX_DEPENDENCIES,
        )
        if status == "cyclic":
            _decision_fail("DECISION_CONFLICT")
        if status != "acyclic" or not order or order[-1] != root:
            _decision_fail()
        result = (state["epoch"], tuple((node_id, selected[node_id][0]) for node_id in order))
        db.execute("COMMIT")
        started = False
        return result
    except BaseException as error:
        _decision_rollback(db, started)
        if isinstance(error, Exception):
            _decision_error(error)
        raise


def decision_revisions(db, *, scope, root, known_at, max_versions):
    """Return one node's known revision history without an applicability claim."""
    started = False
    try:
        _decision_connection(db)
        scope_values = _decision_scope(scope)
        _check_id(root)
        known_at = _decision_time(known_at)
        if type(max_versions) is not int or not 1 <= max_versions <= 256:
            _decision_fail()

        db.execute("BEGIN")
        started = True
        state = _decision_load(db, scope_values)
        selected = tuple(
            (revision, effective, recorded)
            for (node_id, revision), (effective, recorded, _) in state["versions"].items()
            if node_id == root and recorded <= known_at
        )
        # Full-store validation guarantees append order and a contiguous prefix at
        # this cutoff. Future-effective revisions remain part of known history.
        if not selected:
            _decision_fail("DECISION_GAP")
        if len(selected) > max_versions:
            _decision_fail("DECISION_BUDGET")
        db.execute("COMMIT")
        started = False
        return selected
    except BaseException as error:
        _decision_rollback(db, started)
        if isinstance(error, Exception):
            _decision_error(error)
        raise
