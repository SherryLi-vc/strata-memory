"""Operator-reviewed reference bundles. No model summaries or changes to original records."""

import heapq
import json
import re
import time
import unicodedata
from contextlib import closing
from itertools import combinations
from pathlib import Path

from ..config import truth_db_path
from . import value
from .duplicates import _eligible, _flags, _scores
from .value import _digest, _open, _revision

_VERSION = "complete-link/1"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS personal_bundles_v1(
 ticket TEXT PRIMARY KEY, scope TEXT NOT NULL, fingerprint TEXT NOT NULL, generation INTEGER NOT NULL,
 settings TEXT NOT NULL, saved TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, withdrawn TEXT,
 UNIQUE(scope,fingerprint,generation))""",
    """CREATE TABLE IF NOT EXISTS personal_bundle_members_v1(
 ticket TEXT NOT NULL REFERENCES personal_bundles_v1(ticket),
 mid TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 PRIMARY KEY(mid,ticket))""",
    """CREATE TRIGGER IF NOT EXISTS invalidate_bundle_v1 AFTER DELETE ON personal_bundle_members_v1
 WHEN EXISTS(SELECT 1 FROM personal_bundles_v1 WHERE ticket=old.ticket AND withdrawn IS NULL)
 BEGIN UPDATE personal_bundles_v1 SET withdrawn=CURRENT_TIMESTAMP WHERE ticket=old.ticket;
 DELETE FROM personal_bundle_members_v1 WHERE ticket=old.ticket; END""",
    """CREATE TRIGGER IF NOT EXISTS retire_visibility_bundle_v1 AFTER UPDATE OF
 expires_at,valid_from,room,is_scratch,is_negative_schema,memory_type ON memories
 BEGIN DELETE FROM personal_bundle_members_v1 WHERE mid=old.id; END""",
    """CREATE TRIGGER IF NOT EXISTS retire_edited_bundle_v1 AFTER UPDATE OF
 fact_claim,source,provenance,status,superseded_by,valid_to,tenant_id,user_id,session_id ON memories
 BEGIN DELETE FROM personal_bundle_members_v1 WHERE mid=old.id; END""",
)


def _check(cond):
    if not cond:
        raise ValueError("BUNDLE_UNAVAILABLE")


def _clusters(rows, score, minimum, *, direct=None):
    texts = [unicodedata.normalize("NFC", r["fact_claim"]) for r in rows]
    groups = {(i,): 1.0 for i in range(len(rows))}
    edges = {}
    queue = []
    blocked = 0

    def link(a, b, similarity):
        if b < a:
            a, b = b, a
        edges[a, b] = similarity
        heapq.heappush(queue, (-similarity, a, b))

    for i, j in combinations(range(len(rows)), 2):
        if any(rows[i][k] != rows[j][k] for k in ("memory_type", "room")):
            continue
        if texts[i] == texts[j]:
            link((i,), (j,), 2.0)
        elif score is not None and (similarity := score(i, j)) >= minimum:
            if _flags(texts[i], texts[j]):
                blocked += 1
                continue
            link((i,), (j,), similarity)
    if direct is not None:
        direct.update((a[0], b[0]) for a, b in edges)
    while queue:
        negative, a, b = heapq.heappop(queue)
        if a not in groups or b not in groups:
            continue
        merged = tuple(sorted(a + b))
        weakest = min(groups.pop(a), groups.pop(b), -negative)
        # A missing link (including an unsafe edge) cannot be bridged by a third record.
        for other in groups:
            if len(other) + len(merged) > 8:
                continue
            x = edges.get(tuple(sorted((a, other))))
            y = edges.get(tuple(sorted((b, other))))
            if x is not None and y is not None:
                link(merged, other, min(x, y))
        groups[merged] = weakest
    return sorted((k, round(v, 6)) for k, v in groups.items() if len(k) > 1), blocked


def _audit(rows, model, minimum, clusters, blocked, direct):
    # Connected components deliberately retain indirect links for measurement
    # only. They must not get review tickets, even for small components.
    parents = list(range(len(rows)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for i, j in sorted(direct):
        parents[root(j)] = root(i)
    parts = {}
    for i in range(len(rows)):
        parts.setdefault(root(i), []).append(i)

    def summary(groups):
        covered = sum(map(len, groups))
        saved = pairs = missing = 0
        for group in groups:
            texts = [rows[i]["fact_claim"].encode() for i in group]
            saved += sum(map(len, texts)) - sum(map(len, set(texts)))
            for edge in combinations(group, 2):
                pairs += 1
                missing += edge not in direct
        return dict(
            groups=len(groups),
            covered=covered,
            isolated=len(rows) - covered,
            largest=max(map(len, groups), default=0),
            oversized=sum(len(g) > 8 for g in groups),
            pairs=pairs,
            unsupported_pairs=missing,
            quote_bytes_saved=saved,
        )

    exact = _clusters(rows, None, None)[0] if model is not None else clusters
    return dict(
        version="bundle-comparison/1",
        linkage=_VERSION,
        model=model,
        minimum=minimum,
        snapshot=_digest([_ref(r) for r in rows]),
        scanned=len(rows),
        direct_pairs=len(direct),
        blocked_pairs=blocked,
        exact=summary([g for g, _ in exact]),
        complete=summary([g for g, _ in clusters]),
        connected=summary([g for g in parts.values() if len(g) > 1]),
    )


def _ref(r):
    return dict(
        id=r["id"],
        revision=_revision(r),
        memory_type=r["memory_type"],
        source_ref=_digest([r["source"], r["provenance"]]),
        valid_from=r["valid_from"],
        valid_to=r["valid_to"],
        expires_at=r["expires_at"],
    )


def _begin(db, write):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    _check(not db.execute("SELECT 1 FROM project_identity LIMIT 1").fetchone())
    _check(not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name GLOB 'strata_guard_*'").fetchone())


def _installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_bundles_v1'").fetchone()


def _saved(db, scope, ticket, withdraw):
    _check(_installed(db))
    saved = db.execute(
        "SELECT * FROM personal_bundles_v1 WHERE ticket=? AND scope=?", (ticket, _digest(scope))
    ).fetchone()
    _check(saved)
    if withdraw:
        db.execute(
            "UPDATE personal_bundles_v1 SET withdrawn=CURRENT_TIMESTAMP WHERE ticket=? AND withdrawn IS NULL", (ticket,)
        )
        db.execute("DELETE FROM personal_bundle_members_v1 WHERE ticket=?", (ticket,))
        db.commit()
        return dict(withdrawn=True)
    _check(saved["withdrawn"] is None)
    ids = {r[0] for r in db.execute("SELECT mid FROM personal_bundle_members_v1 WHERE ticket=?", (ticket,))}
    rows = [r for r in _eligible(db, scope) if r["id"] in ids]
    _check(2 <= len(rows) == len(ids) <= 8)
    settings = json.loads(saved["settings"])
    fingerprint = _digest([_digest(scope), settings, [_ref(r) for r in rows]])
    _check(
        settings["version"] == _VERSION
        and fingerprint == saved["fingerprint"]
        and ticket == _digest([fingerprint, saved["generation"]])
    )
    return dict(
        id=ticket,
        relation="unverified",
        settings=settings,
        members=[
            dict(**_ref(r), fact_claim=r["fact_claim"], source=r["source"], provenance=r["provenance"]) for r in rows
        ],
    )


def lifecycle_snapshot(config, *, user_id, session_id, ticket, half_life=30):
    """Read one saved reference bundle without changing its members or their value history."""
    try:
        _check(all(type(x) is str for x in (user_id, session_id, ticket)))
        _check(re.fullmatch("[0-9a-f]{64}", ticket))
        _check(type(half_life) is int and 1 <= half_life <= 36500)
        scope = (config.tenant_id, user_id, session_id)
        with closing(_open(config, user_id, session_id)) as db:
            _begin(db, False)
            rows = _eligible(db, scope)
            _check(all(type(r["fact_claim"]) is str and 0 < len(r["fact_claim"]) <= 4000 for r in rows))
            reviewed = value._review_rows(db, rows, None, half_life)
            saved = _saved(db, scope, ticket, False)
            by_reference = {}
            for item in reviewed["items"]:
                key = (item["id"], item["revision"])
                _check(key not in by_reference)
                by_reference[key] = item

            # Raw spellings and source identities are independent first-seen axes.
            # Value and reinforcement stay attached to their own member revision.
            wordings = {}
            sources = {}
            members = []
            for member in saved["members"]:
                mid = member["id"]
                item = by_reference.get((mid, member["revision"]))
                _check(type(mid) is str and mid and item is not None)
                wording = wordings.setdefault(member["fact_claim"], len(wordings) + 1)
                source = sources.setdefault(member["source_ref"], len(sources) + 1)
                band = item["band"]
                retained = item["retained"]
                effective_days = item["effective_days"]
                retention = item["retention"]
                _check(type(band) is str and type(retained) is bool)
                _check(type(effective_days) is int and effective_days >= 0)
                _check(type(retention) is float and 0 <= retention <= 1)
                members.append(
                    dict(
                        id=mid,
                        wording=wording,
                        source=source,
                        band=band,
                        retained=retained,
                        effective_days=effective_days,
                        retention=retention,
                    )
                )
            result = dict(
                ticket=ticket,
                half_life=half_life,
                kind="exact" if len(wordings) == 1 else "variant",
                wordings=len(wordings),
                sources=len(sources),
                members=members,
            )
            # Both checks precede delivery and share the reader's linearized snapshot.
            _check(rows == _eligible(db, scope))
            _check(saved == _saved(db, scope, ticket, False))
            return result
    except Exception:
        raise ValueError("LIFECYCLE_UNAVAILABLE") from None


def abstract_snapshot(config, *, user_id, session_id, ticket, expected=None):
    """Project one saved abstract without exposing its text or member identifiers."""
    try:
        _check(all(type(x) is str for x in (user_id, session_id, ticket)))
        _check(re.fullmatch("[0-9a-f]{64}", ticket))
        _check(expected is None or (type(expected) is str and re.fullmatch("[0-9a-f]{64}", expected)))
        scope = (config.tenant_id, user_id, session_id)
        with closing(_open(config, user_id, session_id)) as db:
            _begin(db, False)
            rows = _eligible(db, scope)
            saved = _saved(db, scope, ticket, False)
            from .bundle_abstract import render

            abstract = render(saved)
            members = saved["members"]
            _check(2 <= len(members) <= 8)
            _check(
                abstract["id"] == ticket
                and type(abstract["sha256"]) is str
                and re.fullmatch("[0-9a-f]{64}", abstract["sha256"])
                and (expected is None or expected == abstract["sha256"])
            )
            _check(len(abstract["sources"]) == len(members))
            for member, source in zip(members, abstract["sources"], strict=True):
                _check(
                    source
                    == {
                        k: member[k]
                        for k in ("id", "revision", "source_ref", "memory_type", "valid_from", "valid_to", "expires_at")
                    }
                )
                _check(
                    all(
                        type(member[k]) is str and re.fullmatch("[0-9a-f]{64}", member[k])
                        for k in ("revision", "source_ref")
                    )
                )

            groups = []
            covered = set()
            for quote in abstract["quotes"]:
                positions = quote["sources"]
                _check(type(positions) is list and positions)
                group = []
                for position in positions:
                    _check(
                        type(position) is int
                        and 0 <= position < len(members)
                        and position not in covered
                        and (not group or position + 1 > group[-1])
                    )
                    # Zero-based render positions must retain the exact raw
                    # spelling and provenance of their saved member revision.
                    _check(quote["text"] == members[position]["fact_claim"])
                    covered.add(position)
                    group.append(position + 1)
                groups.append(tuple(group))
            _check(len(covered) == len(members))
            result = dict(
                version="abstract-view/1",
                ticket=ticket,
                sha256=abstract["sha256"],
                groups=tuple(groups),
                members=tuple((member["revision"], member["source_ref"]) for member in members),
            )
            # Delivery is bound to one linearized, still-current saved set.
            _check(rows == _eligible(db, scope))
            _check(saved == _saved(db, scope, ticket, False))
            return result
    except Exception:
        raise ValueError("ABSTRACT_UNAVAILABLE") from None


def _target(path, scope):
    import os
    import stat

    meta = path.lstat()
    _check(
        path.is_absolute()
        and path.resolve(strict=True) == path
        and stat.S_ISREG(meta.st_mode)
        and meta.st_uid == os.getuid()
        and meta.st_nlink == 1
        and not meta.st_mode & 0o022
    )
    return _digest([str(path), meta.st_dev, meta.st_ino, scope])


def _plan(db, scope, ticket, selected, settings, target):
    from .bundle_abstract import render
    from .value import _history, _now

    now = _now()
    usage = {r["id"]: _history(db, r, now)[0] for r in selected}
    members = [dict(**_ref(r), fact_claim=r["fact_claim"]) for r in selected]
    summary = render(dict(id=ticket, members=members))
    # Bind the full evidence set, not only the deduplicated text. Neither
    # usage nor a semantic match is authority to archive a member.
    result = dict(
        policy_version="reference-plan/1",
        action="link_references",
        authority="reference_only",
        target=target,
        id=ticket,
        settings=settings,
        usage=usage,
        source_ids=[r["id"] for r in members],
        evidence_refs={r["id"]: r["source_ref"] for r in members},
        expected_versions={r["id"]: r["revision"] for r in members},
        proposed_summary=summary["quotes"],
        abstract_sha256=summary["sha256"],
        rollback="withdraw",
    )
    _check(target == _target(Path(db.execute("PRAGMA database_list").fetchone()[2]), scope))
    return dict(result, plan_sha256=_digest(result))


def run(
    config,
    *,
    user_id,
    session_id,
    minimum=None,
    model_dir=None,
    offset=0,
    limit=20,
    save=None,
    open_id=None,
    withdraw=None,
    abstract=None,
    compare=False,
    plan=None,
    approve_plan=None,
):
    ops = [v for v in (save, open_id, withdraw, abstract, plan) if v is not None]
    _check(len(ops) <= 1 and all(type(t) is str and re.fullmatch("[0-9a-f]{64}", t) for t in ops))
    _check(approve_plan is None or (plan and type(approve_plan) is str and re.fullmatch("[0-9a-f]{64}", approve_plan)))
    writing = save is not None or approve_plan is not None
    _check(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 20)
    _check(type(compare) is bool and not (compare and ops))
    _check(not (ops or compare) or (offset == 0 and limit == 20))
    _check(
        (model_dir is None and minimum is None)
        or (model_dir is not None and type(minimum) in (float, int) and 0 <= minimum <= 1)
    )
    scope = (config.tenant_id, user_id, session_id)
    key = _digest(scope)
    # SQLite resolves symlinks when opening the file. Check the configured
    # path first so a redirected palace cannot mask an approval target.
    target = _target(truth_db_path(Path(config.palace_path)), scope) if plan else None
    deadline = time.monotonic() + 30
    with closing(_open(config, user_id, session_id, withdraw is not None)) as db:
        _begin(db, withdraw is not None)
        if abstract:
            from .bundle_abstract import render

            _check(model_dir is None)
            return render(_saved(db, scope, abstract, False))
        if open_id or withdraw:
            _check(model_dir is None)
            return _saved(db, scope, open_id or withdraw, withdraw is not None)
        if plan:
            _check(target == _target(Path(db.execute("PRAGMA database_list").fetchone()[2]), scope))
        rows = _eligible(db, scope)
    _check(all(0 < len(r["fact_claim"]) <= 4000 for r in rows))
    model, score = (None, None) if model_dir is None else _scores(model_dir, [r["fact_claim"] for r in rows])
    direct = set() if compare else None
    clusters, blocked = _clusters(rows, score, minimum, direct=direct)
    if compare:
        report = _audit(rows, model, minimum, clusters, blocked, direct)
    _check(time.monotonic() < deadline)
    groups = []
    with closing(_open(config, user_id, session_id, writing)) as db:
        _begin(db, writing)
        _check(rows == _eligible(db, scope))
        if compare:
            _check(time.monotonic() < deadline)
            return report
        installed = _installed(db)
        for members, weakest in clusters:
            settings = dict(version=_VERSION, model=model, minimum=minimum, weakest=weakest)
            refs = [_ref(rows[i]) for i in members]
            fingerprint = _digest([key, settings, refs])
            prev = (
                db.execute(
                    """SELECT generation,withdrawn FROM personal_bundles_v1
                WHERE scope=? AND fingerprint=? ORDER BY generation DESC LIMIT 1""",
                    (key, fingerprint),
                ).fetchone()
                if installed
                else None
            )
            active = bool(prev and prev["withdrawn"] is None)
            generation = prev["generation"] + int(not active) if prev else 1
            ticket = _digest([fingerprint, generation])
            if ticket == plan:
                selected = [rows[i] for i in members]
                preview = _plan(db, scope, ticket, selected, settings, target)
                _check(time.monotonic() < deadline)
                if not writing:
                    return preview
                _check(preview["plan_sha256"] == approve_plan)
            if ticket == save or ticket == plan:
                _check(time.monotonic() < deadline)
                # Also install additive invalidation rules for existing databases.
                for statement in _SCHEMA:
                    db.execute(statement)
                if not active:
                    db.execute(
                        """INSERT INTO personal_bundles_v1(ticket,scope,fingerprint,generation,settings)
                        VALUES(?,?,?,?,?)""",
                        (ticket, key, fingerprint, generation, json.dumps(settings)),
                    )
                    db.executemany(
                        "INSERT INTO personal_bundle_members_v1(ticket,mid) VALUES(?,?)",
                        [(ticket, r["id"]) for r in refs],
                    )
                receipt = dict(id=ticket, duplicate=active)
                if plan:
                    from .bundle_abstract import render

                    actual = render(_saved(db, scope, ticket, False))
                    _check(actual["sha256"] == preview["abstract_sha256"])
                    _check(
                        rows == _eligible(db, scope) and preview == _plan(db, scope, ticket, selected, settings, target)
                    )
                    _check(time.monotonic() < deadline)
                    receipt.update(plan_sha256=approve_plan, abstract_sha256=actual["sha256"])
                elif active:
                    _saved(db, scope, ticket, False)
                db.commit()
                return receipt
            groups.append(dict(id=ticket, saved=active, relation="unverified", settings=settings, members=refs))
    _check(save is None and plan is None and time.monotonic() < deadline)
    covered = sum(len(g["members"]) for g in groups)
    return dict(
        version=_VERSION,
        model=model,
        minimum=minimum,
        total=len(groups),
        scanned=len(rows),
        covered=covered,
        isolated=len(rows) - covered,
        blocked_pairs=blocked,
        groups=groups[offset : offset + limit],
        next_offset=offset + limit if offset + limit < len(groups) else None,
    )
