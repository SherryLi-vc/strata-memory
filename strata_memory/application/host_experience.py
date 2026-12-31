"""Trusted host only. Recording an observed episode never grants a reader access."""

import hashlib
import json
import re
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path

from ..governance.secrets import contains_secret
from ..governance.source_pointer import extract_pointer_fields, row_provenance
from ..storage import episode_dependencies, project_state
from .host_background import _eligible, _identity
from .host_checkpoint import _hash, _id, _Journal
from .host_grant import _control
from .host_observations import _access, _version
from .host_sources import _UNSAFE
from .project_memory import _remember_args


def _require(ok):
    if not ok:
        raise ValueError("EXPERIENCE_UNAVAILABLE")


def _clean(text):
    _require(
        _id(text)
        and text.isprintable()
        and text == text.strip()
        and not contains_secret(text)
        and not _UNSAFE.search(text)
    )
    return text


def _project_check(bridge, registry, auth, store, identity, texts):
    # Reuse the caller's registry and truth transactions. Reopening the
    # project guard here would try to acquire the same locks twice.
    from . import host_background as bg

    bridge._release(file_only=True)
    cfg = bridge.c["catalog"]["project_memory"]
    reader = Path(cfg["reader"])
    access = Path(cfg["registry"])
    _require(access == registry.path and (identity[0], identity[2]) == (cfg["binding_id"], cfg["memory_space_id"]))
    locations = [_identity(p, bridge.root, bridge.path.parent) for p in (reader, access, store.db_path)]
    token = bg._reader(reader)
    _require(all(token not in t for t in texts))
    _require(bg._authorize(registry, auth, token, identity) == store.db_path)
    _require(_hash([identity, locations, hashlib.sha256(token.encode()).hexdigest()]) == bridge.c["background_pin"])
    with store._conn() as db:
        bg.check_floor(db, identity, bridge.c.get("reference_floor"))
        _require(set(_eligible(db, cfg, identity)) == set(cfg["items"]))


def _predecessor(store, identity, fields, key, meta):
    mid = fields["replaces_id"]
    digest = fields["replaces_sha256"]
    row = store.get_by_id(mid)
    annotation = project_state.annotations(store, mid)
    _require(
        row
        and row["tenant_id"] == identity[3]
        and row["user_id"] == identity[4]
        and row["memory_type"] == "episodic_event"
        and row["sensitivity"] == "normal"
        and not row["is_scratch"]
        and not row["is_negative_schema"]
        and not any(extract_pointer_fields(row_provenance(row)).values())
        and annotation
        and not annotation["source"]
        and hashlib.sha256(row["fact_claim"].encode()).hexdigest() == digest
    )
    with store._conn() as db:
        reason = annotation["reason"] or ""
        if meta["reason"].startswith(episode_dependencies.PREFIX):
            # A correction must never drop a live constraint on the old report.
            # Do not let the report being retired serve as its own evidence.
            _require(
                reason.startswith(episode_dependencies.PREFIX)
                and episode_dependencies.marked(row)
                and episode_dependencies.visible(db, row)
            )
            previous = json.loads(reason.split(":", 2)[2])
            current = dict(json.loads(meta["reason"].split(":", 2)[2]))
            _require(mid not in current and all(current.get(k) == v for k, v in previous))
        else:
            _require(re.fullmatch("experience-v1:[a-f0-9]{64}", reason) and not episode_dependencies.marked(row))
        prior = project_state.lookup_request(store, identity[0], hashlib.sha256(key.encode()).hexdigest())
        if row["status"] == "active":
            _require(prior is None)
            items = {"old": dict(id=mid, sha256=digest)}
            _require("old" in _eligible(db, {"items": items}, identity))
        else:
            # An archived target is acceptable only as an exact retry of the winning correction.
            _require(
                row["status"] == "archived"
                and prior
                and prior["state"] == "committed"
                and prior["memory_id"] == row["superseded_by"]
            )
            successor = store.get_by_id(prior["memory_id"])
            _require(
                successor
                and successor["supersedes_id"] == mid
                and project_state.annotations(store, successor["id"]) == dict(reason=meta["reason"], source=None)
            )
            item = dict(id=successor["id"], sha256=hashlib.sha256(successor["fact_claim"].encode()).hexdigest())
            _require("new" in _eligible(db, {"items": {"new": item}}, identity))
    return row


def _link(store, old, result):
    mid = result["memory_id"]
    _require(not result["deduplicated"])
    if old["status"] == "archived":
        _require(old["superseded_by"] == mid)
        return
    new = store.get_by_id(mid)
    with store._conn() as db:
        updated = db.execute(
            """UPDATE memories SET supersedes_id=?
            WHERE id=? AND supersedes_id IS NULL AND status='active' AND id<>?""",
            (old["id"], mid, old["id"]),
        )
        _require(updated.rowcount == 1)
        store._archive_predecessor(
            db, new["created_at"], mid, old["id"], new["tenant_id"], new["user_id"], new["memory_type"]
        )


@contextmanager
def _review(
    config,
    previous,
    service,
    token,
    *,
    event,
    action,
    problem,
    cause,
    condition,
    solution,
    replaces_id=None,
    replaces_sha256=None,
):
    replacing = replaces_id is not None or replaces_sha256 is not None
    permissions = {"remember", "forget", "get"} if replacing else {"remember"}
    if replacing:
        _require(_id(replaces_id) and type(replaces_sha256) is str and re.fullmatch("[0-9a-f]{64}", replaces_sha256))
    for text in (event, action, problem, cause, condition, solution):
        _clean(text)
        _require(token not in text)
    separators = (". Cause: ", ". When: ", ". Solution: ")
    structured = (problem, cause, condition, solution)
    # Reserved boundaries cannot occur inside a value: every approved report must
    # survive the same strict ordered parse used by case lookup without data loss.
    _require(all(not any(separator in text for separator in separators) for text in structured))
    claim = _clean(f"Problem: {problem}. Cause: {cause}. When: {condition}. Solution: {solution}")
    _require(all(claim.count(separator) == 1 for separator in separators))
    remainder = claim.removeprefix("Problem: ")
    decoded = []
    for separator in separators:
        value, found, remainder = remainder.partition(separator)
        _require(found == separator)
        decoded.append(value)
    decoded.append(remainder)
    _require(tuple(decoded) == structured)
    binding, store, settings = service._context(token, "remember")
    identity = tuple(binding[k] for k in project_state.IDENTITY_FIELDS)
    registry = service.registry
    with _access(config, action) as (bridge, trials, version):
        host = bridge.path.parent
        _control(host, previous)
        c = bridge.c
        _require(
            c["role"] == "read"
            and c.get("track") is True
            and c.get("protect_restore") is True
            and c["catalog"].get("test_sources", {}).get(action)
            and tuple(c["scope"][:3]) == (identity[3], identity[4], identity[1])
        )
        project_check = "verification_sha256" in c["catalog"]
        if project_check:
            permissions.add("get")
        # Never skip a pending or failed latest attempt in favour of a prior pass.
        row = trials.execute(
            """SELECT seq,event,pin,code FROM trials_v1
            WHERE version=? AND action=? ORDER BY seq DESC LIMIT 1""",
            (version, _hash(action)),
        ).fetchone()
        _require(row and row[2] == bridge.pin and row[3] == 0)

        def check_version():
            # Tie the final check to the original trial, not a later Git snapshot.
            with closing(bridge._open(read_only=True)) as db:
                rows = _Journal(db, bridge.scope)._rows()
                _require(len(rows) == c["upper"] and _version(bridge, rows, bridge._current(), action) == version)

        check_version()
        with registry._conn() as auth:
            auth.execute("PRAGMA busy_timeout=350")
            auth.execute("BEGIN IMMEDIATE")

            def authorize():
                live = registry._credential(auth, token)
                _require(
                    all(live[k] == binding[k] for k in (*project_state.IDENTITY_FIELDS, "palace"))
                    and permissions <= set(json.loads(live["allowed_ops"]))
                    and permissions <= set(json.loads(live["credential_ops"]))
                )
                if project_check:
                    _project_check(bridge, registry, auth, store, identity, (event, claim))
                return [_identity(p, bridge.root, host) for p in (registry.path, store.db_path)]

            files = authorize()
            fields = dict(
                event=event, action=action, problem=problem, cause=cause, condition=condition, solution=solution
            )
            if replacing:
                fields.update(replaces_id=replaces_id, replaces_sha256=replaces_sha256)
                _require(hashlib.sha256(claim.encode()).hexdigest() != replaces_sha256)
            key = _hash(["experience-v1", identity, bridge.scope, event])
            proof = _hash([key, version, list(row), previous, files, fields, claim])
            draft = dict(**fields, claim=claim, trial=row[0], proof=proof)

            meta = dict(reason="experience-v1:" + proof)
            if project_check:
                # Preserve only IDs and claim hashes. Never replay background text into metadata.
                meta = episode_dependencies.metadata(proof, c["catalog"]["project_memory"]["items"])
            if replacing:
                with store.transaction():
                    project_state.verify_identity(store, binding)
                    old = _predecessor(store, identity, fields, key, meta)
                    draft["previous_claim"] = _clean(old["fact_claim"])
                    _require(token not in draft["previous_claim"])

            def guard():
                check_version()
                _require(files == authorize())

            yield draft, key, identity, binding, store, settings, guard, meta


def preview(config, previous, service, token, **fields):
    with _review(config, previous, service, token, **fields) as state:
        return state[0]


async def commit(config, previous, service, token, review, *, approve):
    """A fresh review is required even for replay. No callback holds a storage lock."""
    _require(type(review) is dict and all(type(k) is str and type(v) in (int, str) for k, v in review.items()))
    original = review.copy()
    fields = {k: original[k] for k in ("event", "action", "problem", "cause", "condition", "solution")}
    if "replaces_id" in original:
        fields.update(replaces_id=original["replaces_id"], replaces_sha256=original["replaces_sha256"])
    args = (config, previous, service, token)
    _require(preview(*args, **fields) == original)
    _require(approve(deepcopy(original)) is True)
    with _review(*args, **fields) as (draft, key, identity, binding, store, settings, guard, meta):
        _require(draft == original)
        claim = draft["claim"]
        reason = meta["reason"]
        prepared = _remember_args(
            dict(
                idempotency_key=key,
                memory_type="episodic_event",
                fact_claim=claim,
                confidence_score=0.95,
                **meta,
            )
        )
        with service._protect(binding, store, key=prepared[0]), store.transaction():
            project_state.verify_identity(store, binding)
            old = _predecessor(store, identity, fields, key, meta) if "replaces_id" in fields else None
            result = await service._remember_in_transaction(binding, store, settings, prepared)
            mid = result["memory_id"]
            item = dict(id=mid, sha256=hashlib.sha256(claim.encode()).hexdigest())
            with store._conn() as db:
                eligible = _eligible(db, {"items": {"episode": item}}, identity)
                _require("episode" in eligible and eligible["episode"]["memory_type"] == "episodic_event")
            _require(project_state.annotations(store, mid) == dict(reason=reason, source=None))
            if old:
                _link(store, old, result)
            guard()
        return item


def attempt_review(config, pin, *, action, prior=None):
    """Review only the latest current-grant trial; never infer permission or causation."""
    try:
        if prior is not None and (type(prior) is not str or not re.fullmatch("[0-9a-f]{64}", prior)):
            raise ValueError
        # _access's optional pin is the grant-file pin, not the control pin. Supplying
        # it prevents implicit event-store creation; _control below checks the caller's
        # current control pin while the existing access guard holds the host lock.
        from .host_bridge import _Bridge

        grant_pin = _Bridge(config).pin
        with _access(config, action, grant_pin) as (bridge, trials, version):
            host = bridge.path.parent
            _control(host, pin)
            c = bridge.c
            _require(
                c["role"] == "read"
                and c.get("track") is True
                and c.get("protect_restore") is True
                and c["catalog"].get("test_sources", {}).get(action)
            )
            # Latest start wins. A row from another grant is unknown current evidence,
            # never a reason to resume searching older rows for a usable result.
            row = trials.execute(
                """SELECT pin,code FROM trials_v1
                WHERE version=? AND action=? ORDER BY seq DESC LIMIT 1""",
                (version, _hash(action)),
            ).fetchone()
            if not row or row[0] != bridge.pin:
                state = "unknown"
            else:
                code = row[1]
                if code is None:
                    state = "pending"
                elif type(code) is int and code == 0:
                    state = "passed"
                elif type(code) is int and 1 <= code <= 255:
                    state = "failed"
                else:
                    raise ValueError
            condition = _hash(["attempt-condition-v1", bridge.scope, version, action])

            # Recheck both control and the action-specific version before returning.
            # _version binds the checkpoint, source snapshot, mapped action and environment;
            # the trial event and outcome deliberately do not enter the condition.
            _control(host, pin)
            with closing(bridge._open(read_only=True)) as db:
                rows = _Journal(db, bridge.scope)._rows()
                _require(len(rows) == c["upper"] and _version(bridge, rows, bridge._current(), action) == version)
            comparison = "uncompared" if prior is None else "same" if prior == condition else "different"
            advice = {
                "failed": "avoid_repeat",
                "passed": "review_result",
                "pending": "wait",
                "unknown": "verify_current",
            }[state]
            return dict(state=state, condition=condition, comparison=comparison, advice=advice)
    except Exception:
        raise ValueError("ATTEMPT_UNAVAILABLE") from None
