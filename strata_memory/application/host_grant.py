"""Local trusted coordinator only. Never register grant functions with MCP."""

import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from strata_memory.algorithms.recovery_inputs import resume_cursor

from . import host_restore
from .host_checkpoint import _git_snapshot, _hash, _id, _Journal


@contextmanager
def _directory_lock(directory, *, shared=False):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("INVALID_DIRECTORY")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _control(directory, previous):
    path = directory / "control.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        # An inspect-only directory can have retired grants without any journal.
        remnants = any(
            entry.name.endswith(".sqlite") or (entry.suffix == ".json" and len(entry.stem) == 32)
            for entry in directory.iterdir()
        )
        if previous is None and not remnants:
            return {}
        raise ValueError("STALE_CONTROL") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 65536:
        raise ValueError("INVALID_CONTROL")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != previous:
        raise ValueError("STALE_CONTROL")
    control = json.loads(data)
    host_restore.check(directory, data, control)
    return control


def _publish(directory, fd, data, *, activate=False):
    blob = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    if len(blob) > 65536:
        raise ValueError("INVALID_CONTROL")
    path = directory / (secrets.token_hex(16) + ".json")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(blob)
        out.flush()
        os.fsync(out.fileno())
    if activate:
        if data.get("protect_restore") is True:
            host_restore.advance(directory, blob)
        os.replace(path, directory / "control.json")
    os.fsync(fd)
    return path, hashlib.sha256(blob).hexdigest()


def _retired(prior, previous):
    history = prior.get("history", {})
    return dict(
        enabled=False,
        **({"protect_restore": True} if prior.get("protect_restore") else {}),
        **({"event_store": prior["event_store"]} if "event_store" in prior else {}),
        previous=previous,
        epoch=prior["epoch"],
        scope=prior["scope"],
        policy=prior["policy"],
        deletion=prior["deletion"],
        history=dict(
            epochs=[*history.get("epochs", []), _hash(prior["epoch"])],
            removed=history.get("removed", {}),
            **({"git_sources": history["git_sources"]} if "git_sources" in history else {}),
            **({"limit": history["limit"]} if "limit" in history else {}),
        ),
    )


def _history_pin(history):
    return _hash(json.dumps(history, sort_keys=True, separators=(",", ":")))


def _successors(removed):
    from strata_memory.algorithms.recovery_inputs import corrected_refs

    # Only replacement edges consume the bounded projection. Ordinary
    # withdrawals still dominate, including a later removal of the tail.
    if any(type(v) is not list or len(v) not in (3, 5) for v in removed.values()):
        raise ValueError("INVALID_HISTORY")
    edges = tuple((key, row[3]) for key, row in removed.items() if len(row) == 5)
    known = frozenset(ref for pair in edges for ref in pair)
    live = corrected_refs(known, edges, known.intersection(removed))
    pins = {row[3]: row[4] for row in removed.values() if len(row) == 5}
    return {key: pins[key] for key in live}


def _row_pin(group, row):
    return _hash([group, json.dumps(row, sort_keys=True, separators=(",", ":"))])


def _filtered_catalog(catalog, history):
    # Copy only approved input data, never mutate a caller-owned catalog.
    result = json.loads(json.dumps(catalog))
    removed = history.get("removed", {})
    if removed:
        successors = _successors(removed)
        for key in ("facts", "decisions"):
            if key in result:
                visible = []
                for row in result[key]:
                    ref = _hash([row["module"], row["ref"]])
                    if ref in removed:
                        continue
                    status = row.get("status" if key == "facts" else "kind")
                    if ref in successors and status != "withdrawn" and _row_pin(key, row) != successors[ref]:
                        raise ValueError("SUCCESSOR_MISMATCH")
                    visible.append(row)
                result[key] = visible
    return result


def revoke_session(directory, previous):
    directory = Path(directory).absolute()
    with _directory_lock(directory) as fd:
        prior = _control(directory, previous)
        if prior.get("enabled") is not True:
            raise ValueError("STALE_CONTROL")
        marker = _retired(prior, previous)
        return _publish(directory, fd, marker, activate=True)[1]


def _limit(root, paths):
    return _hash(["restricted-root-v1", root, sorted(paths)])


def restrict_session(directory, previous, *, keep, policy, deletion):
    """Revoke first. A malformed replacement must never leave the old reader live."""
    directory = Path(directory).absolute()
    with _directory_lock(directory) as fd:
        prior = _control(directory, previous)
        if prior.get("enabled") is not True:
            raise ValueError("STALE_CONTROL")
        marker = _retired(prior, previous)
        if (
            type(keep) is tuple
            and all(map(_id, keep))
            and 0 < len(keep) == len(set(keep))
            and set(keep) < set(prior["paths"])
            and type(policy) is int
            and prior["policy"] < policy < 2**63
            and type(deletion) is int
            and prior["deletion"] <= deletion < 2**63
        ):
            marker.update(policy=policy, deletion=deletion, pending_scope=True)
            marker["history"]["limit"] = _limit(prior["root"], keep)
            if len(json.dumps(marker, separators=(",", ":")).encode()) <= 65536:
                return _publish(directory, fd, marker, activate=True)[1]
        # Even a full history must not prevent revocation. A terminal marker
        # cannot be used to issue another grant in this directory.
        marker = dict(enabled=False, locked=True, previous=previous, policy=prior["policy"], deletion=prior["deletion"])
        if prior.get("protect_restore"):
            marker["protect_restore"] = True
        return _publish(directory, fd, marker, activate=True)[1]


def issue_session(
    directory,
    *,
    root,
    scope,
    paths,
    revision,
    policy,
    deletion,
    epoch,
    observed_epoch,
    upper,
    role,
    event,
    editable,
    previous,
    catalog=None,
    environment=None,
    actions=(),
    track=False,
    diagnostics=(),
    recent_steps=None,
    compare_previous=False,
    compare_tests=(),
    protect_restore=False,
    _predecessor=None,
    _restart=None,
):
    """Rotate the sole live session. Caller supplies an authoritative external watermark."""
    directory = Path(directory).absolute()
    root = Path(root).resolve(strict=True)
    inspecting_index = role == "inspect" and track is True
    if (
        directory.resolve().is_relative_to(root)
        or type(scope) is not tuple
        or len(scope) != 5
        or not all(map(_id, scope))
        or not _id(epoch)
        or not _id(revision)
        or type(paths) is not tuple
        or type(editable) is not tuple
        or not all(_id(p) and p in paths for p in editable)
        or role not in ("write", "read", "continue", "inspect")
        or (role in ("read", "inspect") and editable)
        or (role == "inspect" and catalog is None)
        or type(protect_restore) is not bool
        or type(track) is not bool
        or (
            recent_steps is not None
            and (
                type(recent_steps) is not int
                or not 1 <= recent_steps <= 3
                or type(upper) is not int
                or upper < recent_steps + 2
                or role != "continue"
                or not track
                or _predecessor is None
            )
        )
        or type(compare_previous) is not bool
        or (compare_previous and (not track or role not in ("read", "continue") or type(upper) is not int or upper < 2))
        or (track and (type(catalog) is not dict or "baseline" in catalog))
        or (
            role == "write"
            and catalog is not None
            and (
                not track
                or not catalog.keys() <= {"module", "sources", "depends", "python_root", "python_graph", "git_sources"}
            )
        )
        or not _id(event)
        or resume_cursor(0, upper, epoch, observed_epoch)[0] != "bounded"
        or (inspecting_index and "transition" not in catalog)
        or (role == "write" or (role == "inspect" and not track)) != (upper == 0)
        or role == "continue"
        and upper == 10000
    ):
        raise ValueError("INVALID_SESSION")
    with _directory_lock(directory) as fd:
        prior = _control(directory, previous)
        if not prior:
            host_restore.initial(directory, protect_restore)
        elif protect_restore and not prior.get("protect_restore"):
            raise ValueError("NEW_DIRECTORY_REQUIRED")
        if prior.get("locked") or prior.get("pending_scope", False) != (_restart is not None):
            raise ValueError("RESTRICTED_SCOPE")
        if _restart is not None and (
            role != "continue" or upper != 1 or not track or prior.get("enabled") is not False
        ):
            raise ValueError("RESTRICTED_SCOPE")
        if prior and prior.get("scope") != list(scope):
            raise ValueError("SCOPE_CHANGED")
        if (
            prior
            and not prior.get("enabled")
            and (prior["epoch"] == epoch or (_restart is None and role not in ("write", "inspect")))
        ):
            raise ValueError("REVOKED")
        if prior and prior.get("enabled") and prior["epoch"] != epoch:
            raise ValueError("REVOKE_FIRST")

        history = prior.get("history", {})
        if "git_sources" in history and catalog is None:
            raise ValueError("SOURCE_DOWNGRADE")
        if "limit" in history and _limit(str(root), paths) != history["limit"]:
            raise ValueError("RESTRICTED_SCOPE")
        if _hash(epoch) in history.get("epochs", []):
            raise ValueError("REVOKED")
        for key, new in (("policy", policy), ("deletion", deletion)):
            old = prior.get(key)
            if type(new) is not int or not 0 < new < 2**63:
                raise ValueError("INVALID_WATERMARK")
            if old is not None and (new < old or (prior.get("enabled") and new != old)):
                raise ValueError("STALE_WATERMARK")

        def current():
            return _git_snapshot(root, paths, revision, policy, deletion)

        expected = current()
        if _restart is not None and expected != _restart[1]:
            raise ValueError("RECHECK")
        store = directory / "journal.sqlite"
        stream = (*scope[:4], json.dumps([scope[-1], epoch]))
        if catalog is not None:
            from .project_view import _catalog

            if "forward" in catalog and (
                not track or "transition" in catalog or role != "read" and not compare_previous
            ):
                raise ValueError("INVALID_FORWARD")
            if "transition" in catalog and role != "inspect":
                raise ValueError("INVALID_SESSION")
            if "action_requirements" in catalog:
                from .host_actions import validate

                validate(catalog["action_requirements"])
            if "action_order" in catalog:
                from .host_actions import validate_order

                validate_order(catalog)
            from .host_sources import bind

            if "git_sources" in catalog or "git_sources" in history:
                catalog = _filtered_catalog(catalog, {})
                history = bind(root, catalog, history, seed=role == "write")
            catalog = _filtered_catalog(catalog, history)
            _catalog(catalog, paths)
            if "hint_tests" in catalog:
                aliases = catalog["hint_tests"]
                if (
                    "action_requirements" not in catalog
                    or type(aliases) is not list
                    or not 1 <= len(aliases) <= 64
                    or role not in ("read", "continue")
                    or type(actions) is not tuple
                    or any(type(k) is not str or k not in actions for k in aliases)
                    or len(set(aliases)) != len(aliases)
                ):
                    raise ValueError("INVALID_HINTS")
            if "retest_order" in catalog:
                order = catalog["retest_order"]
                if (
                    not compare_previous
                    or "test_sources" not in catalog
                    or type(actions) is not tuple
                    or type(order) is not list
                    or not 1 <= len(order) <= 64
                    or any(type(alias) is not str or alias not in actions for alias in order)
                    or len(set(order)) != len(order)
                ):
                    raise ValueError("INVALID_RETEST_ORDER")
            if "test_sources" in catalog:
                from .project_view import _retest

                if role not in ("read", "continue"):
                    raise ValueError("INVALID_TEST_SOURCES")
                _retest(catalog, actions, {"state": "initial", "recheck": []})
        # Invalid observation settings must not consume a restart event.
        options = {}
        if type(compare_tests) is not tuple:
            raise ValueError("INVALID_TEST_HISTORY")
        if compare_tests:
            if (
                not compare_previous
                or type(actions) is not tuple
                or len(compare_tests) > 64
                or any(
                    type(a) is not str or a not in actions or not catalog.get("test_sources", {}).get(a)
                    for a in compare_tests
                )
                or len(set(compare_tests)) != len(compare_tests)
            ):
                raise ValueError("INVALID_TEST_HISTORY")
            options["compare_tests"] = compare_tests
        if type(diagnostics) is not tuple:
            raise ValueError("INVALID_DIAGNOSTICS")
        if catalog is not None and "compare_diagnostics" in catalog:
            prior_hints = catalog["compare_diagnostics"]
            if (
                type(prior_hints) is not list
                or not 1 <= len(prior_hints) <= 64
                or any(type(k) is not str or k not in compare_tests or k not in diagnostics for k in prior_hints)
                or len(set(prior_hints)) != len(prior_hints)
            ):
                raise ValueError("INVALID_TEST_HISTORY")
        if environment is not None or type(actions) is not tuple or actions or diagnostics:
            from .host_observations import _validate

            if role not in ("read", "continue"):
                raise ValueError("INVALID_SESSION")
            _validate(environment, actions)
            if diagnostics:
                if (
                    len(diagnostics) > len(actions)
                    or any(type(a) is not str or a not in actions for a in diagnostics)
                    or len(set(diagnostics)) != len(diagnostics)
                ):
                    raise ValueError("INVALID_DIAGNOSTICS")
                options["diagnostics"] = diagnostics
            options.update(environment=environment, actions=actions)
        background_pin = None
        if catalog is not None and "project_memory" in catalog:
            from .host_background import bind as bind_background

            # Validate before a restricted restart may append a new baseline.
            background_pin = bind_background(catalog["project_memory"], root, directory, scope)
            # Project CLI sessions pin the reader and backing files across editor rotations.
            expected_cli = f"project-cli-v1-{os.getuid()}-{background_pin}"
            if scope[-1].startswith("project-cli-v1-") and scope[-1] != expected_cli:
                raise ValueError("STALE_PROJECT_READER")
        if (role != "inspect" or inspecting_index) and os.path.lexists(store):
            info = store.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                raise ValueError("INVALID_STORE")
            if _restart is not None:
                from .host_restricted import _seed

                seed = dict(
                    root=str(root),
                    scope=scope,
                    paths=paths,
                    revision=revision,
                    policy=policy,
                    deletion=deletion,
                    epoch=epoch,
                    catalog=catalog,
                    track=True,
                )
                with closing(sqlite3.connect(store.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
                    _seed(db, stream, seed, expected, _restart[0], current)
            with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
                j = _Journal(db, stream)
                if role == "write":
                    if j._rows():
                        raise ValueError("STREAM_NOT_EMPTY")
                else:
                    resumed = j.resume(upper, current)
                    review = (role == "read" or inspecting_index) and catalog is not None and resumed.state == "stale"
                    if resumed.gaps or (resumed.state != "current" and not review):
                        raise ValueError("RECHECK")
                if track and role != "write":
                    from .host_index import load_index

                    index_pin, baseline = load_index(db, j.scope, upper, catalog, paths)
                    if compare_previous:
                        previous_pin, old_index = load_index(db, j.scope, upper - 1, catalog, paths)
                        if resumed.state != "current" or old_index["binding"] != baseline["binding"]:
                            raise ValueError("RECHECK")
                    if "forward" in catalog:
                        from .host_forward import prove
                        from .project_view import capture_baseline

                        if compare_previous:
                            prove(root, catalog, old_index, baseline)
                        else:
                            live = capture_baseline(
                                root=root,
                                scope=scope,
                                paths=paths,
                                revision=revision,
                                policy=policy,
                                deletion=deletion,
                                epoch=epoch,
                                catalog=catalog,
                            )
                            prove(root, catalog, baseline, live)
                    if inspecting_index:
                        from .host_transition import compare_scope, require_absent

                        # Prove the old binding before deactivating a valid session.
                        query = dict(
                            root=root,
                            role=role,
                            scope=scope,
                            epoch=epoch,
                            revision=revision,
                            policy=policy,
                            deletion=deletion,
                            catalog=dict(catalog, baseline=baseline),
                        )
                        _, _, absent, _ = compare_scope(query, *_catalog(catalog, paths))
                        require_absent(root, absent)
                if (
                    role not in ("read", "inspect")
                    and db.execute(
                        "SELECT 1 FROM host_events_v1 WHERE stream=? AND event=?", (j.scope, _hash(event))
                    ).fetchone()
                ):
                    raise ValueError("REUSED_EVENT")
        elif inspecting_index or role not in ("write", "inspect"):
            raise ValueError("MISSING_CHECKPOINT")
        grant = dict(
            root=str(root),
            paths=paths,
            scope=scope,
            epoch=epoch,
            revision=revision,
            enabled=True,
            policy=policy,
            deletion=deletion,
        )
        if protect_restore or prior.get("protect_restore"):
            grant["protect_restore"] = True
        if "event_store" in prior:
            host_restore.events(directory, prior)
            grant["event_store"] = prior["event_store"]
        elif not prior and protect_restore:
            grant["event_store"] = host_restore.create_events(directory)
        session = dict(grant, role=role, event=event, observed_epoch=observed_epoch, upper=upper, editable=editable)
        if catalog is not None:
            session["catalog"] = catalog
            if recent_steps is not None:
                session["recent_steps"] = recent_steps
            if background_pin is not None:
                session["background_pin"] = background_pin
        if track:
            session["track"] = True
            if role != "write":
                session["index_pin"] = index_pin
                if compare_previous:
                    session["previous_index_pin"] = previous_pin
        session.update(options)
        from .host_background import activation_guard, inherited_references

        floor = inherited_references(directory, prior)
        if floor:
            session["reference_floor"] = floor
            # Older readers must reject this authority rather than skip its veto.
            grant["floor_sha256"] = _hash(json.dumps(floor, sort_keys=True))
        # Do not revert to a raw checkpoint label after narrowing a grant.
        # Only retiring the whole stream makes old checkpoints unreachable.
        if catalog is not None and "decisions" in catalog:
            history = dict(history, decisions=True)
        elif history.get("decisions"):
            session["mask_decision"] = True
        if history:
            session["history_pin"] = _history_pin(history)
            grant["history"] = history
        # Never publish a grant whose revocation marker cannot fit.
        marker = _retired(grant, "0" * 64)
        if len(json.dumps(marker, separators=(",", ":")).encode()) > 65536:
            raise ValueError("HISTORY_FULL")
        path, pin = _publish(directory, fd, session)
        if current() != expected:
            raise ValueError("RECHECK")
        if _predecessor is not None:
            # Recheck after publication of the inert file but BEFORE activation.
            # No callback, process launch or lock reacquisition under this lock.
            from .host_bridge import _Bridge
            from .host_session import _confirmed

            old, binding, after_save = _predecessor
            _control(directory, previous)
            if _confirmed(_Bridge(old), after_save=after_save)[1] != binding:
                raise ValueError("RECHECK")
        grant["sessions"] = {path.name: pin}
        if floor:
            with activation_guard(floor, root, directory, scope):
                return path, _publish(directory, fd, grant, activate=True)[1]
        return path, _publish(directory, fd, grant, activate=True)[1]
