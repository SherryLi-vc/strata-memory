"""Controller-only launch guard for locally tracked recovery sessions.

A reservation precedes launch. Failure to observe an exit is *never* permission
to try again. Only the trusted launcher may attest termination.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path

from .host_bridge import _Bridge
from .host_checkpoint import _hash
from .host_grant import _control, _directory_lock
from .host_pack import _collect, _revalidate, _variants
from .host_restore import events
from .host_session import _arguments, _confirmed, _measured
from .host_sync import matches, subscriber_key
from .host_transfer import transfer


def _event(path, previous):
    if type(previous) is not str:
        raise ValueError
    _control(path.parent, previous)
    bridge = _Bridge(path)
    c = bridge.c
    if c["role"] != "continue" or c.get("track") is not True:
        raise ValueError
    # All clients and all grants of the same logical event share this key.
    name = "launch-" + _hash(["launch-v1", bridge.scope, c["event"]])
    return bridge, name, _hash([name, path.name, previous, bridge.pin])


@contextmanager
def _records(path, previous, *, shared=False):
    # Keep the original grant lock across the lookup and receipt IO.
    with _directory_lock(path.parent, shared=shared):
        bridge, name, binding = _event(path, previous)
        fd = os.open(events(path.parent, bridge.c), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield fd, bridge, name, binding
        finally:
            os.close(fd)


def _load(fd, name):
    try:
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(f, "rb") as stream:
        info = os.fstat(f)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or not 0 < info.st_size <= 1024
        ):
            raise ValueError
        data = stream.read(1025)
    row, checksum = json.loads(data)
    if len(data) != info.st_size or type(row) is not list or _hash([name, row]) != checksum:
        raise ValueError
    return row


def _write(fd, name, row):
    blob = json.dumps([row, _hash([name, row])], separators=(",", ":")).encode()
    f = os.open(name, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(f, "wb") as out:
        out.write(blob)
        out.flush()
        os.fsync(f)
    os.fsync(fd)


def _read(fd, name, binding):
    claim = _load(fd, name + ".claim")
    end = _load(fd, name + ".exit")
    if claim is not None:
        if len(claim) not in (2, 4) or not all(re.fullmatch("[0-9a-f]{64}", v) for v in claim[2:]):
            raise ValueError
        bound, attempt = claim[:2]
        if bound != binding or not re.fullmatch("[0-9a-f]{32}", attempt):
            raise ValueError
    if end is not None:
        link, code = end
        if (
            claim is None
            or link != _hash(claim)
            or (code != "not_launched" and (type(code) is not int or not -255 <= code <= 255))
        ):
            raise ValueError
    return claim, end


def _inspect(path, previous):
    with _records(path, previous, shared=True) as (fd, bridge, name, binding):
        claim, end = _read(fd, name, binding)
        if claim is None:
            return {"state": "not_started"}, None
        if end is None:
            return {"state": "in_doubt", "attempt": claim[1]}, None
        if end[1] == 0:
            try:
                confirmed = _confirmed(bridge)
                if len(claim) == 4:
                    with closing(bridge._open(read_only=True)) as db:
                        if not matches(db, bridge, *claim[2:]):
                            raise ValueError
                return confirmed
            except Exception:
                # An exit code alone cannot establish durable work.
                pass
        return {"state": "review_required"}, None


def status(config, previous):
    """Reconstruct the event state from the current grant, journal and launch record."""
    try:
        return _inspect(Path(config).absolute(), previous)[0]
    except Exception:
        return {"state": "unavailable"}


def record_exit(config, previous, *, attempt, result):
    """Called only with the original runner's actual terminal observation."""
    try:
        path = Path(config).absolute()
        if (
            type(result) is not subprocess.CompletedProcess
            or type(result.returncode) is not int
            or not -255 <= result.returncode <= 255
            or type(attempt) is not str
        ):
            raise ValueError
        with _records(path, previous) as (fd, bridge, name, binding):
            claim, end = _read(fd, name, binding)
            if not claim or claim[1] != attempt:
                raise ValueError
            expected = [_hash(claim), result.returncode]
            if end is None:
                _write(fd, name + ".exit", expected)
                if len(claim) == 4 and result.returncode == 0 and bridge.c.get("protect_restore"):
                    # Optional evidence only at the actual terminal observation.
                    # Never reconstruct a missing seal by replaying record_exit.
                    try:
                        _seal_save(fd, bridge, name, claim, expected)
                    except Exception:
                        # Plain status/save still use live verification. Crossing
                        # commits requires a complete, independently readable seal.
                        pass
            elif end != expected:
                raise ValueError
        return status(path, previous)
    except Exception:
        return {"state": "unavailable"}


def run_once(
    config,
    previous,
    *,
    client,
    purpose,
    total,
    reserved,
    count,
    allow,
    launch,
    subscriber=None,
    review_sha256=None,
    instruction_digest=None,
):
    """Invoke one synchronous, host-owned client. No automatic fallback or retry.

    ``allow`` is a repeatable live permission check, not an approval receipt.
    """
    return _run(
        config,
        previous,
        client,
        purpose,
        total,
        reserved,
        count,
        allow,
        launch,
        None,
        subscriber,
        review_sha256,
        instruction_digest,
    )


def _stamp(bridge, prefix):
    from .host_observations import _results

    snapshot = tuple(json.loads(prefix[-1][3])[0])
    return _results(bridge, prefix, snapshot)[-1] if "actions" in bridge.c else None


def _origin(bridge, claim, prefix):
    """Bind the immutable part of the launched tree, never a subscriber receipt."""
    stamp = _stamp(bridge, prefix)
    anchor, work = bridge.observed
    locked = sorted((k, v) for k, v in work.items() if k not in bridge.editable)
    return [_hash([claim, prefix, anchor, locked, stamp])]


def _saved_seal(bridge, claim, end, origin, rows, saved_pin):
    # Reproduce the original _confirmed binding using the historical prefix,
    # never the new index or a later reconciled event.
    binding = _hash([bridge.path.name, bridge.pin, rows, saved_pin])
    return ["saved-v1", _hash([claim, end, origin, binding, _stamp(bridge, rows[:-1])])]


def _seal_save(fd, bridge, name, claim, end):
    from .host_index import load_index

    _, binding = _confirmed(bridge)
    origin = _load(fd, name + ".origin")
    with closing(bridge._open(read_only=True)) as db:
        stream = _hash(bridge.scope)
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (stream,)
        ).fetchall()
        if len(rows) != bridge.c["upper"] + 1 or json.loads(rows[-1][3])[2] != "reported":
            return
        if not matches(db, bridge, *claim[2:]) or origin != _origin(bridge, claim, rows[:-1]):
            return
        pin, _ = load_index(db, stream, len(rows), bridge.c["catalog"], tuple(bridge.c["paths"]))
        if binding != _hash([bridge.path.name, bridge.pin, rows, pin]):
            return
        seal = _saved_seal(bridge, claim, end, origin, rows, pin)
    if _confirmed(bridge)[1] == binding and origin == _origin(bridge, claim, rows[:-1]):
        _write(fd, name + ".saved", seal)


def _pin_origin(path, previous, reservation):
    from .host_checkpoint import _Journal

    with _records(path, previous) as (fd, bridge, name, binding), closing(bridge._open(read_only=True)) as db:
        if _read(fd, name, binding) != (reservation, None):
            raise ValueError
        rows = _Journal(db, bridge.scope)._rows()
        if len(rows) != bridge.c["upper"] or bridge._current() != tuple(json.loads(rows[-1][3])[0]):
            raise ValueError
        _write(fd, name + ".origin", _origin(bridge, reservation, rows))


def _run(
    config,
    previous,
    client,
    purpose,
    total,
    reserved,
    count,
    allow,
    launch,
    expected,
    subscriber,
    review_sha256=None,
    instruction_digest=None,
):
    try:
        path = Path(config).absolute()
        observed = status(path, previous)
        if observed["state"] != "not_started":
            return observed
        if (
            type(client) is not str
            or client not in ("claude", "codex")
            or type(purpose) is not str
            or purpose not in ("resume", "debug", "handoff", "review")
            or not callable(launch)
        ):
            raise ValueError
        key = subscriber_key(subscriber)
        args, tools, payload, _, digest = _selection(
            path, previous, client, purpose, total, reserved, count, key, expected
        )
        if instruction_digest is not None:
            if review_sha256 is None:
                raise ValueError
            digest = _guided(digest, instruction_digest)
        if review_sha256 is not None and (type(review_sha256) is not str or review_sha256 != digest):
            raise ValueError
        argv = tuple(_arguments(client, args, tools))
        if allow() is not True:
            raise ValueError
        # No callback or nested host read while holding the exclusive lock.
        with _records(path, previous) as (fd, bridge, name, binding):
            claim, _ = _read(fd, name, binding)
            if claim is None:
                # A controller may have reconciled this unstarted grant during preview.
                # Never reserve a stale launch after its checkpoint was consumed.
                from .host_checkpoint import _Journal

                with closing(bridge._open(read_only=True)) as db:
                    if len(_Journal(db, bridge.scope)._rows()) != bridge.c["upper"]:
                        raise ValueError
                attempt = secrets.token_hex(16)
                reservation = [binding, attempt]
                if key is not None:
                    reservation.extend([key, hashlib.sha256(payload).hexdigest()])
                _write(fd, name + ".claim", reservation)
        if claim is not None:
            return status(path, previous)
        # The server also rechecks this exact selected payload upon delivery.
        # The winner must still hold live permission after reservation. Recheck
        # outside controller locks and before collecting the launch payload.
        try:
            if allow() is not True:
                raise ValueError
            report = _collect(bridge, purpose, key)
            if payload not in _variants(bridge, purpose, report):
                raise ValueError
            _revalidate(bridge, purpose, report)
            if key is not None and bridge.c.get("protect_restore"):
                _pin_origin(path, previous, reservation)
        except Exception:
            # The launch callback has not run. Record that fact, not an invented exit.
            with _records(path, previous) as (fd, _, name, binding):
                saved, end = _read(fd, name, binding)
                if saved != reservation or end is not None:
                    raise ValueError from None
                _write(fd, name + ".exit", [_hash(saved), "not_launched"])
            return status(path, previous)
    except Exception:
        return {"state": "unavailable"}
    try:
        result = launch(client, argv, attempt)
    except Exception:
        return status(path, previous)
    if type(result) is not subprocess.CompletedProcess:
        return status(path, previous)
    return record_exit(path, previous, attempt=attempt, result=result)


def advance(config, previous, *, authorize):
    """Rotate only from a confirmed terminal event; authorize performs independent review."""
    try:
        path = Path(config).absolute()
        receipt, binding = _inspect(path, previous)
        if receipt["state"] != "recorded" or binding is None:
            raise ValueError
        return transfer(path, previous, terminal=True, authorize=authorize, _required_binding=binding)
    except Exception:
        raise ValueError("TRANSFER_UNAVAILABLE") from None


def _reserve_check(path, previous, action):
    from .host_observations import _access, _Attempt

    # _access holds the same controller lock as launch, plus a write transaction.
    with _access(path, action) as (bridge, db, version):
        _, name, binding = _event(path, previous)
        fd = os.open(events(path.parent, bridge.c), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _read(fd, name, binding)[0] is not None:
                raise ValueError
        finally:
            os.close(fd)
        key = _hash(action)
        latest = db.execute(
            "SELECT code FROM trials_v1 WHERE version=? AND action=? ORDER BY seq DESC LIMIT 1",
            (version, key),
        ).fetchone()
        if latest:
            code = latest[0]
            if code is None:
                return None, None
            if type(code) is not int or not 0 <= code <= 255:
                raise ValueError
            return None, code
        event = _hash(["preflight-v1", bridge.scope, version, key])
        db.execute("INSERT INTO trials_v1(event,version,action,pin) VALUES(?,?,?,?)", (event, version, key, bridge.pin))
        return _Attempt(path, bridge.pin, event, action, version), None


def _selection(path, previous, client, purpose, total, reserved, count, key, expected):
    args, tools, payload, remaining = _measured(path, purpose, total, reserved, count, key)
    if expected is not None and json.loads(payload)["blocks"]["observations"]["tests"] != expected:
        raise ValueError
    # Local content commitment only. The live grant and launch approval remain mandatory.
    digest = _hash(
        ["handoff-review-v1", previous, client, key, purpose, total, reserved, hashlib.sha256(payload).hexdigest()]
    )
    return args, tools, payload, remaining, digest


def _guided(digest, instruction_digest):
    # Domain separation prevents a reviewed packet from approving arbitrary task text.
    if type(instruction_digest) is not str or not re.fullmatch("[0-9a-f]{64}", instruction_digest):
        raise ValueError
    return _hash(["handoff-guided-v1", digest, instruction_digest])


def preview(config, previous, *, client, total, reserved, count, checks=None, permit=None, instruction_digest=None):
    """Personal operator view. Never reserve a launch or advance a subscriber."""
    try:
        path = Path(config).absolute()
        observed = status(path, previous)
        if observed["state"] != "not_started":
            return observed
        key = subscriber_key(client)
        if (
            client not in ("claude", "codex")
            or type(total) is not int
            or type(reserved) is not int
            or not 0 <= reserved < total < 2**63
            or not callable(count)
        ):
            raise ValueError
        expected = None
        if checks is not None:
            expected = _observe(path, previous, checks, permit)
            if expected is None:
                return {"state": "checks_pending"}
        elif _Bridge(path).c.get("actions"):
            raise ValueError
        _, _, payload, remaining, digest = _selection(
            path, previous, client, "handoff", total, reserved, count, key, expected
        )
        if status(path, previous)["state"] != "not_started":
            raise ValueError
        return dict(
            state="inspected",
            packet=json.loads(payload),
            review_sha256=digest if instruction_digest is None else _guided(digest, instruction_digest),
            used=total - reserved - remaining,
            remaining=remaining,
        )
    except Exception:
        return {"state": "unavailable"}


def _observe(path, previous, checks, permit):
    from .host_observations import _access, finish

    def revalidate(action, attempt, bridge, db, version):
        # The reservation, grant, tree version and launch event must still be
        # exactly ours. This runs inside _access, never across host callbacks.
        current, name, binding = _event(path, previous)
        if (
            action != attempt.action
            or bridge.pin != attempt.pin
            or current.pin != attempt.pin
            or version != attempt.version
        ):
            raise ValueError
        fd = os.open(events(path.parent, current.c), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _read(fd, name, binding)[0] is not None:
                raise ValueError
        finally:
            os.close(fd)
        row = db.execute(
            "SELECT code FROM trials_v1 WHERE event=? AND version=? AND action=? AND pin=?",
            (attempt.event, attempt.version, _hash(action), attempt.pin),
        ).fetchone()
        if row != (None,):
            raise ValueError

    actions = _Bridge(path).c["actions"]
    if (
        not actions
        or type(checks) is not dict
        or any(type(k) is not str for k in checks)
        or set(checks) != set(actions)
        or not all(callable(v) for v in checks.values())
    ):
        raise ValueError
    runners = checks.copy()
    expected = {}
    for action in actions:
        if permit(action) is not True:
            raise ValueError
        attempt, code = _reserve_check(path, previous, action)
        if attempt is not None:
            try:
                # Reservation is not permission: repeat the live check after
                # reserving, but before the final controller revalidation.
                if permit(action) is not True:
                    raise ValueError
            except Exception:
                # A denied, non-boolean or failed callback cancels only this
                # exact uncompleted reservation. Any drift leaves it pending.
                with _access(path, action, attempt.pin) as (bridge, db, version):
                    revalidate(action, attempt, bridge, db, version)
                    deleted = db.execute(
                        """DELETE FROM trials_v1
                           WHERE event=? AND version=? AND action=? AND pin=? AND code IS NULL""",
                        (attempt.event, attempt.version, _hash(action), attempt.pin),
                    )
                    if deleted.rowcount != 1:
                        raise ValueError
                raise
            with _access(path, action, attempt.pin) as (bridge, db, version):
                revalidate(action, attempt, bridge, db, version)
            # No controller lock across host code. On ambiguous completion
            # keep the pending record and never infer death from a timeout.
            result = runners[action]()
            finish(attempt, result)
            code = result.returncode
        if code is None:
            return None
        expected[action] = "failed" if code else "passed"
    return expected


def run_checked(
    config,
    previous,
    *,
    checks,
    permit,
    client,
    purpose,
    total,
    reserved,
    count,
    allow,
    launch,
    subscriber=None,
    review_sha256=None,
    instruction_digest=None,
):
    """Observe controller-registered checks on the saved tree before launching a successor.

    A failing test is useful evidence for a repair. An unknown exit is not.
    permit and allow are independent, live host permissions. No command comes from the model.
    """

    try:
        path = Path(config).absolute()
        observed = status(path, previous)
        if observed["state"] != "not_started":
            return observed
        if (
            type(client) is not str
            or client not in ("claude", "codex")
            or type(purpose) is not str
            or purpose not in ("resume", "debug", "handoff", "review")
            or type(total) is not int
            or type(reserved) is not int
            or not 0 <= reserved < total < 2**63
            or not all(callable(fn) for fn in (count, permit, allow, launch))
        ):
            raise ValueError
        subscriber_key(subscriber)
        expected = _observe(path, previous, checks, permit)
        if expected is None:
            return {"state": "checks_pending"}
    except Exception:
        return {"state": "unavailable"}
    return _run(
        path,
        previous,
        client,
        purpose,
        total,
        reserved,
        count,
        allow,
        launch,
        expected,
        subscriber,
        review_sha256,
        instruction_digest,
    )
