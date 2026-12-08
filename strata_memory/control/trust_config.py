"""Experimental local-administrator configuration policy, never a business release."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from . import contracts as c
from . import trust_stage as stage
from .lifecycle import ControlStorageError
from .store import ControlStore

CONFIG_MIGRATION = "E00-CONTROL-0003-S2B1"
CONFIG_TABLES = frozenset(
    {
        "trust_config_objects",
        "trust_config_publications",
        "trust_config_heads",
        "trust_config_operations",
        "trust_config_audit",
    }
)
OBJECT_QUOTA = 16777216
ROW_QUOTA = 1000
_REASONS = frozenset(
    {
        "INVALID_INPUT",
        "ADMIN_UNAVAILABLE",
        "STATE_CHANGED",
        "CONTROL_BUSY",
        "CONTROL_STORAGE_UNAVAILABLE",
        "CAPABILITY_UNAVAILABLE",
        "KEY_CONFLICT",
        "CONFIG_EXPIRED",
        "LIMIT_EXCEEDED",
    }
)


def _digest_column(name):
    return name + " TEXT NOT NULL CHECK(length(" + name + ")=64 AND " + name + " NOT GLOB '*[^0-9a-f]*')"


def _revision_column(name):
    return (
        name
        + " INTEGER NOT NULL CHECK(typeof("
        + name
        + ")='integer' AND "
        + name
        + " BETWEEN 1 AND 9223372036854775807)"
    )


CONFIG_DDL = (
    """CREATE TABLE trust_config_objects (
      config_sha256 TEXT PRIMARY KEY NOT NULL CHECK(length(config_sha256)=64 AND config_sha256 NOT GLOB '*[^0-9a-f]*'),
      config_id TEXT NOT NULL CHECK(length(config_id)=36),
      config_canonical BLOB NOT NULL CHECK(typeof(config_canonical)='blob' AND length(config_canonical)<=1048576),
      valid_from TEXT NOT NULL,valid_until TEXT NOT NULL,CHECK(valid_from<valid_until))""",
    """CREATE TABLE trust_config_publications (
      publication_id TEXT PRIMARY KEY NOT NULL CHECK(length(publication_id)=36),
      authority_id TEXT NOT NULL REFERENCES control_authority(authority_id),
      activation_id TEXT NOT NULL CHECK(length(activation_id)=36),"""
    + _revision_column("activation_generation")
    + """,
      binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
      canonical_instance_id TEXT NOT NULL CHECK(length(canonical_instance_id)=36),
      admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),"""
    + _digest_column("bootstrap_sha256")
    + """,
      stage_id TEXT NOT NULL REFERENCES trust_stage_candidates(stage_id),
      config_sha256 TEXT NOT NULL REFERENCES trust_config_objects(config_sha256),"""
    + _revision_column("approval_config_revision")
    + ","
    + _revision_column("trust_revision")
    + """,
      created_at TEXT NOT NULL,
      UNIQUE(authority_id,activation_id,binding_id,approval_config_revision))""",
    """CREATE TABLE trust_config_heads (
      binding_id TEXT PRIMARY KEY NOT NULL REFERENCES bindings(binding_id),
      publication_id TEXT UNIQUE NOT NULL REFERENCES trust_config_publications(publication_id))""",
    """CREATE TABLE trust_config_operations (
      authority_id TEXT NOT NULL REFERENCES control_authority(authority_id),
      activation_id TEXT NOT NULL CHECK(length(activation_id)=36),
      binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
      admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),"""
    + _digest_column("request_key_digest")
    + ","
    + _digest_column("request_digest")
    + """,
      publication_id TEXT NOT NULL REFERENCES trust_config_publications(publication_id),
      PRIMARY KEY(authority_id,activation_id,binding_id,admin_id,request_key_digest))""",
    """CREATE TABLE trust_config_audit (
      event_id TEXT PRIMARY KEY NOT NULL CHECK(length(event_id)=36),
      publication_id TEXT UNIQUE NOT NULL REFERENCES trust_config_publications(publication_id),
      event TEXT NOT NULL CHECK(event='config_published'),
      admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),created_at TEXT NOT NULL)""",
)


class _Failure(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class TrustConfigInitializationError(Exception):
    def __init__(self, reason):
        self.reason = reason if reason in _REASONS else "ADMIN_UNAVAILABLE"
        super().__init__(self.reason)


@dataclass(frozen=True, slots=True)
class ConfigFailure:
    reason: str
    status: str = "unavailable"


@dataclass(frozen=True, slots=True)
class ConfigMigration:
    status: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _Metadata:
    publication_id: str
    authority_id: str
    activation_id: str
    activation_generation: int
    binding_id: str
    canonical_instance_id: str
    config_id: str
    config_sha256: str
    approval_config_revision: int
    trust_revision: int
    authentication: str = "local_admin_policy"
    trust_state: str = "configured"
    release_available: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfigPublished(_Metadata):
    status: str = "configured"


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfigReplay(_Metadata):
    status: str = "replayed_configured"


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfigSnapshot(_Metadata):
    config_bytes: bytes
    checked_at: str
    valid_until: str
    status: str = "configured_snapshot"


def _failure(exc):
    if isinstance(exc, _Failure):
        return ConfigFailure(exc.reason)
    result = stage._safe_failure(exc)
    return ConfigFailure(result.reason if result.reason in _REASONS else "CONTROL_STORAGE_UNAVAILABLE")


def _capability(conn):
    stage._schema(conn, require_stage=True)
    if conn.execute("SELECT 1 FROM control_migrations WHERE migration_id=?", (CONFIG_MIGRATION,)).fetchone() is None:
        raise _Failure("CAPABILITY_UNAVAILABLE")


def _valid_now(config):
    now = datetime.now(timezone.utc)
    if not stage._utc(config["valid_from"]) <= now < stage._utc(config["valid_until"]):
        raise _Failure("CONFIG_EXPIRED")
    return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _trust(binding):
    if binding["trust_state"] == "active":
        raise _Failure("CAPABILITY_UNAVAILABLE")
    try:
        c.revision(binding["trust_revision"])
        if binding["trust_state"] == "unconfigured":
            if binding["approval_config_revision"] is not None:
                raise ValueError()
        elif binding["trust_state"] == "configured":
            c.revision(binding["approval_config_revision"])
        else:
            raise ValueError()
        if any(
            binding[key] is not None
            for key in (
                "registration_revision",
                "approval_revision",
                "conflict_revision",
                "release_id",
                "release_manifest_digest",
            )
        ):
            raise ValueError()
    except (ValueError, TypeError):
        raise _Failure("CONTROL_STORAGE_UNAVAILABLE") from None


def _metadata(publication, config):
    fields = {
        name: publication[name]
        for name in (
            "publication_id",
            "authority_id",
            "activation_id",
            "activation_generation",
            "binding_id",
            "canonical_instance_id",
            "approval_config_revision",
            "trust_revision",
        )
    }
    fields.update(config_id=config["config_id"], config_sha256=publication["config_sha256"])
    try:
        for key in ("publication_id", "authority_id", "activation_id", "canonical_instance_id", "config_id"):
            c._uuid(fields[key])
        for key in ("activation_generation", "approval_config_revision", "trust_revision"):
            c.revision(fields[key])
        c.identifier(fields["binding_id"])
        c._digest(fields["config_sha256"])
    except (ValueError, TypeError):
        raise _Failure("CONTROL_STORAGE_UNAVAILABLE") from None
    return fields


class TrustConfigService:
    def __new__(cls):
        raise TypeError("Protected bootstrap factory required")

    @classmethod
    def open_experiment(cls, *, bootstrap_path: str):
        try:
            administrator = stage.TrustStageService.open_experiment(bootstrap_path=bootstrap_path)
            instance = object.__new__(cls)
            instance._administrator = administrator
            instance._store = administrator._store
            return instance
        except stage.TrustStageInitializationError as exc:
            raise TrustConfigInitializationError(exc.reason) from None

    def _checkpoint(self, point):
        # Fault injection on owned tests only; never a callable request argument.
        pass

    def migrate_config(self):
        try:
            self._administrator._check_admin()
            with self._store._administrative() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._store._check_active(conn)
                self._administrator._check_admin()
                stage._schema(conn, require_stage=True)
                for binding_id in self._administrator._fixtures:
                    self._administrator._binding(conn, binding_id)
                if conn.execute("SELECT 1 FROM control_bindings WHERE pending_operation_id IS NOT NULL").fetchone():
                    raise _Failure("STATE_CHANGED")
                exists = (
                    conn.execute(
                        "SELECT 1 FROM control_migrations WHERE migration_id=?", (CONFIG_MIGRATION,)
                    ).fetchone()
                    is not None
                )
                if not exists:
                    for sql in CONFIG_DDL:
                        conn.execute(sql)
                    conn.execute(
                        "INSERT INTO control_migrations VALUES(?,1,?)", (CONFIG_MIGRATION, ControlStore._now())
                    )
                self._checkpoint("migration_before_commit")
                self._administrator._check_admin()
                conn.commit()
            return ConfigMigration("already_present" if exists else "migrated")
        except (
            _Failure,
            stage._Failure,
            ControlStorageError,
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            return _failure(exc)

    def _stage_metadata(self, conn, stage_id):
        row = conn.execute(
            "SELECT "
            "stage_id,authority_id,activation_id,activation_generation,binding_id,canonical_instance_id,admin_id,bootstrap_sha256,config_id,config_sha256,state,length(config_canonical)"
            " AS config_length FROM trust_stage_candidates WHERE stage_id=?",
            (stage_id,),
        ).fetchone()
        if row is None:
            raise _Failure("ADMIN_UNAVAILABLE")
        if (
            row["admin_id"] != self._administrator._admin
            or row["bootstrap_sha256"] != self._administrator._bootstrap_sha
        ):
            raise _Failure("ADMIN_UNAVAILABLE")
        authority, binding = self._administrator._binding(conn, row["binding_id"])
        if (row["authority_id"], row["activation_id"], row["activation_generation"], row["canonical_instance_id"]) != (
            authority["authority_id"],
            authority["activation_id"],
            authority["activation_generation"],
            binding["canonical_instance_id"],
        ):
            raise _Failure("STATE_CHANGED")
        if (
            row["state"] != "staged_unverified"
            or type(row["config_length"]) is not int
            or not 0 <= row["config_length"] <= stage.CONFIG_LIMIT
        ):
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        return row, authority, binding

    def _parse_config(self, raw, digest, budget, *, config_id=None):
        if type(raw) is not bytes or len(raw) > stage.CONFIG_LIMIT or stage._sha(raw) != digest:
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        try:
            config, canonical, *_ = stage._configuration(raw, budget)
        except stage._Failure as exc:
            raise _Failure(
                "LIMIT_EXCEEDED" if exc.reason == "LIMIT_EXCEEDED" else "CONTROL_STORAGE_UNAVAILABLE"
            ) from None
        if canonical != raw or (config_id is not None and config["config_id"] != config_id):
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        return config

    def _object(self, conn, digest, budget):
        row = conn.execute(
            "SELECT config_sha256,config_id,valid_from,valid_until,length(config_canonical)"
            " AS config_length FROM trust_config_objects WHERE config_sha256=?",
            (digest,),
        ).fetchone()
        if row is None or type(row["config_length"]) is not int or not 0 <= row["config_length"] <= stage.CONFIG_LIMIT:
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        raw = conn.execute(
            "SELECT config_canonical FROM trust_config_objects WHERE config_sha256=?", (digest,)
        ).fetchone()[0]
        config = self._parse_config(raw, digest, budget, config_id=row["config_id"])
        if (row["valid_from"], row["valid_until"]) != (config["valid_from"], config["valid_until"]):
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        return config, raw

    def _head(self, conn, authority, binding, budget, *, allow_historical=False):
        head = conn.execute(
            "SELECT publication_id FROM trust_config_heads WHERE binding_id=?", (binding["binding_id"],)
        ).fetchone()
        if binding["trust_state"] == "unconfigured":
            if head is not None:
                raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
            return None, None, None
        if head is None:
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        publication = conn.execute(
            "SELECT * FROM trust_config_publications WHERE publication_id=?", (head["publication_id"],)
        ).fetchone()
        if publication is None:
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        if (
            publication["admin_id"] != self._administrator._admin
            or publication["bootstrap_sha256"] != self._administrator._bootstrap_sha
        ):
            raise _Failure("ADMIN_UNAVAILABLE")
        if (
            publication["authority_id"],
            publication["binding_id"],
            publication["canonical_instance_id"],
            publication["approval_config_revision"],
            publication["trust_revision"],
        ) != (
            authority["authority_id"],
            binding["binding_id"],
            binding["canonical_instance_id"],
            binding["approval_config_revision"],
            binding["trust_revision"],
        ):
            raise _Failure("STATE_CHANGED")
        if (publication["activation_id"], publication["activation_generation"]) != (
            authority["activation_id"],
            authority["activation_generation"],
        ):
            if not allow_historical:
                raise _Failure("STATE_CHANGED")
            if (
                publication["activation_id"] == authority["activation_id"]
                or publication["activation_generation"] >= authority["activation_generation"]
            ):
                raise _Failure("STATE_CHANGED")
        config, raw = self._object(conn, publication["config_sha256"], budget)
        self._administrator._binding(conn, binding["binding_id"], config["scope"])
        _metadata(publication, config)
        return publication, config, raw

    def publish_config(
        self,
        *,
        stage_id: str,
        expected_activation_id: str,
        expected_activation_generation: int,
        expected_trust_revision: int,
        expected_config_revision: int | None,
        request_key: str,
    ):
        try:
            self._administrator._check_admin()
            try:
                c._uuid(stage_id)
                c._uuid(expected_activation_id)
                c.revision(expected_activation_generation)
                c.revision(expected_trust_revision)
                c.identifier(request_key)
                if expected_config_revision is not None:
                    c.revision(expected_config_revision)
            except (ValueError, TypeError):
                raise _Failure("INVALID_INPUT") from None
            request = dict(
                schema="strata.trust-config-request/1",
                stage_id=stage_id,
                expected_activation_id=expected_activation_id,
                expected_activation_generation=expected_activation_generation,
                expected_trust_revision=expected_trust_revision,
                expected_config_revision=expected_config_revision,
            )
            request_digest = stage._sha(stage._canonical(request))
            key_digest = stage._sha(request_key.encode("utf-8"))
            budget = stage._Budget()
            with self._store.locked() as conn:
                self._administrator._check_admin()
                budget.check(force=True)
                _capability(conn)
                staged, authority, binding = self._stage_metadata(conn, stage_id)
                _trust(binding)
                operation_key = (
                    authority["authority_id"],
                    authority["activation_id"],
                    binding["binding_id"],
                    self._administrator._admin,
                    key_digest,
                )
                operation = conn.execute(
                    "SELECT request_digest,publication_id FROM trust_config_operations "
                    "WHERE authority_id=? AND activation_id=? AND binding_id=? AND "
                    "admin_id=? AND request_key_digest=?",
                    operation_key,
                ).fetchone()
                if operation is not None and operation["request_digest"] != request_digest:
                    raise _Failure("KEY_CONFLICT")
                if operation is None and (
                    expected_activation_id,
                    expected_activation_generation,
                    expected_trust_revision,
                    expected_config_revision,
                ) != (
                    authority["activation_id"],
                    authority["activation_generation"],
                    binding["trust_revision"],
                    binding["approval_config_revision"],
                ):
                    raise _Failure("STATE_CHANGED")
                config_raw = conn.execute(
                    "SELECT config_canonical FROM trust_stage_candidates WHERE stage_id=?", (stage_id,)
                ).fetchone()[0]
                config = self._parse_config(config_raw, staged["config_sha256"], budget, config_id=staged["config_id"])
                self._administrator._binding(conn, binding["binding_id"], config["scope"])
                current, _, _ = self._head(conn, authority, binding, budget, allow_historical=operation is None)
                if operation is not None:
                    if (
                        current is None
                        or current["publication_id"] != operation["publication_id"]
                        or current["stage_id"] != stage_id
                        or current["config_sha256"] != staged["config_sha256"]
                    ):
                        raise _Failure("STATE_CHANGED")
                    result = ConfigReplay(**_metadata(current, config))
                else:
                    revision = (
                        1 if binding["trust_state"] == "unconfigured" else binding["approval_config_revision"] + 1
                    )
                    trust_revision = binding["trust_revision"] + 1
                    if revision > c.MAX_REVISION or trust_revision > c.MAX_REVISION:
                        raise _Failure("STATE_CHANGED")
                    existing = conn.execute(
                        "SELECT config_sha256 FROM trust_config_objects WHERE config_sha256=?",
                        (staged["config_sha256"],),
                    ).fetchone()
                    if existing is not None:
                        _, stored_raw = self._object(conn, staged["config_sha256"], budget)
                        if stored_raw != config_raw:
                            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
                    used = conn.execute(
                        "SELECT coalesce(sum(length(config_canonical)),0) FROM trust_config_objects"
                    ).fetchone()[0]
                    publications = conn.execute("SELECT count(*) FROM trust_config_publications").fetchone()[0]
                    operations = conn.execute("SELECT count(*) FROM trust_config_operations").fetchone()[0]
                    if (
                        used + (0 if existing else len(config_raw)) > OBJECT_QUOTA
                        or publications >= ROW_QUOTA
                        or operations >= ROW_QUOTA
                    ):
                        raise _Failure("LIMIT_EXCEEDED")
                    if existing is None:
                        conn.execute(
                            "INSERT INTO trust_config_objects VALUES(?,?,?,?,?)",
                            (
                                staged["config_sha256"],
                                config["config_id"],
                                config_raw,
                                config["valid_from"],
                                config["valid_until"],
                            ),
                        )
                    publication = dict(
                        publication_id=str(uuid4()),
                        authority_id=authority["authority_id"],
                        activation_id=authority["activation_id"],
                        activation_generation=authority["activation_generation"],
                        binding_id=binding["binding_id"],
                        canonical_instance_id=binding["canonical_instance_id"],
                        admin_id=self._administrator._admin,
                        bootstrap_sha256=self._administrator._bootstrap_sha,
                        stage_id=stage_id,
                        config_sha256=staged["config_sha256"],
                        approval_config_revision=revision,
                        trust_revision=trust_revision,
                        created_at=ControlStore._now(),
                    )
                    conn.execute(
                        "INSERT INTO trust_config_publications("
                        + ",".join(publication)
                        + ") VALUES("
                        + ",".join("?" for _ in publication)
                        + ")",
                        tuple(publication.values()),
                    )
                    conn.execute(
                        "INSERT INTO trust_config_heads VALUES(?,?) ON CONFLICT(binding_id)"
                        " DO UPDATE SET publication_id=excluded.publication_id",
                        (binding["binding_id"], publication["publication_id"]),
                    )
                    conn.execute(
                        "INSERT INTO trust_config_operations VALUES(?,?,?,?,?,?,?)",
                        (*operation_key, request_digest, publication["publication_id"]),
                    )
                    conn.execute(
                        "INSERT INTO trust_config_audit VALUES(?,?,?,?,?)",
                        (
                            str(uuid4()),
                            publication["publication_id"],
                            "config_published",
                            self._administrator._admin,
                            publication["created_at"],
                        ),
                    )
                    conn.execute(
                        "UPDATE control_bindings SET "
                        "trust_state='configured',approval_config_revision=?,trust_revision=?,changed_at=?"
                        " WHERE binding_id=?",
                        (revision, trust_revision, ControlStore._now(), binding["binding_id"]),
                    )
                    result = ConfigPublished(**_metadata(publication, config))
                self._checkpoint("publish_before_commit")
                self._administrator._check_admin()
                budget.check(force=True)
                _valid_now(config)
            self._checkpoint("publish_after_commit")
            return result
        except (
            _Failure,
            stage._Failure,
            ControlStorageError,
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
            UnicodeError,
        ) as exc:
            return _failure(exc)

    def read_current_config(self, *, binding_id: str):
        try:
            self._administrator._check_admin()
            try:
                c.identifier(binding_id)
            except (ValueError, TypeError):
                raise _Failure("INVALID_INPUT") from None
            budget = stage._Budget()
            with self._store.locked(readonly=True) as conn:
                self._administrator._check_admin()
                budget.check(force=True)
                _capability(conn)
                authority, binding = self._administrator._binding(conn, binding_id)
                _trust(binding)
                if binding["trust_state"] != "configured":
                    raise _Failure("CAPABILITY_UNAVAILABLE")
                publication, config, raw = self._head(conn, authority, binding, budget)
                self._checkpoint("read_before_return")
                self._administrator._check_admin()
                budget.check(force=True)
                checked_at = _valid_now(config)
                result = ConfigSnapshot(
                    **_metadata(publication, config),
                    config_bytes=raw,
                    checked_at=checked_at,
                    valid_until=config["valid_until"],
                )
            return result
        except (
            _Failure,
            stage._Failure,
            ControlStorageError,
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            return _failure(exc)
