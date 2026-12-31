"""Private development replay, never an inference, approval or billing service."""

import hashlib
import importlib
import json
from dataclasses import asdict, replace
from datetime import datetime, timezone
from fractions import Fraction

from ..algorithms import contracts, graph
from ..algorithms import decision_contracts as d
from ..intelligence.providers.openrouter_jev import parse_jev_response
from ..pipeline.value import _digest
from . import assessment as _assessment
from .assessment import _DEC, _SAL, _policy, _require, _snapshot

_VERSION = "assessment-replay/1"
_ORDERS = ("normal", "reverse")
_MAX_EPOCH = 2**63 - 1
_PROPOSAL_KEYS = {"version", "domain", "rule", "revision", "prior_revision", "protected", "ticket"}
_PROPOSAL_RULES = {
    "decision": ("equivalent", "supersedes", "contradicts", "unknown"),
    "salience": ("retain", "review", "skip"),
}
_PROPOSAL_ACTIONS = {"contradicts": "inspect_conflict", "supersedes": "verify_replacement"}
_HEX = frozenset("0123456789abcdef")
_HISTORY_MODULE = "strata_memory.algorithms.decision_windows"
_HISTORY_STATUSES = frozenset({"future", "past", "active", "shadowed"})


def _hex64(value):
    return type(value) is str and len(value) == 64 and all(c in _HEX for c in value)


def _unique(pairs):
    _require(len(dict(pairs)) == len(pairs))
    return dict(pairs)


def _request(snapshot, order, identity):
    scope, state, result = snapshot
    questions = _DEC if result["domain"] == "decision" else _SAL
    if order == "reverse":
        questions = tuple(replace(q, criteria=q.criteria[::-1]) for q in questions)
    ref = _digest([asdict(scope), state, result])
    req = d.DecisionRequest(
        "strata.decision/1",
        _digest([_VERSION, ref, order, identity]),
        result["domain"],
        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        questions,
        d.RequestedModel("openrouter", d.MODEL),
        d.DecisionScope(**asdict(scope)),
        ref,
        None,
    )
    # Wire alone omits authorization and purpose. Bind both without exposing state.
    binding = _digest([req.request_id, hashlib.sha256(d.encode_jev_request(req)).hexdigest()])
    return req, binding


def _parse(record, binding, request, identity):
    _require(type(record) is dict and record.keys() == {"binding", "payload"} and record["binding"] == binding)
    raw = record["payload"]
    _require(type(raw) is str)
    try:
        result = parse_jev_response(request, raw.encode(), observed_at=datetime.now(timezone.utc)).response
        model = result.model
        if result.status == "ok" and (model.provider, model.model_revision, model.calibration_revision) == identity:
            return {a.id: a for a in result.answers}
    except (ValueError, ArithmeticError, TypeError, RecursionError):
        pass
    return None


def _ratio(n, d):
    return float(n / d) if d else None


def _question(rows):
    # Evaluate the normal order only. Never double count the reversed control.
    bins = [[] for _ in range(10)]
    scored = []
    paired = agree = valid = correct = 0
    for gold, a, other in rows:
        if a is None:
            continue
        hit = int(a.choice == gold)
        valid += 1
        correct += hit
        if other is not None:
            paired += 1
            agree += a.choice == other.choice
        if a.probabilities is None:
            continue
        p = {v.key: Fraction(v.value) for v in a.probabilities}
        confidence = p[a.choice]
        loss = sum((v - int(k == gold)) ** 2 for k, v in p.items())
        bins[min(9, int(confidence * 10))].append(confidence - hit)
        scored.append((confidence, hit, a.choice, loss))
    risk = {}
    for threshold in (0.0, 0.5, 0.7, 0.9, 1.0):
        selected = [hit for p, hit, label, _ in scored if p >= Fraction(str(threshold)) and label != "unknown"]
        risk[str(threshold)] = dict(
            coverage=len(selected) / len(rows), risk=_ratio(len(selected) - sum(selected), len(selected))
        )
    return dict(
        valid=valid,
        correct=correct,
        probability_rows=len(scored),
        paired=paired,
        agreement=_ratio(agree, paired),
        brier=_ratio(sum(x[3] for x in scored), len(scored)),
        ece=_ratio(sum(abs(sum(b)) for b in bins), len(scored)),
        risk=risk,
    )


def _audit(config, user, session, raw):
    _require(type(raw) is bytes and 0 < len(raw) <= 4194304)
    data = json.loads(raw.decode(), object_pairs_hook=_unique)
    _require(type(data) is dict and data.keys() == {"provider", "revision", "calibration", "cases"})
    identity = tuple(data[k] for k in ("provider", "revision", "calibration"))
    _require(all(type(x) is str and 0 < len(x) <= 128 and x.strip() == x and x.isprintable() for x in identity))
    cases = data["cases"]
    _require(type(cases) is list and 1 <= len(cases) <= 32)
    keys = []
    for case in cases:
        _require(type(case) is dict and case.keys() - set(_ORDERS) == {"memory", "prior", "expected"})
        pair = case["memory"], case["prior"]
        _require(type(pair[0]) is str and (pair[1] is None or type(pair[1]) is str))
        _require(pair not in keys and all(x is None or 0 < len(x) <= 128 for x in pair))
        keys.append(pair)
    _require(len({prior is None for _, prior in keys}) == 1)

    def snapshot():
        return [_snapshot(config, user, session, mid, prior, None) for mid, prior in keys]

    initial = snapshot()
    domain = initial[0][2]["domain"]
    questions = _DEC if domain == "decision" else _SAL
    labels = {q.id: {c.label for c in q.criteria} for q in questions}
    rows = {q.id: [] for q in questions}
    if domain == "salience":
        labels["policy"] = {"retain", "skip", "review"}
    stats = {key: dict(valid=0, missing=0, invalid=0, correct=0) for key in _ORDERS}
    bindings = []
    rules = 0
    for case, snap in zip(cases, initial, strict=True):
        gold = case["expected"]
        _require(
            type(gold) is dict
            and gold.keys() == labels.keys()
            and all(gold[k] in choices for k, choices in labels.items())
        )
        target = gold["relation" if domain == "decision" else "policy"]
        rules += snap[2]["rule"] == target
        samples = []
        pins = {}
        for order in _ORDERS:
            req, pin = _request(snap, order, identity)
            pins[order] = pin
            answers = None
            if order in case:
                answers = _parse(case[order], pin, req, identity)
            if answers:
                choice = _policy(snap[2], {k: a.choice for k, a in answers.items()})
                stats[order]["valid"] += 1
                stats[order]["correct"] += choice == target
            else:
                stats[order]["invalid" if order in case else "missing"] += 1
            samples.append(answers or {})
        bindings.append(pins)
        for key in rows:
            rows[key].append((gold[key], samples[0].get(key), samples[1].get(key)))
    result = dict(
        version=_VERSION,
        batch=hashlib.sha256(raw).hexdigest(),
        domain=domain,
        bindings=bindings,
        cases=len(cases),
        rules=dict(correct=rules),
        questions={k: _question(v) for k, v in rows.items()},
        provider_calls=0,
        authority="unverified_replay",
        **stats,
    )
    _require(snapshot() == initial)
    return result


def audit(config, user_id, session_id, raw):
    try:
        return _audit(config, user_id, session_id, raw)
    except Exception:
        raise ValueError("AUDIT_UNAVAILABLE") from None


def _incomplete(status):
    # Failure carries no epoch, counts, ids or reasons: status is the whole signal.
    return dict(status=status, coverage="incomplete", path=[], advisory=True)


def _timeline_inputs(scope, root, as_of, known_at, max_nodes):
    """Refuse malformed callers before the engine is looked up or called."""
    if type(scope) is not contracts.Scope:
        raise ValueError("TIMELINE_INPUT")
    contracts.validate_fields(scope)
    graph._check_id(root)
    # Exact UTC datetimes only: no naive values, other offsets, strings or subclasses.
    for value in (as_of, known_at):
        if type(value) is not datetime or value.tzinfo is not timezone.utc:
            raise ValueError("TIMELINE_INPUT")
    if type(max_nodes) is not int or not 1 <= max_nodes <= 256:
        raise ValueError("TIMELINE_INPUT")


def _timeline_reply(reply, root, max_nodes):
    """Accept only the exact engine shape; a truncated or odd reply is unavailable."""
    if type(reply) is not tuple or len(reply) != 2:
        raise ValueError("TIMELINE_REPLY")
    epoch, path = reply
    if type(epoch) is not int or not 0 < epoch <= _MAX_EPOCH:
        raise ValueError("TIMELINE_REPLY")
    if type(path) is not tuple or not 1 <= len(path) <= max_nodes:
        raise ValueError("TIMELINE_REPLY")
    seen = set()
    for item in path:
        if type(item) is not tuple or len(item) != 2:
            raise ValueError("TIMELINE_REPLY")
        node, revision = item
        graph._check_id(node)
        if type(revision) is not int or not 0 < revision <= _MAX_EPOCH or node in seen:
            raise ValueError("TIMELINE_REPLY")
        seen.add(node)
    if path[-1][0] != root:
        raise ValueError("TIMELINE_REPLY")
    return epoch, path


def timeline(db, *, scope, root, as_of, known_at, max_nodes=64):
    """Local, advisory snapshot of one decision dependency path.

    This projects a result from the dedicated graph engine; it never derives a
    path itself and never grants permission, eligibility or approval.
    """
    try:
        _timeline_inputs(scope, root, as_of, known_at, max_nodes)
        engine = getattr(graph, "decision_path", None)
        if not callable(engine):
            raise ValueError("TIMELINE_ENGINE")
    except Exception:
        return _incomplete("unavailable")
    try:
        reply = engine(db, scope=scope, root=root, as_of=as_of, known_at=known_at, max_nodes=max_nodes)
    except ValueError as error:
        # Only the engine's two fixed codes are distinguished; nothing else leaks.
        code = str(error)
        if code == "DECISION_GAP":
            return _incomplete("gap")
        if code == "DECISION_BUDGET":
            return _incomplete("budget")
        return _incomplete("unavailable")
    except Exception:
        return _incomplete("unavailable")
    try:
        epoch, path = _timeline_reply(reply, root, max_nodes)
    except Exception:
        return _incomplete("unavailable")
    return dict(
        status="ready",
        coverage="snapshot_only",
        epoch=epoch,
        as_of=as_of.isoformat(),
        known_at=known_at.isoformat(),
        path=[dict(id=node, revision=revision) for node, revision in path],
        advisory=True,
    )


def _history_incomplete(status):
    # Failure carries no epoch, counts, ids or reasons: status is the whole signal.
    return dict(status=status, coverage="incomplete", advisory=True, revisions=[])


def _history_rows(rows, known_at, max_versions):
    """Accept only exact engine rows: this node's revisions 1..n in append order."""
    # More rows than requested is a malformed reply, never a budget code.
    if type(rows) is not tuple or not 1 <= len(rows) <= max_versions:
        raise ValueError("HISTORY_ROWS")
    previous = None
    for index, row in enumerate(rows, 1):
        if type(row) is not tuple or len(row) != 3:
            raise ValueError("HISTORY_ROWS")
        revision, effective_from, recorded_at = row
        if type(revision) is not int or revision != index:
            raise ValueError("HISTORY_ROWS")
        for value in (effective_from, recorded_at):
            if type(value) is not datetime or value.tzinfo is not timezone.utc:
                raise ValueError("HISTORY_ROWS")
        # The knowledge cutoff is inclusive; a future-effective version is legitimate.
        if recorded_at > known_at or (previous is not None and recorded_at <= previous):
            raise ValueError("HISTORY_ROWS")
        previous = recorded_at
    return rows


def _history_view(rows, view, as_of):
    """Cross-check the window engine's reply against the rows; never recompute it."""
    if type(view) is not tuple or len(view) != len(rows):
        raise ValueError("HISTORY_VIEW")
    # Rows ascend by revision, so the last entry of each effective start is its winner.
    winners = {}
    for revision, effective_from, _ in rows:
        winners[effective_from] = revision
    starts = sorted(winners)
    ends = {}
    for row, item in zip(rows, view, strict=True):
        if type(item) is not tuple or len(item) != 3:
            raise ValueError("HISTORY_VIEW")
        revision, status, valid_to = item
        if type(revision) is not int or revision != row[0]:
            raise ValueError("HISTORY_VIEW")
        if type(status) is not str or status not in _HISTORY_STATUSES:
            raise ValueError("HISTORY_VIEW")
        if valid_to is not None and (type(valid_to) is not datetime or valid_to.tzinfo is not timezone.utc):
            raise ValueError("HISTORY_VIEW")
        if status == "shadowed":
            # Only an earlier entry of a same-time tie has no interval at all.
            if valid_to is not None or revision == winners[row[1]]:
                raise ValueError("HISTORY_VIEW")
            continue
        if revision != winners[row[1]] or row[1] in ends:
            raise ValueError("HISTORY_VIEW")
        ends[row[1]] = valid_to
    # Every distinct start has exactly one winner, ending half-open at the next start or None.
    if len(ends) != len(starts):
        raise ValueError("HISTORY_VIEW")
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else None
        if ends[start] != end:
            raise ValueError("HISTORY_VIEW")
    # Each status follows [start, end) against as_of; at most one window is active.
    active = 0
    for row, item in zip(rows, view, strict=True):
        if item[1] == "shadowed":
            continue
        start, valid_to = row[1], item[2]
        if as_of < start:
            expected = "future"
        elif valid_to is not None and valid_to <= as_of:
            expected = "past"
        else:
            expected = "active"
        if item[1] != expected:
            raise ValueError("HISTORY_VIEW")
        active += expected == "active"
    if active > 1:
        raise ValueError("HISTORY_VIEW")
    revisions = []
    for row, item in zip(rows, view, strict=True):
        revision, effective_from, recorded_at = row
        revisions.append(
            dict(
                revision=revision,
                previous_revision=revision - 1 if revision > 1 else None,
                effective_from=effective_from.isoformat(),
                recorded_at=recorded_at.isoformat(),
                status=item[1],
                valid_to=None if item[2] is None else item[2].isoformat(),
            )
        )
    return revisions


def history(db, *, scope, root, as_of, known_at, max_versions=64):
    """Local, advisory history of one decision node's revisions as known at known_at.

    This projects results from the dedicated graph engine and the pure window
    engine; it derives no windows itself and proves no dependency closure,
    current eligibility or approval.
    """
    try:
        _timeline_inputs(scope, root, as_of, known_at, max_versions)
        engine = getattr(graph, "decision_revisions", None)
        if not callable(engine):
            raise ValueError("HISTORY_ENGINE")
        # Late lookup: the window engine is a separate module that may be absent.
        projector = getattr(importlib.import_module(_HISTORY_MODULE), "revision_windows", None)
        if not callable(projector):
            raise ValueError("HISTORY_ENGINE")
    except Exception:
        return _history_incomplete("unavailable")
    try:
        rows = engine(db, scope=scope, root=root, known_at=known_at, max_versions=max_versions)
    except ValueError as error:
        # Only the graph engine's two fixed codes are distinguished; nothing else leaks.
        # An exact ValueError with one exact str argument is required: no str() on
        # untrusted subclasses or objects whose text could be shaped to match a code.
        args = error.args
        if type(error) is not ValueError or len(args) != 1 or type(args[0]) is not str:
            return _history_incomplete("unavailable")
        if args[0] == "DECISION_GAP":
            return _history_incomplete("gap")
        if args[0] == "DECISION_BUDGET":
            return _history_incomplete("budget")
        return _history_incomplete("unavailable")
    except Exception:
        return _history_incomplete("unavailable")
    try:
        rows = _history_rows(rows, known_at, max_versions)
        revisions = _history_view(rows, projector(rows, as_of=as_of, known_at=known_at), as_of)
    except Exception:
        return _history_incomplete("unavailable")
    return dict(
        status="ready",
        coverage="node_history_only",
        advisory=True,
        root=root,
        as_of=as_of.isoformat(),
        known_at=known_at.isoformat(),
        revisions=revisions,
    )


def _proposal_inputs(user_id, session_id, memory_id, prior, query, dismissed):
    """Refuse malformed caller arguments before the helper is looked up or called."""
    if type(user_id) is not str or not user_id.strip():
        raise ValueError("PROPOSAL_INPUT")
    # The personal empty-session scope is a valid exact str, as in _open.
    if type(session_id) is not str:
        raise ValueError("PROPOSAL_INPUT")
    if type(memory_id) is not str or not memory_id.strip():
        raise ValueError("PROPOSAL_INPUT")
    if prior is not None and (type(prior) is not str or not prior.strip()):
        raise ValueError("PROPOSAL_INPUT")
    # Every other query check belongs to the shared assessment input validation.
    if query is not None and type(query) is not str:
        raise ValueError("PROPOSAL_INPUT")
    if dismissed is not None and not _hex64(dismissed):
        raise ValueError("PROPOSAL_INPUT")


def _proposal_view(snapshot, prior):
    """Accept only the exact seven-field proposal shape; return domain, rule, ticket."""
    # Exact key types first: a key subclass is refused before any membership or equality test.
    if type(snapshot) is not dict or not all(type(k) is str for k in snapshot):
        raise ValueError("PROPOSAL_SHAPE")
    if snapshot.keys() != _PROPOSAL_KEYS:
        raise ValueError("PROPOSAL_SHAPE")
    version = snapshot["version"]
    domain = snapshot["domain"]
    rule = snapshot["rule"]
    revision = snapshot["revision"]
    older = snapshot["prior_revision"]
    protected = snapshot["protected"]
    ticket = snapshot["ticket"]
    if type(version) is not str or version != "proposal/1":
        raise ValueError("PROPOSAL_SHAPE")
    if type(domain) is not str or domain not in _PROPOSAL_RULES:
        raise ValueError("PROPOSAL_SHAPE")
    if type(rule) is not str or rule not in _PROPOSAL_RULES[domain]:
        raise ValueError("PROPOSAL_SHAPE")
    if not _hex64(revision) or not _hex64(ticket) or type(protected) is not bool:
        raise ValueError("PROPOSAL_SHAPE")
    # The domain must agree with the caller's prior; it is never inferred from it.
    if (domain == "decision") != (prior is not None):
        raise ValueError("PROPOSAL_SHAPE")
    if domain == "decision":
        # Only the decision domain carries a distinct prior revision and never protection.
        if protected or not _hex64(older) or older == revision:
            raise ValueError("PROPOSAL_SHAPE")
    elif older is not None or (protected and rule != "retain"):
        raise ValueError("PROPOSAL_SHAPE")
    return domain, rule, ticket


def review_proposal(config, *, user_id, session_id, memory_id, prior=None, query=None, dismissed=None):
    """Local, advisory review of one proposal ticket for the caller.

    This only classifies the current proposal snapshot from the shared assessment
    layer against the caller's own rejection history. It never decides, accepts,
    persists, infers or exposes memory content, identifiers or paths.
    """
    try:
        _proposal_inputs(user_id, session_id, memory_id, prior, query, dismissed)
        # Late lookup: the helper belongs to the assessment layer and may be absent.
        helper = getattr(_assessment, "proposal_snapshot", None)
        if not callable(helper):
            raise ValueError("PROPOSAL_UNAVAILABLE")
        snapshot = helper(config, user_id=user_id, session_id=session_id, memory_id=memory_id, prior=prior, query=query)
        domain, rule, ticket = _proposal_view(snapshot, prior)
    except Exception:
        return {"state": "unavailable"}
    if dismissed is not None and dismissed == ticket:
        return {"state": "dismissed"}
    return dict(
        state="review_required",
        authority="advisory",
        domain=domain,
        rule=rule,
        ticket=ticket,
        next_action=_PROPOSAL_ACTIONS.get(rule, "review_sources"),
    )
