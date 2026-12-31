"""Local controller only. A reviewed interruption is never a model consumption receipt."""

import re
from contextlib import ExitStack, closing
from pathlib import Path

from ..application import host_supervisor as supervisor
from ..application.host_checkpoint import _hash, _Journal
from ..application.host_index import capture, previous_change
from ..application.host_session import _confirmed
from ..application.host_sync import matches

_STEP = "interrupted:inspect:unknown"


def _require(value):
    if not value:
        raise ValueError("REVIEW_UNAVAILABLE")


def reconcile(path, pin, *, approval=None):
    try:
        with supervisor._records(path, pin) as (fd, bridge, name, binding), ExitStack() as guards:
            claim, end = supervisor._read(fd, name, binding)
            _require(claim and len(claim) == 4 and end and type(end[1]) is int)
            proof = supervisor._load(fd, name + ".origin")
            c = bridge.c
            bridge._release(file_only=True)
            check = None
            if "background_pin" in c or "reference_floor" in c:
                from ..application.host_background import guard_references

                items = c["catalog"].get("project_memory", {}).get("items", {})
                required = tuple((k, v["sha256"]) for k, v in sorted(items.items()))
                _, check = guards.enter_context(guard_references(bridge, required))
            with closing(bridge._open(read_only=approval is None)) as db:
                return _review(db, bridge, claim, end, proof, check, approval)
    except Exception:
        raise ValueError("REVIEW_UNAVAILABLE") from None


def _review(db, bridge, claim, end, proof, check, approval):
    c = bridge.c
    upper = c["upper"]
    journal = _Journal(db, bridge.scope)
    rows = journal._rows()
    _require(len(rows) in (upper, upper + 1))
    prefix = rows[:upper]
    point = journal.resume(len(rows), bridge._current)
    snapshot = bridge._current()
    _require(not point.gaps and point.continuous == len(rows) and proof == supervisor._origin(bridge, claim, prefix))
    saved = False
    if len(rows) > upper:
        _confirmed(bridge)
        if point.report == "reported":
            # A nonzero exit after a fully recorded save is not a clean run.
            _require(end[1] != 0 and matches(db, bridge, *claim[2:]))
            saved = True
        else:
            _require(point.report == "reconciled" and point.step == _STEP)
    elif "previous_index_pin" in c:
        previous_change(db, journal.scope, c)
    index = capture(c, snapshot)
    before = c["catalog"]["baseline"]["marks"]
    after = index[1]["marks"]
    changed = sorted(k for k in after if after[k]["file"] != before[k]["file"])
    _require(all(c["catalog"]["sources"][k] in c["editable"] for k in changed))
    review = dict(
        state="exit_review",
        project=c["scope"][2],
        task=c["scope"][3],
        last_sequence=upper + int(saved),
        exit_code=end[1],
        interval="saved" if saved else "unknown",
        changed=changed,
        sha256={k: after[k]["sha"] for k in changed},
    )
    # Bind the original prefix even on retry after journal commit and before rotation.
    digest = _hash(["terminal-review-v1", proof, end, snapshot, review, rows[-1][2] if saved else None])

    def guard():
        bridge._release(file_only=True)
        _require(bridge._current() == snapshot)
        if check is not None:
            check()

    guard()
    _require(rows == journal._rows())
    if approval is None:
        return dict(review, review_sha256=digest), None
    _require(type(approval) is str and approval == digest)
    if not saved:

        def commit_guard():
            current = db.execute(
                "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (journal.scope,)
            ).fetchall()
            _require(len(current) == upper + 1 and current[:-1] == prefix)
            guard()

        journal.record(c["event"], upper + 1, snapshot, _STEP, "reconciled", index=index, guard=commit_guard)
    return _confirmed(bridge)


_POINT_CLIENTS = ("claude", "codex")
_POINT_KINDS = ("edit", "test_failed", "exit")
_POINT_STATES = ("current", "gap", "stale")
_POINT_LABELS = ("client", "step", "kind")
_POINT_FIELDS = ("state", "continuous", "gaps", "files", *_POINT_LABELS)
_POINT_UNAVAILABLE = dict(state="unavailable")
_STEP_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_EVENT_LABEL = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_PIN = re.compile(r"[0-9a-f]{64}")


def _point_require(value):
    if not value:
        raise ValueError("POINT_UNAVAILABLE")


def _point_step(step):
    return type(step) is str and _STEP_LABEL.fullmatch(step) is not None


def _point_ordinal(value):
    return type(value) is int and 1 <= value <= 10000


def _point_inputs(config, pin, spool, client):
    """Only exact primitives reach the late lookup; nothing is coerced."""
    _point_require((type(config) is str and config.strip() != "") or isinstance(config, Path))
    _point_require(type(pin) is str and _PIN.fullmatch(pin) is not None)
    _point_require(isinstance(spool, Path) and spool.is_absolute())
    _point_require(type(client) is str and client in _POINT_CLIENTS)


def checkpoint(config, pin, *, spool, client, event, sequence, step, kind):
    """Record one host-supplied point hint through the trusted checkpoint SDK.

    The host alone supplies the grant, pin, event and ordinal. The returned
    state is a storage receipt for this hint; it is never a test result, an
    exit verdict or permission to advance a stream.
    """
    try:
        _point_inputs(config, pin, spool, client)
        _point_require(type(event) is str and _EVENT_LABEL.fullmatch(event) is not None)
        _point_require(_point_ordinal(sequence))
        _point_require(_point_step(step))
        _point_require(type(kind) is str and kind in _POINT_KINDS)
        # Late lookup: POINT-LOG-32 lands separately and may be absent here.
        from ..application import host_checkpoint

        result = host_checkpoint.capture_point(
            config, pin, spool=spool, client=client, event=event, sequence=sequence, step=step, kind=kind
        )
        _point_require(type(result) is dict and set(result) == {"state", "sequence"})
        _point_require(result["state"] in ("new", "replay"))
        _point_require(type(result["sequence"]) is int and result["sequence"] == sequence)
        return dict(state=result["state"], sequence=sequence)
    except Exception:
        # Missing dependency, revoked grant or malformed receipt: no cause leaks.
        return dict(_POINT_UNAVAILABLE)


def _point_gaps(gaps, continuous, upper):
    """Inclusive, sorted, disjoint holes that begin right after the continuous prefix."""
    _point_require(
        type(gaps) is tuple
        and all(type(g) is tuple and len(g) == 2 and all(type(v) is int for v in g) for g in gaps)
        and all(1 <= start <= stop <= upper for start, stop in gaps)
    )
    if gaps:
        _point_require(gaps[0][0] == continuous + 1)
        # Adjacent holes would have merged; each later hole follows an observed point.
        _point_require(all(after[0] > before[1] + 1 for before, after in zip(gaps, gaps[1:])))
    return gaps


def _point_restart_result(result, recipient, upper):
    _point_require(type(result) is dict and set(result) == set(_POINT_FIELDS))
    state = result["state"]
    continuous = result["continuous"]
    _point_require(state in _POINT_STATES)
    _point_require(type(continuous) is int and 0 <= continuous <= upper)
    gaps = _point_gaps(result["gaps"], continuous, upper)
    files = result["files"]
    _point_require(type(files) is int and 1 <= files <= 200)
    recorded, step, kind = (result[name] for name in _POINT_LABELS)
    if state == "current":
        _point_require(gaps == () and continuous == upper)
        _point_require(type(recorded) is str and recorded in _POINT_CLIENTS)
        _point_require(_point_step(step))
        _point_require(type(kind) is str and kind in _POINT_KINDS)
        action = "inspect_failure" if kind == "test_failed" else "inspect_workspace"
    else:
        # Only an uninterrupted current snapshot may reveal any label.
        _point_require(recorded is None and step is None and kind is None)
        if state == "gap":
            _point_require(gaps)
            action = "locate_missing"
        else:
            _point_require(gaps == () and continuous == upper)
            action = "inspect_changes"
    return dict(
        zip(_POINT_FIELDS, (state, continuous, gaps, files, recorded, step, kind)),
        recipient=recipient,
        next_action=action,
    )


def restart(config, pin, *, spool, client, upper):
    """Read what the trusted checkpoint store still holds for this grant.

    Labels and gaps are host hints for the named recipient. A current hint
    never proves a successful exit or test, and nothing here restores bytes,
    confers permissions or moves the normal checkpoint.
    """
    try:
        _point_inputs(config, pin, spool, client)
        _point_require(_point_ordinal(upper))
        # Late lookup: POINT-LOG-32 lands separately and may be absent here.
        from ..application import host_checkpoint

        return _point_restart_result(
            host_checkpoint.recover_point(config, pin, spool=spool, upper=upper), client, upper
        )
    except Exception:
        # Missing dependency, revoked grant or malformed receipt: no cause leaks.
        return dict(_POINT_UNAVAILABLE)
