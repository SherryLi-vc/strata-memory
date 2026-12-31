"""Private recovery of pre-authorized inputs from one host snapshot.

The caller supplies scoped, complete evidence and measured costs. This module
neither reads a worktree nor grants access to any result.
"""

from dataclasses import replace

from .recovery_optimizer import _Candidate, _identifier, _select_budget


def _check_path(path):
    if (
        type(path) is not bytes
        or not path
        or b"\0" in path
        or any(part in (b"", b".", b"..") for part in path.split(b"/"))
    ):
        raise ValueError("INVALID_PATH")


def _net(total, envelope, reserved):
    if any(type(v) is not int or not 0 <= v < 2**63 for v in (total, envelope, reserved)):
        raise ValueError("INVALID_BUDGET")
    if total < envelope + reserved:
        raise ValueError("INVALID_BUDGET")
    return total - envelope - reserved


def _plan_resume(candidates, *, required, required_coverage, conflicts, total, envelope, reserved, changed, evidence):
    """Discard invalidated evidence before dependency closure and selection."""
    net = _net(total, envelope, reserved)
    touched = frozenset(changed_paths(changed))
    if (
        type(candidates) is not tuple
        or len(candidates) > 200
        or type(evidence) is not dict
        or len(evidence) != len(candidates)
        or not all(map(_identifier, evidence))
    ):
        raise ValueError("INCOMPLETE_EVIDENCE")
    graph, stale = {}, set()
    for item in candidates:
        if type(item) is not _Candidate or not _identifier(item.id) or type(item.eligible) is not bool:
            raise ValueError("INVALID_CANDIDATE")
        refs = evidence.get(item.id)
        if type(refs) is not tuple or not refs:
            raise ValueError("INCOMPLETE_EVIDENCE")
        for path in refs:
            _check_path(path)
        graph[item.id] = item.dependencies
        if not touched.isdisjoint(refs):
            stale.add(item.id)
    if len(graph) != len(candidates):
        raise ValueError("INVALID_GRAPH")
    invalid = set(affected_ids(graph, frozenset(stale)))
    filtered = [replace(item, eligible=item.eligible and item.id not in invalid) for item in candidates]
    selection = _select_budget(
        tuple(filtered), required=required, required_coverage=required_coverage, conflicts=conflicts, budget=net
    )
    if not selection.feasible or not verify_delivery_order(selection.dependency_order, graph, frozenset(required)):
        raise ValueError("RECOVERY_UNAVAILABLE")
    remaining = pack_budget(total, envelope, reserved, selection, frozenset(required))
    return selection.dependency_order, remaining


def _valid_digest(value):
    return type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def classify_replay(saved: dict, key: tuple, digest: str) -> str:
    """Classify within one tenant/user namespace. Never update the caller's ledger."""
    if (
        type(saved) is not dict
        or type(key) is not tuple
        or len(key) != 4
        or any(type(part) is not str or not part.strip() for part in key)
        or not _valid_digest(digest)
    ):
        raise ValueError("INVALID_CHECKPOINT")
    if key not in saved:
        return "new"
    stored = saved[key]
    if not _valid_digest(stored):
        raise ValueError("INVALID_CHECKPOINT")
    return "replay" if stored == digest else "conflict"


def changed_paths(raw: bytes) -> tuple:
    """Decode a complete Git --name-status -z stream without decoding filenames."""
    if type(raw) is not bytes or (raw and not raw.endswith(b"\0")):
        raise ValueError("INVALID_DIFF")
    if not raw:
        return ()
    fields = iter(raw[:-1].split(b"\0"))
    paths = {}
    for status in fields:
        if status in (b"A", b"M", b"D", b"T"):
            path = next(fields, None)
        elif status[:1] in (b"C", b"R") and 2 <= len(status) <= 4 and status[1:].isdigit() and int(status[1:]) <= 100:
            source = next(fields, None)
            _check_path(source)
            if status.startswith(b"R"):
                paths[source] = None
            path = next(fields, None)
        else:
            raise ValueError("INVALID_DIFF")
        _check_path(path)
        paths[path] = None
    return tuple(paths)


def pack_budget(total: int, envelope: int, reserved: int, selection, required: frozenset) -> int:
    """Validate an internal optimizer result, without inferring any authority."""
    net = _net(total, envelope, reserved)
    try:
        feasible = selection.feasible
        selected = selection.selected_ids
        ordered = selection.dependency_order
        cost = selection.cost
    except (AttributeError, TypeError):
        raise ValueError("INVALID_SELECTION") from None
    if (
        feasible is not True
        or type(selected) is not tuple
        or type(ordered) is not tuple
        or type(required) is not frozenset
        or type(cost) is not int
        or not 0 <= cost <= net
        or not all(map(_identifier, selected))
        or not all(map(_identifier, ordered))
        or not all(map(_identifier, required))
    ):
        raise ValueError("INVALID_SELECTION")
    ids = set(selected)
    if len(ids) != len(selected) or len(ids) != len(ordered) or ids != set(ordered) or not required <= ids:
        raise ValueError("INVALID_SELECTION")
    return net - cost


def affected_ids(dependencies: dict, stale: frozenset) -> tuple:
    if type(dependencies) is not dict or type(stale) is not frozenset or len(dependencies) > 200:
        raise ValueError
    ids = set()
    for node in dependencies:
        if type(node) is not str or not node.strip():
            raise ValueError
        ids.add(node)
    reverse = {node: [] for node in ids}
    edges = 0
    for node, prerequisites in dependencies.items():
        if type(prerequisites) is not tuple:
            raise ValueError
        edges += len(prerequisites)
        if edges > 1000:
            raise ValueError("INVALID_GRAPH")
        for prerequisite in prerequisites:
            if type(prerequisite) is not str or not prerequisite.strip() or prerequisite not in ids:
                raise ValueError
        if len(set(prerequisites)) != len(prerequisites):
            raise ValueError
        for prerequisite in prerequisites:
            reverse[prerequisite].append(node)
    if any(type(node) is not str or not node.strip() or node not in ids for node in stale):
        raise ValueError
    affected = set()
    pending = list(stale)
    while pending:
        node = pending.pop()
        if node not in affected:
            affected.add(node)
            pending.extend(reverse[node])
    return tuple(sorted(affected))


def checkpoint_gaps(confirmed: int, observed: tuple, upper: int) -> tuple:
    if (
        any(type(v) is not int or v < 0 or v >= 2**63 for v in (confirmed, upper))
        or confirmed > upper
        or type(observed) is not tuple
        or len(observed) > 10000
    ):
        raise ValueError
    for x in observed:
        if type(x) is not int or not confirmed < x <= upper:
            raise ValueError
    points = sorted(set(observed))
    gaps = []
    start = confirmed + 1
    for point in points + [upper + 1]:
        if start < point:
            gaps.append((start, point - 1))
        start = point + 1
    return tuple(gaps)


def stable_snapshot(before: tuple, after: tuple) -> bool:
    def valid(s):
        return (
            type(s) is tuple
            and len(s) == 5
            and all(type(x) is str and bool(x.strip()) for x in s[:2])
            and type(s[2]) is str
            and len(s[2]) == 64
            and all(c in "0123456789abcdef" for c in s[2])
            and all(type(s[i]) is int and 0 < s[i] < 2**63 for i in (3, 4))
        )

    return valid(before) and valid(after) and before == after


def report_grade(outcome: str, expected: tuple, proof) -> str:
    try:
        if (
            type(outcome) is not str
            or type(expected) is not tuple
            or len(expected) != 4
            or not all(map(_valid_digest, expected[:3]))
            or type(expected[3]) is not str
            or not expected[3].strip()
        ):
            return "reported"
        if (
            type(proof) is not tuple
            or len(proof) != 5
            or not all(type(x) is str for x in proof[:4])
            or proof[:4] != expected
            or type(proof[4]) is not int
            or not 0 <= proof[4] <= 255
        ):
            return "reported"
        if outcome == "test_passed" and proof[4] == 0:
            return "matched_pass"
        if outcome == "test_failed" and proof[4] != 0:
            return "matched_fail"
    except Exception:
        pass
    return "reported"


def changed_refs(before: dict, after: dict) -> tuple:
    def valid(m):
        return (
            type(m) is dict
            and len(m) <= 200
            and all(
                type(k) is str
                and k.strip()
                and type(v) is str
                and len(v) == 64
                and all(c in "0123456789abcdef" for c in v)
                for k, v in m.items()
            )
        )

    if not valid(before) or not valid(after):
        raise ValueError
    ids = (
        after.keys() - before.keys()
        | before.keys() - after.keys()
        | {k for k in before.keys() & after.keys() if before[k] != after[k]}
    )
    return tuple(sorted(ids))


def measure_pack(payload: bytes, total: int, reserved: int, count) -> int:
    try:
        if (
            type(payload) is not bytes
            or not 1 <= len(payload) <= 1 << 20
            or type(total) is not int
            or type(reserved) is not int
            or not 0 < total < 2**63
            or not 0 <= reserved < total
            or not callable(count)
        ):
            raise ValueError
        measured = count(payload)
        if type(measured) is not int or not 0 < measured <= total - reserved:
            raise ValueError
        return total - reserved - measured
    except Exception:
        raise ValueError from None


def resume_cursor(committed: int, watermark, epoch: str, observed_epoch: str) -> tuple:
    if type(committed) is not int or not 0 <= committed <= 10000:
        raise ValueError
    if type(epoch) is not str or not epoch.strip() or type(observed_epoch) is not str or not observed_epoch.strip():
        raise ValueError
    if watermark is not None and (type(watermark) is not int or not 0 <= watermark <= 10000):
        raise ValueError
    if watermark is None:
        return ("unknown", None)
    if epoch != observed_epoch or watermark < committed:
        return ("recheck", None)
    return ("bounded", watermark)


def tracked_entries(raw: bytes, allowed: frozenset) -> tuple:
    """Validate an entire literal ls-files -z --stage response, including object IDs."""
    if type(allowed) is not frozenset or not 1 <= len(allowed) <= 200:
        raise ValueError("INVALID_INDEX")
    for path in allowed:
        _check_path(path)
    if type(raw) is not bytes or not 0 < len(raw) <= 1048576 or not raw.endswith(b"\0"):
        raise ValueError("INVALID_INDEX")
    if raw.count(b"\0") != len(allowed):
        raise ValueError("INVALID_INDEX")
    seen = set()
    entries = []
    width = None
    for row in raw[:-1].split(b"\0"):
        header, tab, path = row.partition(b"\t")
        fields = header.split(b" ")
        if not tab or path not in allowed or path in seen or len(fields) != 3:
            raise ValueError("INVALID_INDEX")
        mode, oid, stage = fields
        if width is None:
            width = len(oid)
        if (
            mode not in (b"100644", b"100755")
            or stage != b"0"
            or len(oid) != width
            or width not in (40, 64)
            or oid == b"0" * width
            or any(c not in b"0123456789abcdef" for c in oid)
        ):
            raise ValueError("INVALID_INDEX")
        seen.add(path)
        entries.append((path, mode, oid))
    return tuple(sorted(entries))


def action_states(requirements: dict, evidence: dict) -> tuple:
    if type(requirements) is not dict or type(evidence) is not dict or len(requirements) > 200 or len(evidence) > 200:
        raise ValueError("malformed input")
    edges = 0
    for action, required in requirements.items():
        if type(action) is not str or not action.strip() or type(required) is not tuple or not required:
            raise ValueError("malformed input")
        edges += len(required)
        if (
            edges > 1000
            or any(type(e) is not str or not e.strip() for e in required)
            or len(set(required)) != len(required)
        ):
            raise ValueError("malformed input")
    for item, status in evidence.items():
        if (
            type(item) is not str
            or not item.strip()
            or type(status) is not str
            or status not in ("current", "stale", "disputed", "unavailable")
        ):
            raise ValueError("malformed input")
    result = []
    for action, required in requirements.items():
        states = [evidence.get(item, "unavailable") for item in required]
        if "unavailable" in states:
            state = "blocked"
        elif "stale" in states or "disputed" in states:
            state = "verify"
        else:
            state = "ready_for_host_check"
        result.append((action, state))
    return tuple(sorted(result))


def acknowledge_delta(committed: int, delivered: tuple, ack: int) -> tuple:
    if type(committed) is not int or type(ack) is not int or type(delivered) is not tuple or len(delivered) != 2:
        raise ValueError
    base, tip = delivered
    if (
        type(base) is not int
        or type(tip) is not int
        or not (0 <= committed <= 10000)
        or not (0 <= base <= tip <= 10000)
        or not (0 <= ack <= 10000)
        or ack != tip
    ):
        raise ValueError
    if ack <= committed:
        return ("duplicate", committed)
    if base != committed:
        return ("recheck", committed)
    return ("advance", ack)


def overview_fields(rows: tuple, module: str, *, glossary=False) -> tuple:
    if type(glossary) is not bool:
        raise ValueError("invalid input")
    fields = ("goal", "stage", "constraint", "risk") + (("term",) if glossary else ())
    statuses = ("approved", "draft", "withdrawn")
    invalid = "invalid input"
    if type(module) is not str or not module.strip():
        raise ValueError(invalid)
    if type(rows) is not tuple or len(rows) > 200:
        raise ValueError(invalid)
    refs_by_field = {field: set() for field in fields}
    for row in rows:
        if type(row) is not tuple or len(row) != 4:
            raise ValueError(invalid)
        module_id, field, status, ref = row
        if any(type(value) is not str or not value.strip() for value in row):
            raise ValueError(invalid)
        if field not in fields or status not in statuses:
            raise ValueError(invalid)
        if module_id == module and status == "approved":
            refs_by_field[field].add(ref)
    result = []
    for field in fields:
        refs = tuple(sorted(refs_by_field[field]))
        if not refs:
            state = "unknown"
            refs = ()
        elif field in ("goal", "stage") and len(refs) > 1:
            state = "disputed"
            refs = ()
        else:
            state = "known"
        result.append((field, state, refs))
    return tuple(result)


def symbol_changes(before: tuple, after: tuple) -> tuple:
    def parse(snapshot):
        if type(snapshot) is not tuple or len(snapshot) > 500:
            raise ValueError
        symbols = {}
        for pair in snapshot:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError
            symbol, digest = pair
            if type(symbol) is not str or not symbol or not symbol.strip():
                raise ValueError
            if (
                type(digest) is not str
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise ValueError
            if symbol in symbols:
                raise ValueError
            symbols[symbol] = digest
        return symbols

    previous = parse(before)
    current = parse(after)
    changes = []
    for symbol in previous:
        if symbol not in current:
            changes.append((symbol, "removed"))
        elif previous[symbol] != current[symbol]:
            changes.append((symbol, "changed"))
    for symbol in current:
        if symbol not in previous:
            changes.append((symbol, "added"))
    changes.sort(key=lambda item: item[0])
    return tuple(changes)


def failed_attempts(events: tuple, environment: str, revision: str) -> tuple:
    if type(events) is not tuple or len(events) > 1000:
        raise ValueError()
    if type(environment) is not str or not environment.strip() or type(revision) is not str or not revision.strip():
        raise ValueError()

    seen = set()
    latest = {}

    for row in events:
        if type(row) is not tuple or len(row) != 5:
            raise ValueError()
        seq, action, env, rev, outcome = row
        if (
            type(seq) is not int
            or seq < 1
            or seq > 10000
            or type(action) is not str
            or not action.strip()
            or type(env) is not str
            or not env.strip()
            or type(rev) is not str
            or not rev.strip()
            or type(outcome) is not str
            or outcome not in ("failed", "passed", "reported")
            or seq in seen
        ):
            raise ValueError()

        seen.add(seq)
        if (
            env == environment
            and rev == revision
            and outcome in ("failed", "passed")
            and (action not in latest or seq > latest[action][0])
        ):
            latest[action] = (seq, outcome)

    return tuple(sorted((action, result[0]) for action, result in latest.items() if result[1] == "failed"))


def verify_delivery_order(order: tuple, graph: dict, required: frozenset) -> bool:
    if type(order) is not tuple or type(graph) is not dict or type(required) is not frozenset:
        return False
    if len(graph) > 200 or len(order) > len(graph) or len(required) > len(order):
        return False

    edge_count = 0
    for node, prerequisites in graph.items():
        if type(node) is not str or not node.strip():
            return False
        if type(prerequisites) is not tuple:
            return False

        edge_count += len(prerequisites)
        if edge_count > 1000:
            return False

        seen_prerequisites = set()
        for prerequisite in prerequisites:
            if type(prerequisite) is not str or not prerequisite.strip():
                return False
            if prerequisite in seen_prerequisites:
                return False
            seen_prerequisites.add(prerequisite)

    for prerequisites in graph.values():
        for prerequisite in prerequisites:
            if prerequisite not in graph:
                return False

    selected = set()
    for node in order:
        if type(node) is not str or not node.strip():
            return False
        if node in selected:
            return False
        selected.add(node)

    for node in required:
        if type(node) is not str or not node.strip():
            return False
    if not required.issubset(selected):
        return False
    if not selected.issubset(graph):
        return False

    # Every selected node must follow all its direct inputs. Applying this
    # to the whole order proves transitive closure and excludes cycles.
    earlier = set()
    for node in order:
        if not earlier.issuperset(graph[node]):
            return False
        earlier.add(node)
    return True


def decision_summary(rows: tuple, module: str) -> tuple:
    invalid = ValueError("malformed input")
    if type(rows) is not tuple or len(rows) > 200:
        raise invalid
    if type(module) is not str or not module.strip():
        raise invalid

    kinds = {"approved", "rejected", "pending", "discussion", "withdrawn"}
    withdrawn = set()
    decisions = {}
    pending = {}

    for row in rows:
        if type(row) is not tuple or len(row) != 4:
            raise invalid
        if any(type(value) is not str or not value.strip() for value in row):
            raise invalid

        module_id, topic, ref, kind = row
        if kind not in kinds:
            raise invalid

        if module_id != module:
            continue
        if kind == "withdrawn":
            withdrawn.add(ref)
        elif kind in ("approved", "rejected"):
            decisions.setdefault(topic, set()).add((ref, kind))
        elif kind == "pending":
            pending.setdefault(topic, set()).add(ref)

    result = []
    for topic in sorted(set(decisions) | set(pending)):
        pairs = {(ref, kind) for ref, kind in decisions.get(topic, set()) if ref not in withdrawn}
        if len(pairs) > 1:
            result.append((topic, "disputed", ()))
        elif len(pairs) == 1:
            ref, state = next(iter(pairs))
            result.append((topic, state, (ref,)))
        else:
            refs = tuple(sorted(ref for ref in pending.get(topic, set()) if ref not in withdrawn))
            if refs:
                result.append((topic, "pending", refs))

    return tuple(result)


def corrected_refs(known: frozenset, replacements: tuple, withdrawn: frozenset) -> tuple:
    def invalid():
        raise ValueError("invalid input")

    if type(known) is not frozenset or type(replacements) is not tuple or type(withdrawn) is not frozenset:
        invalid()
    if len(known) > 200 or len(replacements) > 200:
        invalid()
    if len(withdrawn) > len(known) or any(type(ref) is not str for ref in withdrawn):
        invalid()

    for identifier in known:
        if type(identifier) is not str or not identifier.strip():
            invalid()

    if not withdrawn.issubset(known):
        invalid()
    outgoing = {identifier: set() for identifier in known}
    incoming = {identifier: set() for identifier in known}

    for edge in replacements:
        if type(edge) is not tuple or len(edge) != 2:
            invalid()
        old, new = edge
        if type(old) is not str or type(new) is not str:
            invalid()
        if old not in known or new not in known:
            invalid()
        outgoing[old].add(new)
        incoming[new].add(old)

    for identifier in known:
        if len(outgoing[identifier]) > 1 or len(incoming[identifier]) > 1:
            invalid()

    state = {identifier: 0 for identifier in known}

    def visit(identifier):
        state[identifier] = 1
        for successor in outgoing[identifier]:
            if state[successor] == 1:
                invalid()
            if state[successor] == 0:
                visit(successor)
        state[identifier] = 2

    for identifier in known:
        if state[identifier] == 0:
            visit(identifier)

    return tuple(sorted(identifier for identifier in known if not outgoing[identifier] and identifier not in withdrawn))


def failure_streak(history: tuple) -> tuple:
    invalid = ValueError("invalid history")
    if type(history) is not tuple or len(history) > 64:
        raise invalid

    allowed_outcomes = {"passed", "failed", "unknown"}
    allowed_kinds = {
        "",
        "extra_whitespace",
        "missing_whitespace",
        "whitespace_difference",
        "value_difference",
    }
    seen = set()

    for row in history:
        if type(row) is not tuple or len(row) != 3:
            raise invalid
        seq, outcome, kind = row
        if type(seq) is not int or not 1 <= seq <= 2**63 - 1 or seq in seen:
            raise invalid
        seen.add(seq)
        if type(outcome) is not str or outcome not in allowed_outcomes:
            raise invalid
        if type(kind) is not str:
            raise invalid
        if outcome == "failed":
            if kind not in allowed_kinds:
                raise invalid
        elif kind != "":
            raise invalid

    if not history:
        return (0, "")

    rows = sorted(history, key=lambda row: row[0], reverse=True)
    if rows[0][1] != "failed":
        return (0, "")

    newest_kind = rows[0][2]
    count = 0
    for _, outcome, kind in rows:
        if outcome != "failed" or kind != newest_kind:
            break
        count += 1
    return (count, newest_kind)


def retest_plan(mapping: dict, known: frozenset, affected: frozenset) -> tuple:
    def valid_id(value):
        return type(value) is str and 1 <= len(value) <= 64 and not value.isspace()

    def invalid():
        raise ValueError("invalid input")

    if type(mapping) is not dict or type(known) is not frozenset:
        invalid()
    if type(affected) is not frozenset:
        invalid()
    if not 1 <= len(known) <= 200 or len(mapping) > 64:
        invalid()

    for source_id in known:
        if not valid_id(source_id):
            invalid()
    for source_id in affected:
        if not valid_id(source_id):
            invalid()
    if not affected.issubset(known):
        invalid()

    total_edges = 0
    for test_id, source_ids in mapping.items():
        if not valid_id(test_id) or type(source_ids) is not tuple:
            invalid()
        total_edges += len(source_ids)
        if total_edges > 1000:
            invalid()
        for source_id in source_ids:
            if not valid_id(source_id) or source_id not in known:
                invalid()
        if len(set(source_ids)) != len(source_ids):
            invalid()

    result = []
    for test_id, source_ids in mapping.items():
        if not source_ids:
            state = "unknown"
        elif not affected.isdisjoint(source_ids):
            state = "recheck"
        else:
            state = "no_known_impact"
        result.append((test_id, state))
    return tuple(sorted(result))


def visible_changes(before: dict, after: dict) -> tuple:
    valid = True
    hex_digits = "0123456789abcdef"
    for snapshot in (before, after):
        if type(snapshot) is not dict or len(snapshot) > 64:
            valid = False
            continue
        for key, value in snapshot.items():
            if (
                type(key) is not str
                or len(key) > 40
                or not key.strip()
                or type(value) is not str
                or len(value) != 64
                or any(character not in hex_digits for character in value)
            ):
                valid = False
    if not valid:
        raise ValueError("invalid snapshot")
    if before.keys() != after.keys():
        return ("reset", ())
    changed = tuple(sorted(key for key in before if before[key] != after[key]))
    return ("refresh", changed) if changed else ("current", ())


def fit_variant(variants: tuple, total: int, reserved: int) -> int:
    if (
        type(variants) is not tuple
        or not 1 <= len(variants) <= 16
        or type(total) is not int
        or type(reserved) is not int
        or not 0 <= reserved < total < 2**63
    ):
        raise ValueError("invalid input")

    for entry in variants:
        if type(entry) is not tuple or len(entry) != 2:
            raise ValueError("invalid input")
        encoded_bytes, measured_tokens = entry
        if (
            type(encoded_bytes) is not int
            or type(measured_tokens) is not int
            or not 0 < encoded_bytes < 2**63
            or not 0 < measured_tokens < 2**63
        ):
            raise ValueError("invalid input")

    available_tokens = total - reserved
    for index, (encoded_bytes, measured_tokens) in enumerate(variants):
        if encoded_bytes <= 65536 and measured_tokens <= available_tokens:
            return index
    return -1


def impact_routes(graph: dict, changed: frozenset) -> tuple:
    if type(graph) is not dict or type(changed) is not frozenset:
        raise ValueError
    if not 1 <= len(graph) <= 200:
        raise ValueError

    edge_count = 0
    for node, prerequisites in graph.items():
        if type(node) is not str or not node or len(node) > 64 or node.isspace():
            raise ValueError
        if type(prerequisites) is not tuple:
            raise ValueError

        edge_count += len(prerequisites)
        if edge_count > 1000:
            raise ValueError

        seen = set()
        for prerequisite in prerequisites:
            if (
                type(prerequisite) is not str
                or not prerequisite
                or len(prerequisite) > 64
                or prerequisite.isspace()
                or prerequisite not in graph
                or prerequisite in seen
            ):
                raise ValueError
            seen.add(prerequisite)

    # Membership alone accepts a str subclass equal to a registered ID.
    if len(changed) > len(graph) or any(type(node) is not str or node not in graph for node in changed):
        raise ValueError

    return _walk_routes(graph, changed)


def _walk_routes(graph, changed):
    """BFS over a complete, previously validated graph, never a truncated batch."""
    reverse = {node: [] for node in graph}
    for node, prerequisites in graph.items():
        for prerequisite in prerequisites:
            reverse[prerequisite].append(node)

    distances = {}
    queue = []
    for node in changed:
        distances[node] = 0
        queue.append(node)

    index = 0
    while index < len(queue):
        current = queue[index]
        index += 1
        distance = distances[current] + 1
        for node in reverse[current]:
            if node not in distances:
                distances[node] = distance
                queue.append(node)

    routes = []
    for node, distance in distances.items():
        if distance == 0:
            next_hop = node
        else:
            next_hop = min(prerequisite for prerequisite in graph[node] if distances.get(prerequisite) == distance - 1)
        routes.append((node, distance, next_hop))

    routes.sort()
    return tuple(routes)


def verification_hints(rows: tuple) -> tuple:
    if type(rows) is not tuple or not 1 <= len(rows) <= 200:
        raise ValueError("invalid verification hints")

    review = False
    tests = set()
    for row in rows:
        if type(row) is not tuple or len(row) != 2:
            raise ValueError("invalid verification hints")
        state, alias = row
        if type(state) is not str or state not in ("current", "stale", "disputed", "unavailable"):
            raise ValueError("invalid verification hints")
        if type(alias) is not str or len(alias) > 40:
            raise ValueError("invalid verification hints")
        if alias and not all(
            ("a" <= char <= "z") or ("A" <= char <= "Z") or ("0" <= char <= "9") or char in "_.-" for char in alias
        ):
            raise ValueError("invalid verification hints")
        if state != "current":
            if not alias:
                review = True
            else:
                tests.add(alias)

    return (review, tuple(sorted(tests)))


def import_edges(modules: dict, owner: str, imports: tuple) -> tuple:
    """Match static imports against a closed set, including package initializers."""

    def dotted(text):
        return type(text) is str and 0 < len(text) <= 256 and all(x.isidentifier() for x in text.split("."))

    if type(modules) is not dict or not 1 <= len(modules) <= 200 or not dotted(owner):
        raise ValueError("INVALID_IMPORT")
    aliases = set()
    for key, alias in modules.items():
        if not dotted(key) or type(alias) is not str or len(alias) > 64 or not alias.strip() or alias in aliases:
            raise ValueError("INVALID_IMPORT")
        aliases.add(alias)
    if owner not in modules or type(imports) is not tuple or len(imports) > 1000:
        raise ValueError("INVALID_IMPORT")
    count = 0
    for row in imports:
        if type(row) is not tuple or len(row) != 3:
            raise ValueError("INVALID_IMPORT")
        level, module, names = row
        if (
            type(level) is not int
            or not 0 <= level <= 128
            or type(module) is not str
            or not (dotted(module) or (level and not module))
            or type(names) is not tuple
        ):
            raise ValueError("INVALID_IMPORT")
        count += len(names)
        if count > 1000 or any(type(x) is not str or (x != "*" and not x.isidentifier()) for x in names):
            raise ValueError("INVALID_IMPORT")

    found = set()
    components = owner.split(".")
    for level, module, names in imports:
        if level >= len(components):
            continue
        # One dot starts at the enclosing package. Include every package
        # prefix, but never count a matching substring inside a component.
        parts = components[:-level] if level else []
        if module:
            parts.extend(module.split("."))
        base = ""
        for part in parts:
            base = f"{base}.{part}" if base else part
            if base in modules:
                found.add(modules[base])
        for name in names:
            if name != "*" and (child := f"{base}.{name}") in modules:
                found.add(modules[child])
    found.discard(modules[owner])
    return tuple(sorted(found))


def first_check(order: tuple, states: dict) -> tuple:
    if type(order) is not tuple or not 1 <= len(order) <= 200:
        raise ValueError("invalid input")
    if type(states) is not dict or len(states) != len(order):
        raise ValueError("invalid input")
    # Reject subclasses before using their equality or hashing in a set.
    for key in (*order, *states):
        if type(key) is not str or len(key) > 64 or not key.strip():
            raise ValueError("invalid input")
    if len(set(order)) != len(order) or set(states) != set(order):
        raise ValueError("invalid input")
    if any(type(v) is not str or v not in ("ready_for_host_check", "verify", "blocked") for v in states.values()):
        raise ValueError("invalid input")
    for wanted in ("ready_for_host_check", "verify", "blocked"):
        for action in order:
            if states[action] == wanted:
                return action, wanted
    raise ValueError("invalid input")


def test_transitions(previous: dict, current: dict) -> tuple:
    """Compare only a pre-authorized pair, without asserting cause or first-ever execution."""
    states = ("passed", "failed", "unknown")
    for state in (previous, current):
        if type(state) is not dict or not 1 <= len(state) <= 64:
            raise ValueError("INVALID_RESULTS")
        for key, value in state.items():
            if type(key) is not str or not 1 <= len(key) <= 40 or not key.isascii():
                raise ValueError("INVALID_RESULTS")
            if any(not (c.isalnum() or c in "_.-") for c in key) or type(value) is not str or value not in states:
                raise ValueError("INVALID_RESULTS")
    if previous.keys() != current.keys():
        raise ValueError("INVALID_RESULTS")
    labels = (
        ("stable_pass", "regressed", "unconfirmed"),
        ("recovered", "repeated_failure", "unconfirmed"),
        ("first_pass", "first_failure", "unknown"),
    )
    return tuple((key, labels[states.index(previous[key])][states.index(current[key])]) for key in sorted(previous))


def retest_order(rows: tuple) -> tuple:
    if type(rows) is not tuple or not 1 <= len(rows) <= 64:
        raise ValueError("invalid input")
    aliases = set()
    for row in rows:
        if type(row) is not tuple or len(row) != 4 or any(type(v) is not str for v in row):
            raise ValueError("invalid input")
        alias, current, previous, impact = row
        if (
            not 1 <= len(alias) <= 40
            or not alias.isascii()
            or any(not (c.isalnum() or c in "_.-") for c in alias)
            or current not in ("passed", "failed", "unknown")
            or previous not in ("passed", "failed", "unknown")
            or impact not in ("recheck", "unknown", "no_known_impact")
            or alias in aliases
        ):
            raise ValueError("invalid input")
        aliases.add(alias)
    # Stable within each reason. A passing check for this exact version
    # supersedes an earlier failure, regardless of potential impact.
    priority = ("review_failure", "prior_failure", "affected", "unmapped", "no_known_impact")
    buckets = {reason: [] for reason in priority}
    for alias, current, previous, impact in rows:
        if current == "passed":
            continue
        if current == "failed":
            reason = "review_failure"
        elif previous == "failed":
            reason = "prior_failure"
        else:
            reason = {"recheck": "affected", "unknown": "unmapped", "no_known_impact": "no_known_impact"}[impact]
        buckets[reason].append((alias, reason))
    return tuple(row for reason in priority for row in buckets[reason])


def check_mapping(affected: tuple, checks: tuple) -> tuple:
    if type(affected) is not tuple or type(checks) is not tuple or len(affected) > 200 or len(checks) > 64:
        raise ValueError
    allowed = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")

    def valid(label):
        return type(label) is str and 1 <= len(label) <= 64 and all(c in allowed for c in label)

    names = {}
    for label in affected:
        if not valid(label) or label in names:
            raise ValueError
        names[label] = 0
    ranks = {"passed": 1, "unknown": 2, "failed": 3}
    occurrences = 0
    for check in checks:
        if type(check) is not tuple or len(check) != 2:
            raise ValueError
        state, labels = check
        if type(state) is not str or state not in ranks or type(labels) is not tuple or len(labels) > 200:
            raise ValueError
        occurrences += len(labels)
        if occurrences > 1000:
            raise ValueError
        seen = set()
        for label in labels:
            if not valid(label) or label in seen:
                raise ValueError
            seen.add(label)
            if label in names:
                names[label] = max(names[label], ranks[state])
    statuses = ("unmapped", "mapped_pass", "mapped_pending", "mapped_failure")
    return tuple((label, statuses[names[label]]) for label in sorted(names))
