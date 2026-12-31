"""Experimental local recovery with a separately protected, non-rollback witness.

Use only on new disposable projects. All source mutations must use protected_write.
The operator isolates the trusted witness from the archive and source fault domains.
preflight_loss only inspects the latest sealed image; it never authorizes a restore.
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..governance.project_access import ProjectAccessRegistry
from ..storage import project_state
from ..storage.replica_guard import definitions, permit
from . import recovery as r


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private(path):
    path = r._path(path, directory=True)
    info = path.stat()
    r._check(info.st_uid == os.getuid() and not info.st_mode & 0o077, "UNSAFE_DIRECTORY")
    return path


@contextmanager
def _lock(directory, *, wait=False):
    import fcntl
    import time

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Only regular service requests tolerate short contention. Re-read the
        # authoritative tip AFTER acquisition. Never retry the operation itself.
        deadline = time.monotonic() + 0.35
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)


def _publish(directory, old, state, **fields):
    seq = old["seq"] + 1
    record = dict(old, seq=seq, state=state, **fields)
    if seq > 1:
        record["previous"] = r._sha(directory / f"{seq - 1}.json")
    final = directory / f"{seq}.json"
    temp = directory / ("stage-" + secrets.token_hex(16))
    r._write_json(temp, record)
    _sync(temp)
    os.link(temp, final)
    temp.unlink()
    _sync(directory)
    # A lost or truncated suffix must never select an earlier ready image.
    r._write_json(temp, dict(seq=seq, sha256=r._sha(final)))
    _sync(temp)
    os.replace(temp, directory / "HEAD")
    _sync(directory)
    return record


def _series(directory, nonce):
    info = directory.stat()
    raw = json.dumps([str(directory), info.st_dev, info.st_ino, nonce]).encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _head(directory, series):
    paths = list(directory.glob("*.json"))
    r._check(paths, "WITNESS_MISSING")
    last = prev = None
    transitions = {None: {"pending"}, "pending": {"ready"}, "ready": {"pending", "consumed"}, "consumed": set()}
    for seq in range(1, len(paths) + 1):
        path = r._path(directory / f"{seq}.json")
        record = json.loads(path.read_bytes())
        r._check(
            record["series"] == series
            and record["seq"] == seq
            and record["previous"] == prev
            and record["state"] in transitions[last],
            "WITNESS_INVALID",
        )
        r._check(_series(directory, record["nonce"]) == series, "WITNESS_LOCATION_CHANGED")
        last = record["state"]
        prev = r._sha(path)
    tip = json.loads(r._path(directory / "HEAD").read_bytes())
    r._check(tip == dict(seq=len(paths), sha256=prev), "WITNESS_INVALID")
    r._check(last != "consumed", "ALREADY_RESTORED")
    return record


def _source(record):
    path = r._path(record["source"])
    info = path.stat()
    r._check([info.st_dev, info.st_ino] == record["file"] and info.st_nlink == 1, "SOURCE_CHANGED")
    with r._readonly(path) as db:
        actual = dict(
            db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'strata_guard_*'")
        )
        r._check(actual == dict(definitions(record["series"])), "FENCE_MISSING")
    return path


def _name(record):
    return f"{record['series']}-{record['seq']}.db"


def _validate_schema(db):
    allowed = {
        "schema_meta",
        "memories",
        "memories_fts",
        "memories_fts_data",
        "memories_fts_idx",
        "memories_fts_docsize",
        "memories_fts_config",
        "audit_log",
        "trajectory",
        "sqlite_sequence",
        "project_identity",
        "memory_annotations",
        "memory_tombstones",
        "idempotency_ledger",
    }
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    r._check(tables <= allowed, "UNEXPECTED_TABLE")


def _seal(directory, archive, record):
    path = _source(record)
    final = archive / _name(record)
    temp = archive / ("stage-" + secrets.token_hex(16))
    # Never attest to an older snapshot if a caller leaked an open writer.
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.35)) as fence:
        fence.execute("BEGIN IMMEDIATE")
        with closing(r._snapshot(path)) as snap:
            _validate_schema(snap)
            r._validate(snap, record["identity"])
            for name, _ in definitions(record["series"]):
                snap.execute(f"DROP TRIGGER {name}")
            snap.commit()
            r._copy_snapshot(snap, temp)
    _sync(temp)
    digest = r._sha(temp)
    os.replace(temp, final)
    _sync(archive)
    _publish(directory, record, "ready", digest=digest, snapshot=final.name)
    return dict(status="ready", series=record["series"], generation=record["seq"], sha256=digest)


@r._safe
def enroll(*, registry_path, binding_id, witness, archive, maintenance_confirmed=False):
    r._check(maintenance_confirmed is True, "MAINTENANCE_REQUIRED")
    registry = r._path(registry_path)
    ProjectAccessRegistry.open_existing(registry)
    binding = r._binding(registry, binding_id)
    source = r._source(binding)
    protected = [registry, Path(binding["palace"])]
    directory = r._destination(witness, protected)
    archive = r._destination(archive, [*protected, directory])
    nonce = secrets.token_hex(32)
    info = source.stat()
    r._check(info.st_nlink == 1, "SOURCE_CHANGED")
    with closing(r._snapshot(source)) as snapshot:
        _validate_schema(snapshot)
        r._validate(snapshot, binding)
    for folder in (directory, archive):
        folder.mkdir(mode=0o700)
        _sync(folder.parent)
    with _lock(directory):
        series = _series(directory, nonce)
        record = _publish(
            directory,
            dict(
                series=series,
                nonce=nonce,
                seq=0,
                previous=None,
                identity=r._identity(binding),
                archive=str(archive),
                source=str(source),
                file=[info.st_dev, info.st_ino],
            ),
            "pending",
        )
        with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for _, sql in definitions(series):
                db.execute(sql)
        return _seal(directory, archive, record)


@contextmanager
def _batch(directory, archive, head, path):
    record = _publish(directory, head, "pending")
    try:
        with permit(path, head["series"]):
            yield
    finally:
        _seal(directory, archive, record)


@dataclass(frozen=True)
class RecoveryWriter:
    """Operator-owned single-project policy. Never construct from a model request."""

    witness: Path
    archive: Path
    series: str

    @contextmanager
    def _ready(self, *, wait=False):
        directory, archive = map(_private, (self.witness, self.archive))
        with _lock(directory, wait=wait):
            head = _head(directory, self.series)
            r._check(head["state"] == "ready", "RECOVERY_PENDING")
            path = _source(head)
            r._check(str(archive) == head["archive"], "ARCHIVE_CHANGED")
            yield directory, archive, head, path

    @staticmethod
    def _check_target(head, path, binding, expected):
        r._check(head["identity"] == r._identity(binding) and path == expected, "IDENTITY_MISMATCH")

    def check(self, binding, expected):
        with self._ready(wait=True) as (_, _, head, path):
            self._check_target(head, path, binding, expected)

    @contextmanager
    def protect(self, binding, store, *, key=None, forget=None):
        r._check((key is None) != (forget is None))
        with self._ready(wait=True) as (directory, archive, head, path):
            self._check_target(head, path, binding, store.db_path)
            prior = (
                project_state.lookup_request(store, binding["binding_id"], key)
                if key is not None
                else project_state.tombstone(store, forget, binding)
            )
            if prior is not None:
                # Replays must still pass the normal payload/retirement checks.
                # Do not lend a write permit or republish the full database.
                image = r._path(archive / head["snapshot"])
                r._check(r._sha(image) == head["digest"], "BACKUP_HASH_MISMATCH")
                yield
            else:
                with _batch(directory, archive, head, path):
                    yield


@contextmanager
def protected_write(witness, archive, series):
    """Wrap a complete host operation, never a borrowed transaction. No nested writers."""
    with RecoveryWriter(witness, archive, series)._ready() as args:
        with _batch(*args):
            yield


@r._safe
def repair(*, witness, archive, series, maintenance_confirmed=False):
    r._check(maintenance_confirmed is True, "MAINTENANCE_REQUIRED")
    directory, archive = map(_private, (witness, archive))
    with _lock(directory):
        head = _head(directory, series)
        r._check(head["state"] == "pending" and str(archive) == head["archive"], "REPAIR_DENIED")
        return _seal(directory, archive, head)


@r._safe
def restore_loss(*, witness, archive, series, destination, maintenance_confirmed=False):
    r._check(maintenance_confirmed is True, "MAINTENANCE_REQUIRED")
    directory, archive = map(_private, (witness, archive))
    destination = r._destination(destination, [directory, archive])
    with _lock(directory):
        head = _head(directory, series)
        r._check(head["state"] == "ready", "RECOVERY_PENDING")
        identity = head["identity"]
        r._check(head["snapshot"] == _name(dict(head, seq=head["seq"] - 1)), "WITNESS_INVALID")
        snapshot = r._path(archive / head["snapshot"])
        with r._owned_directory(destination):
            palace = destination / "palace"
            truth = palace / "truth" / "strata.db"
            truth.parent.mkdir(parents=True, mode=0o700)
            with snapshot.open("rb") as src, truth.open("xb") as out:
                shutil.copyfileobj(src, out)
            truth.chmod(0o600)
            # Never open archive-controlled SQLite bytes until the pinned digest matches.
            r._check(r._sha(truth) == head["digest"], "BACKUP_HASH_MISMATCH")
            with closing(sqlite3.connect(truth)) as db:
                db.row_factory = sqlite3.Row
                r._validate(db, identity)
                db.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                db.commit()
                r._validate(db, identity)
                count = db.execute("SELECT count(*) FROM memories").fetchone()[0]
                deleted = db.execute("SELECT count(*) FROM memory_tombstones").fetchone()[0]
            access = destination / "access.db"
            access.touch(mode=0o600, exist_ok=False)
            registry = ProjectAccessRegistry(access)
            registry.register(**identity, palace=palace, allowed_ops=[], expires_at=time.time() + 3600)
            with registry._conn() as db:
                r._check(not db.execute("SELECT 1 FROM credentials").fetchone())
                r._check([json.loads(x[0]) for x in db.execute("SELECT allowed_ops FROM bindings")] == [[]])
            report = dict(
                status="restored_disabled",
                generation=head["seq"] - 1,
                restored_memories=count,
                tombstones=deleted,
                credentials=0,
                allowed_operations=0,
                vector_index="not_restored",
            )
            r._write_json(destination / "report.json", report)
            for item in (
                truth,
                truth.parent,
                palace,
                access,
                destination / "report.json",
                destination,
                destination.parent,
            ):
                _sync(item)
        # A failed final fsync must not delete the only completed disabled instance.
        _publish(directory, head, "consumed")
        return report


@r._safe
def preflight_loss(*, witness, archive, series, minimum_generation=1):
    """Offline read-only check of the latest sealed image after source loss.

    Authorizes nothing: the result is a count report only. The main database and
    the credential registry are never opened, and the witness is never consumed.
    """
    r._check(isinstance(series, str) and re.fullmatch(r"[0-9a-f]{32}", series) is not None)
    r._check(type(minimum_generation) is int and 0 < minimum_generation <= 2**63 - 1)
    directory, archive = map(_private, (witness, archive))
    r._check(
        directory != archive and directory not in archive.parents and archive not in directory.parents,
        "PATHS_INTERSECT",
    )
    with _lock(directory):
        head = _head(directory, series)
        r._check(head["state"] == "ready", "RECOVERY_PENDING")
        r._check(str(archive) == head["archive"], "ARCHIVE_CHANGED")
        generation = head["seq"] - 1
        r._check(type(generation) is int and generation > 0, "WITNESS_INVALID")
        r._check(head["snapshot"] == _name(dict(head, seq=generation)), "WITNESS_INVALID")
        r._check(generation >= minimum_generation, "STALE_GENERATION")
        # Resolved at call time: without the sealed-image inspector there is no fallback.
        inspect = getattr(r, "inspect_sealed_image", None)
        r._check(callable(inspect), "PREFLIGHT_UNAVAILABLE")
        counts = inspect(path=archive / head["snapshot"], expected_sha256=head["digest"], identity=head["identity"])
        r._check(
            type(counts) is dict and set(counts) == {"memories", "tombstones", "deleted_requests"},
            "PREFLIGHT_INVALID",
        )
        r._check(all(type(counts[key]) is int and counts[key] >= 0 for key in counts), "PREFLIGHT_INVALID")
        # The inspected image must still be the pinned tip when this lock is released.
        r._check(_head(directory, series) == head, "WITNESS_CHANGED")
    return dict(
        status="verified_disabled",
        generation=generation,
        memories=counts["memories"],
        tombstones=counts["tombstones"],
        deleted_requests=counts["deleted_requests"],
        can_activate=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    operations = {"enroll": enroll, "repair": repair, "restore": restore_loss, "preflight": preflight_loss}
    for name in operations:
        cmd = actions.add_parser(name, allow_abbrev=False)
        if name != "preflight":
            cmd.add_argument("--maintenance-confirmed", action="store_true", required=True)
        for field in ("archive", "witness"):
            cmd.add_argument("--" + field, type=Path, required=True)
        if name == "enroll":
            cmd.add_argument("--registry-path", required=True, type=Path)
            cmd.add_argument("--binding-id", required=True)
        else:
            cmd.add_argument("--series", required=True)
        if name == "restore":
            cmd.add_argument("--destination", type=Path, required=True)
        if name == "preflight":
            cmd.add_argument("--minimum-generation", type=int, default=1)
    params = vars(parser.parse_args())
    operation = operations[params.pop("action")]
    try:
        print(json.dumps(operation(**params)))
    except r.RecoveryError as exc:
        print(json.dumps(dict(status="error", code=exc.code)))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
