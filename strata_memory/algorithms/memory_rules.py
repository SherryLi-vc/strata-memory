"""Read-only diagnostics for scoped personal supersession metadata, never authorization."""

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, fields
from datetime import datetime

RULES = ("MRC-001", "MRC-002", "MRC-003", "MRC-004", "MRC-009")
LIMIT = 50000


@dataclass(frozen=True, slots=True)
class Record:
    id: str
    tenant_id: str
    user_id: str
    memory_type: str
    status: str
    supersedes_id: str | None
    superseded_by: str | None
    created_at: str
    valid_from: str | None
    valid_to: str | None
    expires_at: str | None


COLUMNS = tuple(f.name for f in fields(Record))


def _values(row):
    return tuple(getattr(row, k) for k in COLUMNS)


def _cycles(graph):
    # Explicit DFS stacks keep deep, valid histories out of Python's recursion limit.
    reverse = {k: [] for k in graph}
    for node, targets in graph.items():
        for target in targets:
            reverse[target].append(node)
    seen = set()
    order = []
    for root in graph:
        stack = [(root, False)]
        while stack:
            node, done = stack.pop()
            if done:
                order.append(node)
            elif node not in seen:
                seen.add(node)
                stack.append((node, True))
                stack.extend((k, False) for k in graph[node])
    cyclic = set()
    while order:
        root = order.pop()
        if root not in seen:
            continue
        component = set()
        pending = [root]
        while pending:
            node = pending.pop()
            if node in seen:
                seen.remove(node)
                component.add(node)
                pending.extend(reverse[node])
        if len(component) > 1 or root in graph[root]:
            cyclic.update(component)
    return cyclic


def _time(value):
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        raise ValueError
    return datetime.fromisoformat(value)


def _interval(row):
    try:
        created, start, end, expiry = map(_time, (row.created_at, row.valid_from, row.valid_to, row.expires_at))
        if created is None:
            return False
        if start and end and end <= start:
            # Native archive and insert timestamps have only second precision.
            if not (row.status == "archived" and created == start == end and not start.microsecond):
                return False
        return not expiry or expiry > (start or created)
    except (ValueError, OverflowError):
        return False


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def check(scope, snapshot, checks=RULES, *, deletions=None, vector_hits=None):
    """Inspect one complete tenant/user snapshot. External and missing links look identical."""
    if (
        type(scope) is not tuple
        or len(scope) != 2
        or not all(type(x) is str and len(x) <= 256 for x in scope)
        or not scope[1].strip()
        or type(snapshot) is not tuple
        or len(snapshot) > LIMIT
        or type(checks) is not tuple
        or not checks
        or not set(checks) <= set(RULES)
    ):
        raise ValueError("INVALID_RULE_SCOPE")
    rows = {}
    for r in snapshot:
        if (
            type(r) is not Record
            or any(x is not None and (type(x) is not str or len(x) > 256) for x in _values(r))
            or (r.tenant_id, r.user_id) != scope
            or not r.id
            or r.id in rows
            or not r.memory_type
        ):
            raise ValueError("INVALID_RULE_INPUT")
        rows[r.id] = r
    keys = sorted(rows)
    if deletions is not None:
        if (
            type(deletions) is not frozenset
            or len(deletions) > LIMIT
            or any(type(k) is not str or not 0 < len(k) <= 256 for k in deletions)
            or vector_hits is not None
            and (type(vector_hits) is not frozenset or not vector_hits <= deletions)
        ):
            raise ValueError("INVALID_WATERMARK")
        checks = (*checks, "MRC-007")
    elif vector_hits is not None:
        raise ValueError("INVALID_WATERMARK")
    revision = _digest(
        [
            "personal-links/1",
            scope,
            [_values(rows[k]) for k in keys],
            sorted(deletions) if deletions is not None else None,
            sorted(vector_hits) if vector_hits is not None else None,
        ]
    )
    counts = dict.fromkeys(checks, 0)
    samples = []
    graph = {k: set() for k in rows}

    def flag(key, rule, expected, observed, repair):
        if rule not in counts:
            return
        counts[rule] += 1
        if len(samples) < 100:
            ref = (
                key
                if key not in (deletions or ()) and re.fullmatch("[0-9a-f]{16}", key)
                else "opaque-" + _digest([scope, key])[:24]
            )
            samples.append(
                dict(
                    rule_id=rule,
                    severity="critical" if rule in ("MRC-004", "MRC-007") else "error",
                    affected_ref=ref,
                    expected=expected,
                    observed=observed,
                    recommendation=repair,
                )
            )

    for key in sorted(deletions or ()):
        if key in rows:
            flag(key, "MRC-007", "absent", "canonical_reappearance", "isolate_record")
        if vector_hits is not None and key in vector_hits:
            flag(key, "MRC-007", "absent", "sqlite_vector_residue", "isolate_index")

    for key in keys:
        row = rows[key]
        for target, back, forward in (
            (row.supersedes_id, "superseded_by", True),
            (row.superseded_by, "supersedes_id", False),
        ):
            if target is None:
                continue
            other = rows.get(target)
            if other is None:
                flag(key, "MRC-001", "local_endpoint", "unavailable", "review_link")
                flag(key, "MRC-004", "verified_scope", "unverified", "isolate_link")
                continue
            if row.memory_type != other.memory_type or getattr(other, back) != key:
                flag(key, "MRC-001", "same_type_reciprocal_edge", "inconsistent", "review_link")
            # Both columns describe the SAME directed relation, never a two-way edge.
            src, dst = (key, target) if forward else (target, key)
            graph[src].add(dst)
        if not _interval(row):
            flag(key, "MRC-003", "ordered_explicit_bounds", "invalid_or_ambiguous", "review_timestamps")
        if (
            row.superseded_by is not None
            and (row.status != "archived" or row.valid_to is None)
            or row.status == "active"
            and row.valid_to is not None
        ):
            flag(key, "MRC-009", "retired_predecessor", "status_mismatch", "review_transition")
    for key in sorted(_cycles(graph)):
        flag(key, "MRC-002", "acyclic", "cycle", "isolate_chain")
    total = sum(counts.values())
    return dict(
        status="issues" if total else "ok",
        run_id=secrets.token_hex(16),
        revision=revision,
        coverage="personal_supersession_metadata",
        rows=len(rows),
        counts=counts,
        issues=samples,
        omitted=total - len(samples),
        read_only=True,
    )
