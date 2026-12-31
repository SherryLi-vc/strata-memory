"""Explicit, local-only, read-only references from the existing project store."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from ..config import truth_db_path
from ..governance.project_access import ProjectAccessRegistry
from ..governance.secrets import contains_secret
from ..pipeline.lexical import lexical_scores
from ..storage.episode_dependencies import VISIBLE as _VISIBLE
from ..storage.episode_dependencies import marked, visible
from ..storage.project_state import IDENTITY_FIELDS
from ..storage.truth_store import _utcnow
from .host_checkpoint import _hash, _id
from .host_grant import _directory_lock
from .host_sources import _UNSAFE

_PURPOSES = {"overview", "new_task", "resume", "handoff", "debug", "review"}


def _validate(cfg):
    if type(cfg) is not dict or set(cfg) - {"pin_case", "pin_setting", "diversity"} != {
        "registry",
        "reader",
        "binding_id",
        "memory_space_id",
        "purposes",
        "items",
    }:
        raise ValueError
    purposes = cfg["purposes"]
    items = cfg["items"]
    if (
        type(purposes) is not list
        or not purposes
        or not set(purposes) <= _PURPOSES
        or len(set(purposes)) != len(purposes)
        or type(items) is not dict
        or not 1 <= len(items) <= 32
    ):
        raise ValueError
    if "diversity" in cfg and (purposes != ["handoff"] or cfg["diversity"] != "text_mmr_v1"):
        raise ValueError
    if "pin_case" in cfg and "pin_setting" in cfg:
        raise ValueError
    if "pin_case" in cfg or "pin_setting" in cfg:
        pin = cfg.get("pin_case", cfg.get("pin_setting"))
        if purposes != ["handoff"] or type(pin) is not str or pin not in items:
            raise ValueError
    seen = set()
    for alias, item in items.items():
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", alias)
            or contains_secret(alias)
            or type(item) is not dict
            or set(item) != {"id", "sha256"}
            or not _id(item["id"])
            or item["id"] in seen
            or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
        ):
            raise ValueError
        seen.add(item["id"])


def _identity(path, root, host):
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or path.is_relative_to(root)
        or path.is_relative_to(host)
    ):
        raise ValueError
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1 or st.st_mode & 0o022:
        raise ValueError
    return st.st_dev, st.st_ino


def _reader(path):
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != 0o600
            or not os.path.samestat(st, path.lstat())
            or st.st_size > 257
        ):
            raise ValueError
        token = os.read(fd, 258).removesuffix(b"\n").decode("ascii")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", token):
            raise ValueError
        return token
    finally:
        os.close(fd)


def _authorize(registry, conn, token, expected):
    row = registry._credential(conn, token)
    if (
        tuple(row[k] for k in IDENTITY_FIELDS) != expected
        or set(json.loads(row["credential_ops"])) != {"recall"}
        or "recall" not in json.loads(row["allowed_ops"])
    ):
        raise ValueError
    return truth_db_path(Path(row["palace"]))


def _instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError
    return stamp


def _eligible(db, cfg, identity):
    binding, _, _, tenant, user = identity
    found = {}
    now = _utcnow()
    for alias, item in cfg["items"].items():
        row = db.execute(
            "SELECT id,tenant_id,user_id,context_tags,fact_claim, memory_type, created_at, "
            "expires_at, valid_from FROM memories WHERE id=? AND " + _VISIBLE,
            (item["id"], tenant, user, now, now, binding),
        ).fetchone()
        if not row or not visible(db, row):
            continue
        if _instant(row["created_at"]) > _instant(now) or (
            row["valid_from"] is not None and _instant(row["valid_from"]) > _instant(now)
        ):
            continue
        text = row["fact_claim"]
        if (
            not _id(text)
            or not text.isprintable()
            or contains_secret(text)
            or _UNSAFE.search(text)
            or hashlib.sha256(text.encode()).hexdigest() != item["sha256"]
        ):
            continue
        found[alias] = row
    pinned = cfg.get("pin_case")
    if pinned is not None and (
        pinned not in found or found[pinned]["memory_type"] != "episodic_event" or not marked(found[pinned])
    ):
        raise ValueError("UNAVAILABLE")
    if "pin_setting" in cfg:
        from .ingest import _match

        row = found.get(cfg["pin_setting"])
        # The closed intake grammar limits the reference; no episode
        # or unrestricted text may take the place of a project setting.
        if not row or marked(row) or row["memory_type"] != "episodic_event":
            raise ValueError("UNAVAILABLE")
        setting = _match(row["fact_claim"])
        if not setting or setting[0] not in ("test_runner", "package_manager", "api_port"):
            raise ValueError("UNAVAILABLE")
    return found


def _select(db, cfg, identity, query):
    found = _eligible(db, cfg, identity)
    documents = [(a, r["fact_claim"]) for a, r in found.items()]
    # Adding an approved overview must not suppress a direct task match
    # through the long-query single-overlap filter. Use one authorized set.
    queries = query if type(query) is tuple else (query,)
    scores = dict.fromkeys(found, 0.0)
    for index, phrase in enumerate(queries):
        channel = lexical_scores(phrase, documents, strong_terms_only=True)
        if index == 0:
            direct = channel
        for alias, score in channel.items():
            scores[alias] = max(scores[alias], score)
    cards = []
    pinned = cfg.get("pin_case", cfg.get("pin_setting"))
    order = sorted((a for a in found if a == pinned or scores[a] > 0), key=lambda a: (a != pinned, -scores[a], a))
    if "diversity" in cfg and order:
        from ..algorithms.reference_diversity import select
        from ..pipeline.lexical import tokenize

        if pinned is None and any(direct.values()):
            anchor = min(order, key=lambda a: (-direct[a], a))
            order.remove(anchor)
            order.insert(0, anchor)
        # Deduplicate only byte-identical claims. The pinned alias always wins.
        seen = set()
        forms = {}
        for alias in order:
            text = found[alias]["fact_claim"]
            if text not in seen:
                forms[alias] = frozenset(tokenize(text))
                seen.add(text)
        order = select(forms, tuple(frozenset(tokenize(q)) for q in queries))
    for alias in order[:3]:
        r = found[alias]
        if r["expires_at"] is not None and _instant(r["expires_at"]) <= _instant(_utcnow()):
            raise ValueError
        cards.append(
            dict(
                ref=alias,
                kind=r["memory_type"],
                text=r["fact_claim"],
                version=cfg["items"][alias]["sha256"],
                recorded_at=_instant(r["created_at"]).isoformat(),
                occurred_at=None,
            )
        )
    return cards


@contextmanager
def _locked(cfg, root, host, scope, bridge):
    with _project_read(cfg, root, host, scope, bridge, operator=False) as data:
        yield data


@contextmanager
def _project_read(cfg, root, host, scope, bridge, *, operator):
    # Operator access is separate from normal recall-only session credentials.
    if operator and bridge is not None:
        raise ValueError

    tenant, user, project = scope[:3]
    expected = (cfg["binding_id"], project, cfg["memory_space_id"], tenant, user)
    reader, access = Path(cfg["reader"]), Path(cfg["registry"])
    root, host = Path(root).resolve(strict=True), host.resolve(strict=True)
    locations = [_identity(p, root, host) for p in (reader, access)]
    token = _reader(reader)
    registry = ProjectAccessRegistry.open_existing(access)
    # Registry first, then canonical project rows. No migrations, audit writes,
    # tokenizers supplied by the caller, or model calls under these locks.
    with registry._conn() as conn:
        conn.execute("PRAGMA busy_timeout=350")
        conn.execute("BEGIN IMMEDIATE")

        def authorize():
            if not operator:
                return _authorize(registry, conn, token, expected)
            row = registry._credential(conn, token)
            rights = set(json.loads(row["credential_ops"])) & set(json.loads(row["allowed_ops"]))
            if tuple(row[k] for k in IDENTITY_FIELDS) != expected or not {"recall", "get"} <= rights:
                raise ValueError
            return truth_db_path(Path(row["palace"]))

        dbpath = authorize()
        locations.append(_identity(dbpath, root, host))
        pin = _hash([expected, locations, hashlib.sha256(token.encode()).hexdigest()])
        if bridge is not None and bridge.c["background_pin"] != pin:
            raise ValueError
        with closing(sqlite3.connect(dbpath.as_uri() + "?mode=rw", uri=True, timeout=0.35)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA query_only=ON")
            row = db.execute("SELECT * FROM project_identity WHERE singleton=1").fetchone()
            if not row or tuple(row[k] for k in IDENTITY_FIELDS) != expected:
                raise ValueError

            def recheck():
                if bridge is not None and bridge._read() != bridge.raw:
                    raise ValueError
                if (
                    locations != [_identity(p, root, host) for p in (reader, access, dbpath)]
                    or _reader(reader) != token
                ):
                    raise ValueError
                if authorize() != dbpath:
                    raise ValueError

            yield pin, db, expected, recheck


def _access(cfg, root, host, scope, *, bridge=None, query=None):
    with _locked(cfg, root, host, scope, bridge) as (pin, db, expected, recheck):
        results = _select(db, cfg, expected, query) if query else []
        recheck()
        return pin, results


def inherited_references(directory, prior):
    """Keep prior evidence as a veto only, never as a new display grant."""
    if not prior.get("enabled") or not prior["scope"][-1].startswith("project-cli-v1-"):
        return None
    from .host_bridge import _Bridge

    (name,) = prior["sessions"]
    if not re.fullmatch("[0-9a-f]{32}[.]json", name):
        raise ValueError("INVALID_SESSION")
    previous = _Bridge(directory / name)
    previous._require_lineage()
    old = previous.c
    floor = old.get("reference_floor")
    cfg = old.get("catalog", {}).get("project_memory")
    if old["role"] != "continue" or not cfg:
        return floor
    # A free-form symbolic label can encode any previous card. Until a
    # per-label provenance proof exists, conservatively bind the whole set.
    combined = dict(floor["items"]) if floor else {}
    for item in cfg["items"].values():
        key = _hash(item["id"])
        if combined.setdefault(key, item) != item or len(combined) > 128:
            raise ValueError("REFERENCE_HISTORY_UNAVAILABLE")
    return dict(items=combined, **{k: cfg[k] for k in ("registry", "reader", "binding_id", "memory_space_id")})


def check_floor(db, identity, floor):
    if floor and len(_eligible(db, floor, identity)) != len(floor["items"]):
        raise _LostAccess("UNAVAILABLE")


@contextmanager
def activation_guard(floor, root, directory, scope):
    with _locked(floor, root, directory, scope, None) as (pin, db, identity, check):
        if scope[-1] != f"project-cli-v1-{os.getuid()}-{pin}":
            raise ValueError("INVALID_SESSION")
        check_floor(db, identity, floor)
        check()
        yield


class _LostAccess(ValueError):
    pass


@contextmanager
def guard_references(bridge, delivered=None):
    """Called under the host directory lock. Keep both stores pinned through local commit."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        try:
            floor = bridge.c.get("reference_floor")
            cfg = bridge.c.get("catalog", {}).get("project_memory")
            pin, db, expected, check = stack.enter_context(
                _locked(cfg or floor, bridge.root, bridge.path.parent, bridge.c["scope"], bridge if cfg else None)
            )
            if floor and bridge.c["scope"][-1] != f"project-cli-v1-{os.getuid()}-{pin}":
                raise ValueError

            def fingerprint():
                check_floor(db, expected, floor)
                found = _eligible(db, cfg, expected) if cfg else {}
                if delivered is None:
                    return _hash([pin, sorted(found)])
                # A tight pack may have omitted optional context. Only bind what was shown.
                for alias, version in delivered:
                    if alias not in found or cfg["items"][alias]["sha256"] != version:
                        raise ValueError
                return _hash([pin, delivered])

            initial = fingerprint()
            check()
        except Exception:
            raise _LostAccess("UNAVAILABLE") from None

        def recheck():
            try:
                if initial != fingerprint():
                    raise ValueError
                check()
            except Exception:
                raise _LostAccess("UNAVAILABLE") from None

        yield initial, recheck


def bind(cfg, root, host, scope):
    try:
        _validate(cfg)
        return _access(cfg, root, host, scope)[0]
    except Exception:
        raise ValueError("INVALID_PROJECT_BACKGROUND") from None


def lookup(bridge, purpose, report):
    cfg = bridge.c["catalog"]["project_memory"]
    if purpose not in cfg["purposes"]:
        return None
    project = report["project"]
    terms = [project["module"], report.get("next_step", "")]
    task = " ".join(terms)
    goal = project["fields"]["goal"]
    if goal["state"] == "known":
        terms.extend(item["text"] for item in goal["items"][:4])
    query = " ".join(terms)
    if ("local_release" in bridge.c["catalog"] or "diversity" in cfg) and query != task:
        query = (task, query)
    with _directory_lock(bridge.path.parent, shared=True):
        if bridge._read() != bridge.raw:
            raise ValueError("PACK_UNAVAILABLE")
        try:
            _, cards = _access(cfg, bridge.root, bridge.path.parent, bridge.c["scope"], bridge=bridge, query=query)
        except Exception:
            if "pin_case" in cfg or "pin_setting" in cfg:
                raise ValueError("PACK_UNAVAILABLE") from None
            # A missing optional reference must not make an unrelated task unusable.
            cards = []
        # Fail the entire projection on engineering drift, even if memory was unavailable.
        # Do not hold registry or project locks while rechecking Git.
        live = bridge._current()
        if (project["head"], project["snapshot"]) != (live[0], live[2]):
            raise ValueError("PACK_UNAVAILABLE")
        if cards:
            return dict(authority="reference_only", verification="not_verified", items=cards)
    return None
