"""Private, local reference lookup. Only an operator can select IDs for a subsequent grant."""

import hashlib
import json
import re
import time
from pathlib import Path

from ..application import host_background as bg
from ..config import truth_db_path
from ..governance.project_access import ProjectAccessRegistry
from ..governance.secrets import contains_secret
from ..pipeline.lexical import lexical_scores, tokenize
from ..storage.episode_dependencies import marked
from ..storage.project_state import IDENTITY_FIELDS
from .ingest import _reject, _target, _unique


def _require(value):
    if not value:
        raise ValueError


_SEPARATORS = (". Cause: ", ". When: ", ". Solution: ")


def _case_request(raw):
    data = json.loads(raw.decode(), object_pairs_hook=_unique, parse_constant=_reject)
    _require(type(data) is dict and data.keys() == {"problem", "condition"})
    for value in data.values():
        _require(
            bg._id(value)
            and value == value.strip()
            and value.isprintable()
            and not contains_secret(value)
            and not bg._UNSAFE.search(value)
            and not any(sep in value for sep in _SEPARATORS)
        )
    return data["problem"], data["condition"]


def _fields(text):
    # One strict ordered parser for the visible claim. Historical free-form
    # reports are not a structured proof: every reserved separator must occur
    # exactly once and in order, so no field can embed one and no boundary is
    # ever guessed. Returns (problem, cause, condition, solution) or None.
    if not text.startswith("Problem: ") or any(text.count(s) != 1 for s in _SEPARATORS):
        return None
    rest = text.removeprefix("Problem: ")
    values = []
    for sep in _SEPARATORS:
        field, found, rest = rest.partition(sep)
        if not found:
            return None
        values.append(field)
    if not all(x and x == x.strip() for x in (*values, rest)):
        return None
    return (*values, rest)


def _problem(text, condition):
    fields = _fields(text)
    return fields[0] if fields and fields[2] == condition else None


def _pool(db, identity, terms, token, condition=None, query=None, *, recent=False, required=()):
    binding, _, _, tenant, user = identity
    now = bg._utcnow()
    # Only bound parameters, never raw query syntax. Han bigrams also match
    # within a word where ordinary FTS token boundaries would miss a result.
    overlap = " OR ".join("instr(lower(fact_claim),?)>0" for _ in terms)
    priority = ""
    extra = ""
    params = (tenant, user, now, now, binding, *terms)
    if condition is not None:
        # Prioritize exact reports before applying the window. Words in the
        # solution must not displace older reports of the same problem.
        body = "substr(fact_claim,10,instr(fact_claim,'. Cause: ')-10)"
        overlap = " OR ".join([body + "=?", *(f"instr(lower({body}),?)>0" for _ in terms)])
        priority = f"({body}=?) DESC, "
        params = (tenant, user, now, now, binding, query, *terms)
        extra = """ AND substr(fact_claim,1,9)='Problem: ' AND memory_type='episodic_event' AND instr(fact_claim,?)>0
          AND EXISTS(SELECT 1 FROM memory_annotations WHERE memory_id=memories.id
                     AND reason GLOB 'experience-v2:*')"""
        params += (". When: " + condition + ". Solution: ", query)
    if recent:
        overlap = "1"
        priority = ""
        params = (tenant, user, now, now, binding)
        if condition is not None:
            params += (". When: " + condition + ". Solution: ",)
    if required:
        # Bound before the window, then enforce whole identifiers below.
        overlap = " AND ".join("instr(fact_claim,?)>0" for _ in required)
        params = (tenant, user, now, now, binding, *required)
    rows = db.execute(
        "SELECT id,fact_claim FROM memories WHERE "
        + bg._VISIBLE
        + " AND ("
        + overlap
        + ")"
        + extra
        + " ORDER BY "
        + priority
        + "created_at DESC,id LIMIT 129",
        params,
    ).fetchall()
    items = {}
    for row in rows[:128]:
        mid, text = row["id"], row["fact_claim"]
        if (
            not bg._id(mid)
            or not mid.isprintable()
            or token in mid
            or contains_secret(mid)
            or not bg._id(text)
            or any(not re.search(r"(?<!\w)" + word + r"(?!\w)", text) for word in required)
            or token in text
        ):
            continue
        items[mid] = dict(id=mid, sha256=hashlib.sha256(text.encode()).hexdigest())
    found = bg._eligible(db, {"items": items}, identity)
    if condition is not None:
        found = {mid: r for mid, r in found.items() if marked(r) and _problem(r["fact_claim"], condition)}
    return found, len(rows) > 128


def _dependencies(db, identity, target, pool, evidence, token):
    links = set()
    if evidence is not None:
        mid, digest, location = evidence.rsplit(":", 2)
        _require(target == location and bg._id(mid) and token not in mid)
        items = {mid: dict(id=mid, sha256=digest)}
        _require(mid in bg._eligible(db, {"items": items}, identity))
    # Bind the same manifest that visible() just checked under this transaction.
    versions = {}
    for key in pool:
        reason = db.execute("SELECT reason FROM memory_annotations WHERE memory_id=?", (key,)).fetchone()[0]
        versions[key] = hashlib.sha256(reason.encode()).hexdigest()
        if evidence is not None and [mid, digest] in json.loads(reason.split(":", 2)[2]):
            links.add(key)
    return links, versions


def discover(
    root,
    project,
    registry,
    credential,
    raw,
    *,
    expected_target=None,
    cases=False,
    hybrid=False,
    reference_search=False,
    model_dir=None,
    minimum=None,
    evidence=None,
):
    try:
        _require(root.is_dir() and 0 < len(raw) <= 1024)
        _require(type(hybrid) is bool and (not hybrid or cases is True))
        _require(type(reference_search) is bool)
        required = ()
        if reference_search:
            _require(cases is False and not hybrid and evidence is None)
            request = json.loads(raw.decode(), object_pairs_hook=_unique, parse_constant=_reject)
            _require(type(request) is dict and request.keys() == {"query", "required"})
            query, words = request["query"], request["required"]
            _require(type(query) is str and type(words) is list and len(words) <= 4)
            _require(
                all(
                    type(w) is str and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{1,63}", w) and not contains_secret(w)
                    for w in words
                )
            )
            _require(len(set(words)) == len(words) and (words or model_dir is not None))
            required = tuple(words)
            hybrid = True
        _require(evidence is None or (hybrid and type(evidence) is str and len(evidence) <= 512))
        _require(
            (model_dir is None and minimum is None)
            or (hybrid and model_dir is not None and type(minimum) in (int, float) and 0 <= minimum <= 1)
        )
        condition = None
        if cases:
            query, condition = _case_request(raw)
        elif not reference_search:
            query = raw.decode().removesuffix("\n").removesuffix("\r")
        _require(query.isprintable() and query.strip() and not contains_secret(query))
        terms = list(dict.fromkeys(tokenize(query)))
        if len(terms) > 1:
            terms = [v for v in terms if len(v) > 1]
        _require(terms or cases or required)
        # Pin both input files once. The same inodes must survive the first
        # authorize and both snapshots: a byte-identical swap at either path is
        # a different input than the one the operator authorized, not a copy.
        pinned = tuple(bg._identity(path, root, root) for path in (registry, credential))
        token = bg._reader(credential)
        _require(token not in query and token not in (condition or ""))
        _require(all(token not in word for word in required))

        def pinned_pair():
            _require(tuple(bg._identity(path, root, root) for path in (registry, credential)) == pinned)

        live = ProjectAccessRegistry.open_existing(registry).authorize(token, "recall")
        pinned_pair()
        scope = {k: live[k] for k in IDENTITY_FIELDS}
        _require(scope["project_id"] == project and scope["user_id"] and scope["tenant_id"])
        cfg = dict(
            registry=str(registry),
            reader=str(credential),
            binding_id=live["binding_id"],
            memory_space_id=live["memory_space_id"],
        )
        identity = (scope["tenant_id"], scope["user_id"], project)

        def snapshot():
            # The pin inside _project_read starts when the snapshot starts; it
            # cannot see a swap that landed between the first authorize and here.
            pinned_pair()
            with bg._project_read(cfg, root, root, identity, None, operator=True) as (pin, db, expected, check):
                _require(bg._reader(credential) == token)
                database = truth_db_path(Path(live["palace"]))
                _require(db.execute("PRAGMA database_list").fetchone()[2] == str(database))
                target = _target(scope, registry, database)
                _require(expected_target is None or target == expected_target)
                # A large search may fail closed rather than pinning a writer indefinitely.
                deadline = time.monotonic() + 0.35
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                pool, limited = _pool(db, expected, terms[:12], token, condition, query, required=required)
                links, versions = set(), {}
                if hybrid:
                    if not required and (model_dir is not None or evidence is not None):
                        recent, more = _pool(db, expected, terms[:12], token, condition, query, recent=True)
                        limited = limited or more
                        pool.update(recent)
                    if cases:
                        links, versions = _dependencies(db, expected, target, pool, evidence, token)
                rows = {mid: (row["fact_claim"], row["memory_type"], row["created_at"]) for mid, row in pool.items()}
                check()
                # Original pair still in place after the final authority check,
                # before the locks are released.
                pinned_pair()
                return pin, target, rows, limited, links, versions

        before = snapshot()
        _, target, rows, limited, links, _ = before
        documents, fields = {}, {}
        for mid, row in rows.items():
            if not cases:
                documents[mid] = row[0]
                continue
            # Project the SAME visible text the candidate will carry, under the
            # exact requested condition. Ambiguous text is never delivered.
            parsed = _fields(row[0])
            if parsed is None or parsed[2] != condition:
                continue
            fields[mid] = parsed
            documents[mid] = parsed[0]
        scores = lexical_scores(" ".join((query, *required)), list(documents.items()), strong_terms_only=True)
        if required:
            # Exact identifiers explicitly selected by the operator have already
            # passed whole-word intersection. They are not accidental overlaps.
            anchors = lexical_scores(" ".join(required), list(documents.items()))
            scores = {mid: max(score, anchors[mid]) for mid, score in scores.items()}
        exact = {mid for mid, text in documents.items() if cases and text == query}
        order = sorted(
            (k for k in scores if k in exact or scores[k] > 0), key=lambda k: (k not in exact, -scores[k], k)
        )
        extra = {}
        if hybrid:
            from ..algorithms import case_fusion

            provider = "disabled" if model_dir is None else "no_candidates"
            dense = None
            if model_dir is not None and documents:
                try:
                    provider, dense = case_fusion.encode(model_dir, query, documents)
                except Exception:
                    provider = "unavailable"
            details, stats = case_fusion.rank(query, documents, scores, dense, links, minimum)
            order = list(details)
            limited = limited or stats["eligible"] > 3
            if reference_search:
                stats["version"] = "reference-v1"
            extra["fusion"] = dict(**stats, provider=provider, minimum=minimum, evidence=evidence is not None)
        candidates = []
        for mid in order[:3]:
            text, kind, created = rows[mid]
            digest = hashlib.sha256(text.encode()).hexdigest()
            candidates.append(
                dict(text=text, kind=kind, recorded_at=created, handoff_reference=f"{mid}:{digest}:{target}")
            )
            if cases:
                candidates[-1].update(
                    match="exact_problem" if mid in exact else "related_problem",
                    condition=condition,
                    lexical_score=scores[mid],
                    next_step="recheck_environment_and_outcome",
                )
                # An operator report for review only, not causal proof or authority.
                candidates[-1]["case_detail"] = dict(
                    problem=fields[mid][0],
                    cause=fields[mid][1],
                    condition=fields[mid][2],
                    solution=fields[mid][3],
                    authority="operator_report",
                )
            if hybrid:
                candidates[-1]["fusion"] = details[mid]
                if mid not in exact and not scores[mid]:
                    candidates[-1]["match"] = "semantic_problem" if cases else "semantic_reference"
        truncated = limited or len(terms) > 12 or len(order) > 3
        if reference_search:
            from ..algorithms.reference_risk import compare_references
            from .reference_review import review_actions, review_guidance, review_panel

            # Summarize only the delivered slice. A warning cannot grant access.
            pairs = compare_references(tuple(c["text"] for c in candidates))
            extra["review"] = review_panel(len(candidates), pairs, truncated=truncated)
            # Advisory checklist from the same visible count, pairs and truncation.
            extra["review_actions"] = review_actions(len(candidates), pairs, truncated=truncated)
            # Search-level guidance from the same visible slice; codes only.
            extra["review_guidance"] = review_guidance(len(candidates), pairs, truncated=truncated)
        _require(snapshot() == before)
        return dict(
            **extra,
            state="review",
            authority="reference_only",
            candidates=candidates,
            truncated=truncated,
        )
    except Exception:
        raise ValueError("LOOKUP_UNAVAILABLE") from None
