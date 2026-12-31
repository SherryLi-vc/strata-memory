"""Operator-declared file dependencies. Never an approval or a passing test.

inspect_trace projects one pinned requirement chain from the local
host_release engine. It proves provenance only and infers nothing else.
"""

import re

_ROLES = {
    4: ("requirement", "design", "code", "test"),
    5: ("requirement", "design", "adr", "code", "test"),
}


def compile_chains(chains, sources):
    if type(chains) is not list or not 1 <= len(chains) <= 32:
        raise ValueError("INVALID_TRACE")
    roles = {}
    edges = {}
    seen = set()
    for chain in chains:
        if (
            type(chain) is not list
            or len(chain) not in _ROLES
            or any(type(ref) is not str or ref not in sources for ref in chain)
            or tuple(chain) in seen
        ):
            raise ValueError("INVALID_TRACE")
        seen.add(tuple(chain))
        for role, ref in zip(_ROLES[len(chain)], chain, strict=True):
            if roles.setdefault(ref, role) != role:
                raise ValueError("INVALID_TRACE")
        for parent, child in zip(chain, chain[1:]):
            edges.setdefault(child, set()).add(parent)
    return {child: sorted(edges[child]) for child in sorted(edges)}


# The report never names a path, an identity or a body: only approved aliases.
_ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,47}", flags=re.ASCII)
_MAX_EPOCH = 2**63 - 1
_MAX_LINE = 2**31 - 1
_CITATION = {"commit", "line", "section_sha256"}


def _hex(value, width):
    return type(value) is str and re.fullmatch("[0-9a-f]{%d}" % width, value, flags=re.ASCII) is not None


def _alias(value):
    # Exact str only: a subclass is not an approved alias.
    return type(value) is str and _ALIAS.fullmatch(value) is not None


def _citations(report):
    """Accept only the exact engine citations; otherwise refuse the whole reply."""
    citations = report["citations"]
    if type(citations) is not dict or not 4 <= len(citations) <= 12 or not all(_alias(alias) for alias in citations):
        raise ValueError("TRACE_REPLY")
    commit = None
    for citation in citations.values():
        if (
            type(citation) is not dict
            or citation.keys() != _CITATION
            or not _hex(citation["commit"], 40)
            or not _hex(citation["section_sha256"], 64)
            or type(citation["line"]) is not int
            or not 0 < citation["line"] <= _MAX_LINE
        ):
            raise ValueError("TRACE_REPLY")
        # Every alias is pinned to one single commit; a split reply is malformed.
        if commit is not None and citation["commit"] != commit:
            raise ValueError("TRACE_REPLY")
        commit = citation["commit"]
    return citations


def _chains(report, requirement):
    """Validate the entire engine reply, then project chains whose first alias matches.

    compile_chains binds roles, so a chain is never reinterpreted here. Nothing
    is cached and no partial projection escapes a malformed reply.
    """
    if type(report) is not dict or report.keys() != {"epoch", "chains", "citations"}:
        raise ValueError("TRACE_REPLY")
    epoch = report["epoch"]
    if type(epoch) is not int or not 0 < epoch <= _MAX_EPOCH:
        raise ValueError("TRACE_REPLY")
    chains = report["chains"]
    if type(chains) is not list or not 1 <= len(chains) <= 8:
        raise ValueError("TRACE_REPLY")
    for chain in chains:
        if type(chain) is not list or len(chain) not in _ROLES or not all(_alias(ref) for ref in chain):
            raise ValueError("TRACE_REPLY")
    citations = _citations(report)
    compile_chains(chains, citations)
    if {ref for chain in chains for ref in chain} != set(citations):
        raise ValueError("TRACE_REPLY")
    rows = []
    for chain in chains:
        if chain[0] != requirement:
            continue
        row = {}
        for role, ref in zip(_ROLES[len(chain)], chain, strict=True):
            citation = citations[ref]
            row[role] = dict(
                ref=ref,
                commit=citation["commit"],
                line=citation["line"],
                section_sha256=citation["section_sha256"],
            )
        rows.append(row)
    return epoch, rows


def inspect_trace(*, root, path, scope, current, requirement, minimum_epoch=1):
    """Local, read-only view of one pinned requirement chain from host_release.

    A link proves provenance only. This layer never reads Git or files itself;
    it validates the engine reply and projects approved aliases only.

    minimum_epoch is a trusted controller-supplied lower bound for this same
    scoped local chain. It is never a grant, a persistent watermark or a record
    of historical approval: nothing is stored, and a reply at or above the
    floor is verified exactly as before while a reply below it is unavailable.
    """
    # A malformed alias or floor is a caller error, refused before any engine lookup.
    if not _alias(requirement):
        raise ValueError("TRACE_INPUT")
    # Exact plain int only: bool, float, str and int subclasses are not a floor.
    if type(minimum_epoch) is not int or not 1 <= minimum_epoch <= _MAX_EPOCH:
        raise ValueError("TRACE_INPUT")
    from . import host_release

    engine = getattr(host_release, "verify_trace", None)
    if not callable(engine):
        return dict(status="unavailable", chains=[])
    try:
        epoch, rows = _chains(engine(root=root, path=path, scope=scope, current=current), requirement)
    except ValueError:
        # Only a refusal or a malformed reply is reported as unavailable.
        # Cleanup failures (RuntimeError) and other errors are never swallowed.
        return dict(status="unavailable", chains=[])
    # The floor is applied only after the engine ran, so its cleanup failure
    # semantics are unchanged. Equality verifies; only a lower epoch is hidden.
    if not rows or epoch < minimum_epoch:
        return dict(status="unavailable", chains=[])
    return dict(
        status="verified",
        epoch=epoch,
        historical_approval="unknown",
        test_result="unknown",
        chains=rows,
    )


# UX-POLICY-53: the reason codes of the pinned-policy engine, lowercased for the operator reply.
# Read-only mapping; every reply is built fresh and nothing mutable is shared between calls.
_CURRENT_REASONS = {"TRACE_MISSING": "missing", "TRACE_DENIED": "denied", "TRACE_CHANGED": "changed"}


def inspect_current_trace(*, root, path, scope, current, requirement, policy_path, policy_digest):
    """Local trusted operator only: read-only view requiring an independent, pinned current policy.

    Unlike inspect_trace, every invocation goes through host_release.verify_current_trace,
    which demands a separately published operator policy (policy_path plus the live
    policy_digest callback) in addition to the live current pin. This layer never
    reads the policy or the trace file itself, never grants anything and is never
    a writer, an authority, a historical approval, a public endpoint or MCP input.
    It cannot protect against a rollback of the trusted controller itself.

    Only the engine's exact refusal code decides the reason: missing (no policy or
    trace file), denied (untrusted input, invalid policy, retired or revoked chain,
    or any malformed reply) or changed (valid but superseded or moved during the
    read). Any other ValueError is denied by default; nothing else is swallowed.
    """
    # Same caller check as inspect_trace: a malformed alias never reaches the engine.
    if not _alias(requirement):
        raise ValueError("TRACE_INPUT")
    from . import host_release

    # Looked up late and by its own name: an absent or broken engine denies.
    # There is never a fallback to verify_trace, which needs no policy.
    engine = getattr(host_release, "verify_current_trace", None)
    if not callable(engine):
        return dict(status="unavailable", chains=[], reason="denied", action="recheck_source")
    try:
        epoch, rows = _chains(
            engine(
                root=root,
                path=path,
                scope=scope,
                current=current,
                policy_path=policy_path,
                policy_digest=policy_digest,
            ),
            requirement,
        )
    except ValueError as error:
        # Cleanup failures (RuntimeError) and other errors propagate unchanged.
        # An exact plain ValueError carrying exactly one code is the engine refusal.
        reason = "denied"
        if type(error) is ValueError and len(error.args) == 1 and type(error.args[0]) is str:
            reason = _CURRENT_REASONS.get(error.args[0], "denied")
        return dict(status="unavailable", chains=[], reason=reason, action="recheck_source")
    # A fully verified report without the requested chain is missing, not denied.
    if not rows:
        return dict(status="unavailable", chains=[], reason="missing", action="recheck_source")
    return dict(
        status="verified",
        epoch=epoch,
        historical_approval="unknown",
        test_result="unknown",
        chains=rows,
    )


def attach(catalog, changes, now):
    # A filtered graph cannot be used to infer that a test is unaffected.
    # Compute impact before projecting complete, explicitly visible chains.
    allowed = set(catalog["map_refs"])
    affected = set(changes["recheck"])
    rows = []
    for chain in catalog["trace_chains"]:
        if allowed.issuperset(chain):
            rows.append(
                dict(
                    zip(_ROLES[len(chain)], chain, strict=True),
                    basis="operator_declared",
                    check="retest" if chain[-1] in affected else "no_registered_change",
                )
            )
    if rows:
        refs = {key for chain in catalog["trace_chains"] if allowed.issuperset(chain) for key in chain}
        changes["trace_reviews"] = rows
        changes["trace_snapshot"] = dict(
            head=now["head"],
            worktree_sha256={ref: now["marks"][ref]["sha"] for ref in sorted(refs)},
            validation="unknown",
        )


def visible_retests(changes):
    """Project only valid, visible operator-declared test aliases."""
    if type(changes) is not dict or type(changes.get("state")) is not str or changes["state"] != "compared":
        return ()
    rows = changes.get("trace_reviews")
    if type(rows) is not list or not 1 <= len(rows) <= 32:
        return ()

    required = {"requirement", "design", "code", "test", "basis", "check"}
    with_adr = required | {"adr"}
    roles = ("requirement", "design", "adr", "code", "test")
    statuses = {}
    for row in rows:
        if type(row) is not dict or set(row) not in (required, with_adr):
            return ()
        if any(type(value) is not str for value in row.values()):
            return ()
        aliases = [row[role] for role in roles if role in row]
        if (
            any(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", alias, flags=re.ASCII) is None for alias in aliases)
            or len(set(aliases)) != len(aliases)
            or row["basis"] != "operator_declared"
            or row["check"] not in {"retest", "no_registered_change"}
        ):
            return ()
        test = row["test"]
        # One alias cannot be both affected and unaffected. Reject the whole
        # projection rather than choosing between contradictory declarations.
        if statuses.setdefault(test, row["check"]) != row["check"]:
            return ()
    return tuple(sorted(test for test, check in statuses.items() if check == "retest"))
