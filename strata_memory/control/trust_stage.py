"""S2-A private candidate declarations: no authenticated decision or eligibility.

The bootstrap belongs to the protected local experimental administrator. This
module never reads Git objects, opens canonical SQLite, or activates a release.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from . import contracts as c
from .lifecycle import ControlStorageError, checked_path
from .service import ControlInitializationError, ControlService, _file_identity
from .service import _Failure as _InstanceFailure
from .store import DDL as S1_DDL
from .store import LEGACY_DDL, ControlStore

CONFIG_LIMIT = 1048576
MANIFEST_LIMIT = 8388608
BOOTSTRAP_LIMIT = 131072
QUOTA = 67108864
COUNT_LIMIT = 1000
MIGRATION = "E00-CONTROL-0002-S2A"
REASONS = frozenset(
    {
        "INVALID_INPUT",
        "LIMIT_EXCEEDED",
        "DECLARATION_INVALID",
        "ADMIN_UNAVAILABLE",
        "STATE_CHANGED",
        "CONTROL_BUSY",
        "CONTROL_STORAGE_UNAVAILABLE",
        "KEY_CONFLICT",
        "CAPABILITY_UNAVAILABLE",
    }
)


class _Failure(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class TrustStageInitializationError(Exception):
    def __init__(self, reason):
        self.reason = reason if reason in REASONS else "ADMIN_UNAVAILABLE"
        super().__init__(self.reason)


@dataclass(frozen=True, slots=True)
class StageFailure:
    reason: str
    status: str = "unavailable"


@dataclass(frozen=True, slots=True)
class StageCreated:
    stage_id: str
    release_id: str
    config_id: str
    config_sha256: str
    manifest_sha256: str
    status: str = "staged_unverified"
    decision_authenticated: bool = False
    coverage_evaluated: bool = False


@dataclass(frozen=True, slots=True)
class StageReplay:
    stage_id: str
    release_id: str
    config_id: str
    config_sha256: str
    manifest_sha256: str
    status: str = "replayed_unverified"
    decision_authenticated: bool = False
    coverage_evaluated: bool = False


@dataclass(frozen=True, slots=True)
class StagedBytes:
    stage_id: str
    config_bytes: bytes
    manifest_bytes: bytes
    status: str = "stored_unverified"
    decision_authenticated: bool = False
    coverage_evaluated: bool = False


@dataclass(frozen=True, slots=True)
class StageMigration:
    status: str


class _Budget:
    def __init__(self):
        self.end = time.monotonic() + 30
        self.steps = 0

    def check(self, *, force=False):
        self.steps += 1
        if (force or self.steps % 256 == 0) and time.monotonic() >= self.end:
            raise _Failure("LIMIT_EXCEEDED")


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _parse(raw, limit, budget):
    if type(raw) is not bytes:
        raise _Failure("INVALID_INPUT")
    if len(raw) > limit:
        raise _Failure("LIMIT_EXCEEDED")
    # Bound decoder recursion before UTF-8 decoding or building object graphs.
    depth = 0
    quoted = escaped = atom = False
    scanned_nodes = 0
    for offset, byte in enumerate(raw):
        if offset % 256 == 0:
            budget.check(force=True)
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
            atom = False
            scanned_nodes += 1
        elif byte in (91, 123):
            atom = False
            scanned_nodes += 1
            depth += 1
            if depth > 16:
                raise _Failure("LIMIT_EXCEEDED")
        elif byte in (93, 125):
            atom = False
            depth -= 1
            if depth < 0:
                raise _Failure("INVALID_INPUT")
        elif byte in b" ,:\t\r\n":
            atom = False
        elif not atom:
            atom = True
            scanned_nodes += 1
        if scanned_nodes > 100000:
            raise _Failure("LIMIT_EXCEEDED")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise _Failure("INVALID_INPUT")
            result[key] = value
        return result

    def integer(value):
        if len(value.lstrip("-")) > 19:
            raise _Failure("LIMIT_EXCEEDED")
        number = int(value)
        if not -(2**63) <= number <= 2**63 - 1:
            raise _Failure("LIMIT_EXCEEDED")
        return number

    def reject(_):
        raise _Failure("INVALID_INPUT")

    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=pairs, parse_int=integer, parse_float=reject, parse_constant=reject
        )
    except (ValueError, UnicodeError, RecursionError):
        raise _Failure("INVALID_INPUT") from None
    todo = [value]
    nodes = 0
    while todo:
        budget.check()
        item = todo.pop()
        nodes += 1
        if nodes > 100000:
            raise _Failure("LIMIT_EXCEEDED")
        if type(item) is str:
            if "\x00" in item or any(0xD800 <= ord(x) <= 0xDFFF for x in item):
                raise _Failure("INVALID_INPUT")
            if len(item) > 4096 or len(item.encode("utf-8")) > 16384:
                raise _Failure("LIMIT_EXCEEDED")
        elif type(item) is dict:
            todo.extend(item.keys())
            todo.extend(item.values())
        elif type(item) is list:
            todo.extend(item)
    return value


def _object(value, keys):
    if type(value) is not dict or set(value) != set(keys.split()):
        raise _Failure("DECLARATION_INVALID")


def _id(value):
    try:
        c.identifier(value)
    except ValueError:
        raise _Failure("DECLARATION_INVALID") from None
    if "*" in value or "?" in value:
        raise _Failure("DECLARATION_INVALID")
    return value


def _uuid(value):
    try:
        c._uuid(value)
    except (ValueError, TypeError):
        raise _Failure("DECLARATION_INVALID") from None


def _digest(value):
    try:
        c._digest(value)
    except ValueError:
        raise _Failure("DECLARATION_INVALID") from None


def _utc(value):
    if type(value) is not str or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value
    ):
        raise _Failure("DECLARATION_INVALID")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise _Failure("DECLARATION_INVALID") from None


def _interval(row, *parents):
    start, end = _utc(row["valid_from"]), _utc(row["valid_until"])
    if start >= end:
        raise _Failure("DECLARATION_INVALID")
    for parent in parents:
        if start < _utc(parent["valid_from"]) or end > _utc(parent["valid_until"]):
            raise _Failure("DECLARATION_INVALID")


def _scope(value):
    _object(value, "tenant_id user_id binding_id project_id memory_space_id module_id")
    try:
        result = c.ScopeKey(**value)
    except (ValueError, TypeError):
        raise _Failure("DECLARATION_INVALID") from None
    if result.module_id is not None:
        raise _Failure("DECLARATION_INVALID")
    return result


def _array(value, limit):
    if type(value) is not list:
        raise _Failure("DECLARATION_INVALID")
    if len(value) > limit:
        raise _Failure("LIMIT_EXCEEDED")
    return value


def _ids(value, limit, *, nonempty=True, budget=None):
    _array(value, limit)
    seen = set()
    for item in value:
        if budget is not None:
            budget.check()
        identifier = _id(item)
        if identifier in seen:
            raise _Failure("DECLARATION_INVALID")
        seen.add(identifier)
    if nonempty and not value:
        raise _Failure("DECLARATION_INVALID")
    return sorted(value)


def _rows(value, limit, key, fields, budget):
    result = {}
    for row in _array(value, limit):
        budget.check()
        _object(row, fields)
        identity = _id(row[key])
        if identity in result:
            raise _Failure("DECLARATION_INVALID")
        result[identity] = row
    return result


def _contained(items, mapping):
    if any(item not in mapping for item in items):
        raise _Failure("DECLARATION_INVALID")


def _configuration(raw, budget):
    config = _parse(raw, CONFIG_LIMIT, budget)
    _object(config, "schema config_id scope valid_from valid_until maintainers repositories domains")
    if config["schema"] != "strata.trust-config-declaration/1":
        raise _Failure("DECLARATION_INVALID")
    _uuid(config["config_id"])
    _scope(config["scope"])
    _interval(config)
    maintainers = _rows(
        config["maintainers"], 1000, "subject_id", "subject_id purposes domain_ids valid_from valid_until", budget
    )
    repositories = _rows(
        config["repositories"], 1000, "repository_id", "repository_id git_root commit_algorithm maintainer_ids", budget
    )
    domains = _rows(
        config["domains"], 1000, "domain_id", "domain_id repository_ids purposes subject_ids rule_id", budget
    )
    for subject in maintainers.values():
        budget.check()
        subject["purposes"] = _ids(subject["purposes"], 64, budget=budget)
        subject["domain_ids"] = _ids(subject["domain_ids"], 256, budget=budget)
        _contained(subject["domain_ids"], domains)
        _interval(subject, config)
    for repository in repositories.values():
        budget.check()
        path = repository["git_root"]
        if (
            type(path) is not str
            or not path.startswith("/")
            or path.startswith("//")
            or "\\" in path
            or str(PurePosixPath(path)) != path
            or any(x in (".", "..", "") for x in path.split("/")[1:])
        ):
            raise _Failure("DECLARATION_INVALID")
        if repository["commit_algorithm"] not in ("sha1", "sha256"):
            raise _Failure("DECLARATION_INVALID")
        repository["maintainer_ids"] = _ids(repository["maintainer_ids"], 64, budget=budget)
        _contained(repository["maintainer_ids"], maintainers)
    for domain in domains.values():
        budget.check()
        _id(domain["rule_id"])
        for name, limit in (("repository_ids", 1000), ("purposes", 64), ("subject_ids", 1000)):
            domain[name] = _ids(domain[name], limit, budget=budget)
        _contained(domain["repository_ids"], repositories)
        _contained(domain["subject_ids"], maintainers)
        for subject_id in domain["subject_ids"]:
            subject = maintainers[subject_id]
            if domain["domain_id"] not in subject["domain_ids"] or not set(domain["purposes"]) <= set(
                subject["purposes"]
            ):
                raise _Failure("DECLARATION_INVALID")
    for subject in maintainers.values():
        for domain_id in subject["domain_ids"]:
            if subject["subject_id"] not in domains[domain_id]["subject_ids"]:
                raise _Failure("DECLARATION_INVALID")
    config["maintainers"] = sorted(maintainers.values(), key=lambda x: x["subject_id"])
    config["repositories"] = sorted(repositories.values(), key=lambda x: x["repository_id"])
    config["domains"] = sorted(domains.values(), key=lambda x: x["domain_id"])
    canonical = _canonical(config)
    if len(canonical) > CONFIG_LIMIT:
        raise _Failure("LIMIT_EXCEEDED")
    return config, canonical, maintainers, repositories, domains


def _manifest(raw, config, config_raw, maintainers, repositories, domains, budget):
    manifest = _parse(raw, MANIFEST_LIMIT, budget)
    _object(
        manifest,
        "schema release_id config_id config_sha256 scope sources approvals revocations "
        "replacements conflicts coverage_declarations",
    )
    if (
        manifest["schema"] != "strata.trust-manifest-declaration/1"
        or manifest["config_id"] != config["config_id"]
        or manifest["config_sha256"] != _sha(config_raw)
        or manifest["scope"] != config["scope"]
    ):
        raise _Failure("DECLARATION_INVALID")
    _uuid(manifest["release_id"])
    _scope(manifest["scope"])
    _digest(manifest["config_sha256"])
    sources = _rows(
        manifest["sources"],
        10000,
        "source_id",
        "source_id repository_id document_id commit_algorithm commit path section section_sha256",
        budget,
    )
    approvals = _rows(
        manifest["approvals"],
        10000,
        "approval_id",
        "approval_id source_id domain_id purpose subject_id valid_from valid_until decision_source_id",
        budget,
    )
    conflicts = _rows(
        manifest["conflicts"],
        10000,
        "conflict_id",
        "conflict_id left_source_id right_source_id domain_id purpose subject_id claim_key "
        "applicability_key conclusion decision_source_id valid_from valid_until",
        budget,
    )
    revocations = _rows(
        manifest["revocations"],
        10000,
        "revocation_id",
        "revocation_id target_kind target_id subject_id decision_source_id effective_at",
        budget,
    )
    replacements = _rows(
        manifest["replacements"],
        10000,
        "replacement_id",
        "replacement_id old_source_id new_source_id subject_id decision_source_id effective_at",
        budget,
    )
    locators = set()
    for source in sources.values():
        budget.check()
        _id(source["document_id"])
        _contained([source["repository_id"]], repositories)
        repository = repositories[source["repository_id"]]
        algorithm = source["commit_algorithm"]
        if (
            algorithm != repository["commit_algorithm"]
            or type(source["commit"]) is not str
            or not re.fullmatch(r"[0-9a-f]{" + ("40" if algorithm == "sha1" else "64") + "}", source["commit"])
        ):
            raise _Failure("DECLARATION_INVALID")
        path = source["path"]
        if (
            type(path) is not str
            or len(path) > 512
            or path.startswith("/")
            or "\\" in path
            or ":" in path.split("/")[0]
            or any(x in ("", ".", "..") for x in path.split("/"))
        ):
            raise _Failure("DECLARATION_INVALID")
        section = source["section"]
        _object(section, "kind start_line end_line blob_sha256")
        if section["kind"] != "line_range":
            raise _Failure("DECLARATION_INVALID")
        for name in ("start_line", "end_line"):
            if type(section[name]) is not int or not 1 <= section[name] <= c.MAX_REVISION:
                raise _Failure("DECLARATION_INVALID")
        if section["start_line"] > section["end_line"]:
            raise _Failure("DECLARATION_INVALID")
        _digest(section["blob_sha256"])
        _digest(source["section_sha256"])
        locator = (source["repository_id"], source["commit"], path, section["start_line"], section["end_line"])
        if locator in locators:
            raise _Failure("DECLARATION_INVALID")
        locators.add(locator)

    def authority(subject_id, source_ids, domain_ids, purpose=None, *, each_domain=False):
        budget.check()
        _contained([subject_id], maintainers)
        _contained(source_ids, sources)
        _contained(domain_ids, domains)
        subject = maintainers[subject_id]
        for source_id in source_ids:
            budget.check()
            repository_id = sources[source_id]["repository_id"]
            if subject_id not in repositories[repository_id]["maintainer_ids"]:
                raise _Failure("DECLARATION_INVALID")
            if each_domain and any(repository_id not in domains[d]["repository_ids"] for d in domain_ids):
                raise _Failure("DECLARATION_INVALID")
        for domain_id in domain_ids:
            budget.check()
            domain = domains[domain_id]
            if subject_id not in domain["subject_ids"] or domain_id not in subject["domain_ids"]:
                raise _Failure("DECLARATION_INVALID")
            if purpose is not None and (purpose not in domain["purposes"] or purpose not in subject["purposes"]):
                raise _Failure("DECLARATION_INVALID")
        return subject

    def related(source_ids):
        repository_ids = {sources[x]["repository_id"] for x in source_ids}
        result = []
        for domain_id, value in domains.items():
            budget.check()
            if repository_ids.intersection(value["repository_ids"]):
                result.append(domain_id)
        return result

    for approval in approvals.values():
        budget.check()
        _contained([approval["decision_source_id"]], sources)
        subject = authority(
            approval["subject_id"],
            [approval["source_id"]],
            [approval["domain_id"]],
            approval["purpose"],
            each_domain=True,
        )
        _interval(approval, config, subject)
    conflict_keys = set()
    for conflict in conflicts.values():
        budget.check()
        _contained([conflict["decision_source_id"]], sources)
        pair = [conflict["left_source_id"], conflict["right_source_id"]]
        if pair[0] == pair[1] or conflict["conclusion"] not in (
            "unresolved",
            "resolved_left",
            "resolved_right",
            "coexist",
        ):
            raise _Failure("DECLARATION_INVALID")
        _id(conflict["claim_key"])
        _id(conflict["applicability_key"])
        subject = authority(
            conflict["subject_id"], pair, [conflict["domain_id"]], conflict["purpose"], each_domain=True
        )
        _interval(conflict, config, subject)
        key = (
            conflict["domain_id"],
            conflict["purpose"],
            conflict["claim_key"],
            conflict["applicability_key"],
            *sorted(pair),
        )
        if key in conflict_keys:
            raise _Failure("DECLARATION_INVALID")
        conflict_keys.add(key)
    revoked = set()
    target_maps = {"source": sources, "approval": approvals, "conflict": conflicts}
    for revocation in revocations.values():
        budget.check()
        _contained([revocation["decision_source_id"]], sources)
        _utc(revocation["effective_at"])
        kind = revocation["target_kind"]
        target = revocation["target_id"]
        if (
            type(kind) is not str
            or kind not in target_maps
            or type(target) is not str
            or target not in target_maps[kind]
            or (kind, target) in revoked
        ):
            raise _Failure("DECLARATION_INVALID")
        revoked.add((kind, target))
        row = target_maps[kind][target]
        if kind == "source":
            source_ids = [target]
            domain_ids = related(source_ids)
        elif kind == "approval":
            source_ids = [row["source_id"]]
            domain_ids = [row["domain_id"]]
        else:
            source_ids = [row["left_source_id"], row["right_source_id"]]
            domain_ids = [row["domain_id"]]
        authority(revocation["subject_id"], source_ids, domain_ids)
    edges = {}
    for replacement in replacements.values():
        budget.check()
        _contained([replacement["decision_source_id"]], sources)
        _utc(replacement["effective_at"])
        old, new = replacement["old_source_id"], replacement["new_source_id"]
        if old == new or type(old) is not str or old in edges:
            raise _Failure("DECLARATION_INVALID")
        _contained([old, new], sources)
        authority(replacement["subject_id"], [old, new], related([old, new]))
        edges[old] = new
    # Linear-time whole-candidate cycle detection; per-edge checks are insufficient.
    finished = set()
    for start in edges:
        chain = set()
        current = start
        while current in edges and current not in finished:
            budget.check()
            if current in chain:
                raise _Failure("DECLARATION_INVALID")
            chain.add(current)
            current = edges[current]
        finished.update(chain)
    coverage_keys = set()
    collections = {
        "source_ids": sources,
        "approval_ids": approvals,
        "conflict_ids": conflicts,
        "revocation_ids": revocations,
        "replacement_ids": replacements,
    }
    for row in _array(manifest["coverage_declarations"], 1000):
        budget.check()
        _object(
            row,
            "domain_id purpose subject_id rule_id source_ids approval_ids conflict_ids "
            "revocation_ids replacement_ids declarations_sha256",
        )
        authority(row["subject_id"], [], [row["domain_id"]], row["purpose"])
        if (
            row["rule_id"] != domains[row["domain_id"]]["rule_id"]
            or (row["domain_id"], row["purpose"]) in coverage_keys
        ):
            raise _Failure("DECLARATION_INVALID")
        coverage_keys.add((row["domain_id"], row["purpose"]))
        for key, mapping in collections.items():
            row[key] = _ids(row[key], 10000, nonempty=False, budget=budget)
            _contained(row[key], mapping)
        authority(row["subject_id"], row["source_ids"], [row["domain_id"]], row["purpose"], each_domain=True)
        for key in ("approval_ids", "conflict_ids"):
            for identity in row[key]:
                referenced = collections[key][identity]
                if (referenced["domain_id"], referenced["purpose"]) != (row["domain_id"], row["purpose"]):
                    raise _Failure("DECLARATION_INVALID")
        _digest(row["declarations_sha256"])
        if row["declarations_sha256"] != _sha(_canonical({key: row[key] for key in collections})):
            raise _Failure("DECLARATION_INVALID")
    for key, mapping, identity in (
        ("sources", sources, "source_id"),
        ("approvals", approvals, "approval_id"),
        ("conflicts", conflicts, "conflict_id"),
        ("revocations", revocations, "revocation_id"),
        ("replacements", replacements, "replacement_id"),
    ):
        manifest[key] = sorted(mapping.values(), key=lambda x: x[identity])
    manifest["coverage_declarations"].sort(key=lambda x: (x["domain_id"], x["purpose"]))
    canonical = _canonical(manifest)
    budget.check(force=True)
    if len(canonical) > MANIFEST_LIMIT:
        raise _Failure("LIMIT_EXCEEDED")
    return manifest, canonical


_DIGEST_CHECK = "length({0})=64 AND {0} NOT GLOB '*[^0-9a-f]*'"
_DIGEST_COLUMNS = (
    "bootstrap_sha256",
    "request_key_digest",
    "config_raw_sha256",
    "manifest_raw_sha256",
    "config_sha256",
    "manifest_sha256",
)
_STAGE_DDL = (
    """CREATE TABLE trust_stage_candidates (
      stage_id TEXT PRIMARY KEY NOT NULL CHECK(length(stage_id)=36),
      authority_id TEXT NOT NULL REFERENCES control_authority(authority_id),
      activation_id TEXT NOT NULL CHECK(length(activation_id)=36),
      activation_generation INTEGER NOT NULL CHECK(typeof(activation_generation)='integer'
        AND activation_generation BETWEEN 1 AND 9223372036854775807),
      binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
      canonical_instance_id TEXT NOT NULL CHECK(length(canonical_instance_id)=36),
      admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),"""
    + ",".join(name + " TEXT NOT NULL CHECK(" + _DIGEST_CHECK.format(name) + ")" for name in _DIGEST_COLUMNS)
    + """,release_id TEXT NOT NULL CHECK(length(release_id)=36),config_id TEXT NOT NULL CHECK(length(config_id)=36),
      config_canonical BLOB NOT NULL CHECK(typeof(config_canonical)='blob' AND length(config_canonical)<=1048576),
      manifest_canonical BLOB NOT NULL CHECK(typeof(manifest_canonical)='blob' AND length(manifest_canonical)<=8388608),
      state TEXT NOT NULL CHECK(state='staged_unverified'),created_at TEXT NOT NULL,
      UNIQUE(authority_id,activation_id,admin_id,binding_id,request_key_digest),
      UNIQUE(authority_id,activation_id,binding_id,release_id))""",
    """CREATE TABLE trust_stage_audit (
      event_id TEXT PRIMARY KEY NOT NULL CHECK(length(event_id)=36),
      stage_id TEXT NOT NULL REFERENCES trust_stage_candidates(stage_id),
      admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),
      event TEXT NOT NULL CHECK(event='stage_created'),created_at TEXT NOT NULL)""",
)


def _sql_tokens(sql):
    if sql is None:
        return None
    return tuple(
        x if x.startswith(("'", '"')) else x.lower()
        for x in re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[^\s]", sql)
    )


def _database_shape(conn):
    return tuple(
        (r["type"], r["name"], r["tbl_name"], _sql_tokens(r["sql"]))
        for r in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
    )


def _schema(conn, *, require_stage):
    # Explicit, versioned extension only. Import lazily to avoid a module cycle;
    # unknown/partial B1 tables or migration records still fail closed.
    from .reservation import RESERVATION_DDL, RESERVATION_MIGRATION, RESERVATION_TABLES
    from .trust_config import CONFIG_DDL, CONFIG_MIGRATION, CONFIG_TABLES

    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    targets = {"trust_stage_candidates", "trust_stage_audit"}
    present = names.intersection(targets)
    migrations = conn.execute("SELECT migration_id,schema_version,applied_at FROM control_migrations").fetchall()
    ids = {r["migration_id"] for r in migrations}
    exists = MIGRATION in ids
    reservation_present = names.intersection(RESERVATION_TABLES)
    reservation_exists = RESERVATION_MIGRATION in ids
    if (
        (reservation_present and reservation_present != RESERVATION_TABLES)
        or bool(reservation_present) != reservation_exists
        or (reservation_exists and not exists)
    ):
        raise _Failure("CAPABILITY_UNAVAILABLE")
    config_present = names.intersection(CONFIG_TABLES)
    config_exists = CONFIG_MIGRATION in ids
    if (config_present and config_present != CONFIG_TABLES) or bool(config_present) != config_exists:
        raise _Failure("CAPABILITY_UNAVAILABLE")
    if config_exists and not exists:
        raise _Failure("CAPABILITY_UNAVAILABLE")
    if (
        (present and present != targets)
        or bool(present) != exists
        or not ids <= {"E00-CONTROL-0001", MIGRATION, CONFIG_MIGRATION, RESERVATION_MIGRATION}
        or "E00-CONTROL-0001" not in ids
    ):
        raise _Failure("CAPABILITY_UNAVAILABLE")
    for row in migrations:
        if type(row["schema_version"]) is not int or row["schema_version"] != 1:
            raise _Failure("CAPABILITY_UNAVAILABLE")
        _utc(row["applied_at"])
    with sqlite3.connect(":memory:") as reference:
        reference.row_factory = sqlite3.Row
        for sql in (
            *LEGACY_DDL,
            *S1_DDL,
            *(_STAGE_DDL if exists else ()),
            *(CONFIG_DDL if config_exists else ()),
            *(RESERVATION_DDL if reservation_exists else ()),
        ):
            reference.execute(sql)
        if _database_shape(reference) != _database_shape(conn):
            raise _Failure("CAPABILITY_UNAVAILABLE")
    if require_stage and not exists:
        raise _Failure("CAPABILITY_UNAVAILABLE")
    return exists


def _protected_bootstrap(path):
    path = checked_path(path)
    info = path.stat()
    parent = path.parent.stat()
    if (
        stat.S_IMODE(info.st_mode) != 0o600
        or stat.S_IMODE(parent.st_mode) != 0o700
        or parent.st_uid != os.getuid()
        or info.st_uid != os.getuid()
        or os.geteuid() != os.getuid()
    ):
        raise _Failure("ADMIN_UNAVAILABLE")
    identity = (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_uid,
        stat.S_IMODE(info.st_mode),
    )
    directory = (parent.st_dev, parent.st_ino, parent.st_uid, stat.S_IMODE(parent.st_mode))
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise _Failure("ADMIN_UNAVAILABLE")
        chunks = []
        remaining = BOOTSTRAP_LIMIT + 1
        while remaining:
            data = os.read(descriptor, remaining)
            if not data:
                break
            chunks.append(data)
            remaining -= len(data)
        raw = b"".join(chunks)
        if len(raw) > BOOTSTRAP_LIMIT:
            raise _Failure("LIMIT_EXCEEDED")
    finally:
        os.close(descriptor)
    final = path.stat()
    directory_after = path.parent.stat()
    if (
        final.st_dev,
        final.st_ino,
        final.st_size,
        final.st_mtime_ns,
        final.st_ctime_ns,
        final.st_uid,
        stat.S_IMODE(final.st_mode),
    ) != identity or (
        directory_after.st_dev,
        directory_after.st_ino,
        directory_after.st_uid,
        stat.S_IMODE(directory_after.st_mode),
    ) != directory:
        raise _Failure("ADMIN_UNAVAILABLE")
    return raw, identity, directory


def _bootstrap(raw):
    data = _parse(raw, BOOTSTRAP_LIMIT, _Budget())
    _object(data, "schema admin_id admin_uid control max_staged_bytes")
    if (
        type(data["schema"]) is not int
        or data["schema"] != 1
        or type(data["admin_uid"]) is not int
        or data["admin_uid"] < 0
        or data["admin_uid"] != os.getuid()
        or data["admin_uid"] != os.geteuid()
        or type(data["max_staged_bytes"]) is not int
        or data["max_staged_bytes"] != QUOTA
    ):
        raise _Failure("ADMIN_UNAVAILABLE")
    _id(data["admin_id"])
    deployment = data["control"]
    _object(deployment, "control_db_path activation_file_path lock_file_path fixtures fixtures_digest")
    fixtures = []
    for item in _array(deployment["fixtures"], 256):
        _object(item, "authority_id binding_id canonical_instance_id test_database_path")
        fixtures.append(c.SyntheticInstanceFixture(**item))
    return data, c.ExperimentDeployment(**{**deployment, "fixtures": tuple(fixtures)})


def _safe_failure(exc):
    if isinstance(exc, _Failure):
        return StageFailure(exc.reason)
    if isinstance(exc, ControlStorageError):
        if exc.reason == "CONTROL_BUSY":
            return StageFailure("CONTROL_BUSY")
        if exc.reason == "ACTIVATION_UNAVAILABLE":
            return StageFailure("STATE_CHANGED")
        return StageFailure("CONTROL_STORAGE_UNAVAILABLE")
    if isinstance(exc, (OSError, ControlInitializationError, _InstanceFailure)):
        return StageFailure("ADMIN_UNAVAILABLE")
    if isinstance(exc, sqlite3.Error):
        return StageFailure("CONTROL_STORAGE_UNAVAILABLE")
    return StageFailure("INVALID_INPUT")


class TrustStageService:
    def __new__(cls):
        raise TypeError("Protected bootstrap factory required")

    @classmethod
    def open_experiment(cls, *, bootstrap_path: str):
        try:
            if type(bootstrap_path) is not str:
                raise _Failure("ADMIN_UNAVAILABLE")
            raw, identity, directory = _protected_bootstrap(Path(bootstrap_path))
            data, deployment = _bootstrap(raw)
            # Reuse the approved S1 deployment validator, without obtaining a
            # business context or calling a canonical/store constructor.
            ControlService.for_experiment(deployment=deployment)
            service = object.__new__(cls)
            service._pid = os.getpid()
            service._uid = os.getuid()
            service._bootstrap_path = Path(bootstrap_path)
            service._bootstrap_identity = identity
            service._bootstrap_directory = directory
            service._bootstrap_sha = _sha(raw)
            service._admin = data["admin_id"]
            service._deployment = deployment
            service._fixtures = {f.binding_id: f for f in deployment.fixtures}
            service._fixture_identity = {
                f.binding_id: _file_identity(f.test_database_path) for f in deployment.fixtures
            }
            service._store = ControlStore(
                deployment.control_db_path, deployment.activation_file_path, deployment.lock_file_path
            )
            service._check_admin()
            return service
        except (
            _Failure,
            ControlStorageError,
            ControlInitializationError,
            _InstanceFailure,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            sqlite3.Error,
        ) as exc:
            raise TrustStageInitializationError(_safe_failure(exc).reason) from None

    def _check_admin(self):
        if os.getpid() != self._pid or os.getuid() != self._uid or os.geteuid() != self._uid:
            raise _Failure("ADMIN_UNAVAILABLE")
        try:
            raw, identity, directory = _protected_bootstrap(self._bootstrap_path)
            if (
                identity != self._bootstrap_identity
                or directory != self._bootstrap_directory
                or _sha(raw) != self._bootstrap_sha
            ):
                raise _Failure("ADMIN_UNAVAILABLE")
            for binding, fixture in self._fixtures.items():
                if _file_identity(fixture.test_database_path) != self._fixture_identity[binding]:
                    raise _Failure("ADMIN_UNAVAILABLE")
        except (ControlStorageError, OSError, ValueError, _InstanceFailure):
            raise _Failure("ADMIN_UNAVAILABLE") from None

    def _binding(self, conn, binding_id, scope=None):
        fixture = self._fixtures.get(binding_id)
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        control = conn.execute("SELECT * FROM control_bindings WHERE binding_id=?", (binding_id,)).fetchone()
        authority = conn.execute("SELECT * FROM control_authority WHERE singleton=1").fetchone()
        if (
            fixture is None
            or row is None
            or control is None
            or authority is None
            or authority["authority_id"] != fixture.authority_id
            or control["canonical_instance_id"] != fixture.canonical_instance_id
            or control["canonical_real_path"] != fixture.test_database_path
            or str(Path(row["palace"]) / "truth" / "strata.db") != fixture.test_database_path
            or control["state"] != "active"
            or control["pending_operation_id"] is not None
        ):
            raise _Failure("STATE_CHANGED")
        if scope is not None and any(
            scope[key] != row[key] for key in ("binding_id", "tenant_id", "user_id", "project_id", "memory_space_id")
        ):
            raise _Failure("DECLARATION_INVALID")
        if scope is not None and scope["module_id"] is not None:
            raise _Failure("DECLARATION_INVALID")
        return authority, control

    def _checkpoint(self, point):
        # Only overridden by owned-process fault tests, never supplied by a request.
        pass

    def migrate_stage(self):
        try:
            self._check_admin()
            with self._store._administrative() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._store._check_active(conn)
                self._check_admin()
                for binding in self._fixtures:
                    self._binding(conn, binding)
                if conn.execute("SELECT 1 FROM control_bindings WHERE pending_operation_id IS NOT NULL").fetchone():
                    raise _Failure("STATE_CHANGED")
                exists = _schema(conn, require_stage=False)
                if not exists:
                    for sql in _STAGE_DDL:
                        conn.execute(sql)
                    conn.execute("INSERT INTO control_migrations VALUES(?,1,?)", (MIGRATION, ControlStore._now()))
                self._checkpoint("migration_before_commit")
                conn.commit()
            return StageMigration("already_present" if exists else "migrated")
        except (_Failure, ControlStorageError, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            return _safe_failure(exc)

    def stage(
        self,
        *,
        config_bytes: bytes,
        manifest_bytes: bytes,
        expected_activation_id: str,
        expected_activation_generation: int,
        request_key: str,
    ):
        try:
            self._check_admin()
            budget = _Budget()
            _uuid(expected_activation_id)
            if (
                type(expected_activation_generation) is not int
                or not 1 <= expected_activation_generation <= c.MAX_REVISION
            ):
                raise _Failure("INVALID_INPUT")
            try:
                c.identifier(request_key)
            except ValueError:
                raise _Failure("INVALID_INPUT") from None
            if type(config_bytes) is not bytes or type(manifest_bytes) is not bytes:
                raise _Failure("INVALID_INPUT")
            if (
                len(config_bytes) > CONFIG_LIMIT
                or len(manifest_bytes) > MANIFEST_LIMIT
                or len(config_bytes) + len(manifest_bytes) > CONFIG_LIMIT + MANIFEST_LIMIT
            ):
                raise _Failure("LIMIT_EXCEEDED")
            config, config_canonical, maintainers, repositories, domains = _configuration(config_bytes, budget)
            manifest, manifest_canonical = _manifest(
                manifest_bytes, config, config_canonical, maintainers, repositories, domains, budget
            )
            config_hash, manifest_hash = _sha(config_canonical), _sha(manifest_canonical)
            request_hash = _sha(request_key.encode("utf-8"))
            with self._store.locked() as conn:
                self._check_admin()
                budget.check(force=True)
                authority, binding = self._binding(conn, config["scope"]["binding_id"], config["scope"])
                if (authority["activation_id"], authority["activation_generation"]) != (
                    expected_activation_id,
                    expected_activation_generation,
                ):
                    raise _Failure("STATE_CHANGED")
                _schema(conn, require_stage=True)
                key = (
                    authority["authority_id"],
                    authority["activation_id"],
                    self._admin,
                    binding["binding_id"],
                    request_hash,
                )
                prior = conn.execute(
                    "SELECT "
                    "stage_id,release_id,config_id,config_sha256,manifest_sha256,canonical_instance_id,bootstrap_sha256"
                    " FROM trust_stage_candidates WHERE authority_id=? AND activation_id=? "
                    "AND admin_id=? AND binding_id=? AND request_key_digest=?",
                    key,
                ).fetchone()
                if prior is not None:
                    if (
                        prior["config_sha256"],
                        prior["manifest_sha256"],
                        prior["canonical_instance_id"],
                        prior["bootstrap_sha256"],
                    ) != (config_hash, manifest_hash, binding["canonical_instance_id"], self._bootstrap_sha):
                        raise _Failure("KEY_CONFLICT")
                    result = StageReplay(
                        prior["stage_id"], prior["release_id"], prior["config_id"], config_hash, manifest_hash
                    )
                else:
                    if conn.execute(
                        "SELECT 1 FROM trust_stage_candidates WHERE authority_id=? AND "
                        "activation_id=? AND binding_id=? AND release_id=?",
                        (
                            authority["authority_id"],
                            authority["activation_id"],
                            binding["binding_id"],
                            manifest["release_id"],
                        ),
                    ).fetchone():
                        raise _Failure("KEY_CONFLICT")
                    count, used = conn.execute(
                        "SELECT "
                        "count(*),coalesce(sum(length(config_canonical)+length(manifest_canonical)),0)"
                        " FROM trust_stage_candidates"
                    ).fetchone()
                    if count >= COUNT_LIMIT or used + len(config_canonical) + len(manifest_canonical) > QUOTA:
                        raise _Failure("LIMIT_EXCEEDED")
                    stage_id = str(uuid4())
                    now = ControlStore._now()
                    row = dict(
                        stage_id=stage_id,
                        authority_id=authority["authority_id"],
                        activation_id=authority["activation_id"],
                        activation_generation=authority["activation_generation"],
                        binding_id=binding["binding_id"],
                        canonical_instance_id=binding["canonical_instance_id"],
                        admin_id=self._admin,
                        bootstrap_sha256=self._bootstrap_sha,
                        request_key_digest=request_hash,
                        release_id=manifest["release_id"],
                        config_id=config["config_id"],
                        config_raw_sha256=_sha(config_bytes),
                        manifest_raw_sha256=_sha(manifest_bytes),
                        config_sha256=config_hash,
                        manifest_sha256=manifest_hash,
                        config_canonical=config_canonical,
                        manifest_canonical=manifest_canonical,
                        state="staged_unverified",
                        created_at=now,
                    )
                    conn.execute(
                        "INSERT INTO trust_stage_candidates ("
                        + ",".join(row)
                        + ") VALUES ("
                        + ",".join("?" for _ in row)
                        + ")",
                        tuple(row.values()),
                    )
                    conn.execute(
                        "INSERT INTO trust_stage_audit VALUES(?,?,?,?,?)",
                        (str(uuid4()), stage_id, self._admin, "stage_created", now),
                    )
                    result = StageCreated(
                        stage_id, manifest["release_id"], config["config_id"], config_hash, manifest_hash
                    )
                budget.check(force=True)
                self._check_admin()
                self._checkpoint("stage_before_commit")
            self._checkpoint("stage_after_commit")
            return result
        except (
            _Failure,
            ControlStorageError,
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
        ) as exc:
            return _safe_failure(exc)

    def read_staged(self, *, stage_id: str):
        try:
            self._check_admin()
            _uuid(stage_id)
            with self._store.locked(readonly=True) as conn:
                self._check_admin()
                _schema(conn, require_stage=True)
                # Inspect metadata/length before materializing either BLOB.
                row = conn.execute(
                    "SELECT "
                    "stage_id,authority_id,activation_id,activation_generation,binding_id,canonical_instance_id,admin_id,bootstrap_sha256,config_sha256,manifest_sha256,state,length(config_canonical)"
                    " AS config_length,length(manifest_canonical) AS manifest_length FROM "
                    "trust_stage_candidates WHERE stage_id=?",
                    (stage_id,),
                ).fetchone()
                if row is None or row["admin_id"] != self._admin or row["bootstrap_sha256"] != self._bootstrap_sha:
                    raise _Failure("ADMIN_UNAVAILABLE")
                authority, binding = self._binding(conn, row["binding_id"])
                if (
                    row["authority_id"],
                    row["activation_id"],
                    row["activation_generation"],
                    row["canonical_instance_id"],
                ) != (
                    authority["authority_id"],
                    authority["activation_id"],
                    authority["activation_generation"],
                    binding["canonical_instance_id"],
                ):
                    raise _Failure("STATE_CHANGED")
                if (
                    row["state"] != "staged_unverified"
                    or not 0 <= row["config_length"] <= CONFIG_LIMIT
                    or not 0 <= row["manifest_length"] <= MANIFEST_LIMIT
                ):
                    raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
                config_raw, manifest_raw = conn.execute(
                    "SELECT config_canonical,manifest_canonical FROM trust_stage_candidates WHERE stage_id=?",
                    (stage_id,),
                ).fetchone()
                if (
                    type(config_raw) is not bytes
                    or type(manifest_raw) is not bytes
                    or (_sha(config_raw), _sha(manifest_raw)) != (row["config_sha256"], row["manifest_sha256"])
                ):
                    raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
                result = StagedBytes(stage_id, config_raw, manifest_raw)
                self._check_admin()
            return result
        except (_Failure, ControlStorageError, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            return _safe_failure(exc)
