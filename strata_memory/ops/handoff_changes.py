"""Operator reconciliation for unlaunched grants or later edits after a clean durable save."""

import json
import re
from contextlib import ExitStack, closing

from ..application import host_forward
from ..application import host_supervisor as supervisor
from ..application.host_background import guard_references
from ..application.host_checkpoint import _hash, _id, _Journal
from ..application.host_index import capture, load_index
from ..application.host_session import _confirmed, _refresh_event
from ..application.host_sync import matches
from ..application.project_view import _catalog, _compare, _label
from .handoff import _require

_STEP = "workspace_changed:inspect:unknown"


def review(path, pin, approval=None, *, include_merges=False):
    with supervisor._records(path, pin) as (fd, bridge, name, binding), ExitStack() as stack:
        claim, end = supervisor._read(fd, name, binding)
        after_save = claim is not None
        if after_save:
            _require(len(claim) == 4 and end and end[1] == 0)
        c = bridge.c
        catalog = c["catalog"]
        upper = c["upper"] + int(after_save)
        event = _refresh_event(c) if after_save else c["event"]
        _require(0 < upper < 9999)
        bridge._release(file_only=True)
        check = None
        if "background_pin" in c or "reference_floor" in c:
            refs = tuple(
                (k, v["sha256"]) for k, v in sorted(catalog.get("project_memory", {}).get("items", {}).items())
            )
            _, check = stack.enter_context(guard_references(bridge, refs))
        with closing(bridge._open(read_only=approval is None)) as db:
            journal = _Journal(db, bridge.scope)
            rows = journal._rows()
            _require(len(rows) in (upper, upper + 1))
            point = journal.resume(len(rows), bridge._current)
            _require(not point.gaps and point.continuous == len(rows))
            if len(rows) > upper:
                # Only the exact host event after a failed grant rotation can be replayed.
                _require(point.state == "current" and point.report == "reconciled" and point.step == _STEP)
                _confirmed(bridge, after_save=after_save)
            prefix = rows[:upper]
            saved = tuple(json.loads(prefix[-1][3])[0])
            current = bridge._current()
            _require(current != saved and saved[1] == current[1] and saved[3:] == current[3:])
            local = {}
            index = capture(c, current, local=local)
            old, new = catalog["baseline"], index[1]
            if after_save:
                # Keep the model's saved snapshot intact. Only the offline
                # interval after it is under review, never the old test grade.
                prior = prefix[-1]
                _require(prior[1] == _hash(c["event"]) and json.loads(prior[3])[2] == "reported")
                proof = supervisor._load(fd, name + ".origin")
                _require(matches(db, bridge, *claim[2:]))
                saved_pin, old = load_index(db, journal.scope, upper, catalog, tuple(c["paths"]))

                def verify_origin():
                    if old["head"] == new["head"]:
                        _require(proof == supervisor._origin(bridge, claim, prefix[:-1]))
                    else:
                        # Git changed the live anchor. Only a witnessed save can
                        # distinguish later edits from a misattributed host save.
                        _require(
                            proof
                            and supervisor._load(fd, name + ".saved")
                            == supervisor._saved_seal(bridge, claim, end, proof, prefix, saved_pin)
                        )

                verify_origin()
                index = (*index[:2], c["index_pin"], *index[2:])
            _require(old["binding"] == new["binding"])
            forward = window = None
            _require(not include_merges or old["head"] != new["head"])
            if old["head"] != new["head"]:
                window = dict(start=old["head"], end=new["head"])
                if include_merges:
                    window["history"] = "all-parents-v1"
                catalog = dict(catalog, forward=window)
                forward = host_forward.prove(bridge.root, catalog, old, new)
            _, graph = _catalog(catalog, tuple(c["paths"]))
            _, changes, _ = _compare(catalog, old, new, graph, forward=forward)
            _require(changes["state"] == "compared")
            report = dict(
                state="workspace_review",
                project=c["scope"][2],
                task=c["scope"][3],
                interval="unknown",
                last_sequence=upper,
                previous_head=old["head"],
                head=new["head"],
                worktree=local,
                changes=changes,
                sha256={k: new["marks"][k]["sha"] for k in changes["direct"]},
                checks="revalidate",
                next_action="review_before_transfer",
            )
            if after_save:
                report["after_save"] = True
            if include_merges:
                report["history"] = "all-parents-v1"
            _require(len(json.dumps(report).encode()) <= 65536)
            digest = _hash(["workspace-v1", pin, binding, prefix[-1][2], current, report])

            if after_save:
                digest = _hash(["after-save-v1", digest, saved_pin, claim, end, proof])

            def guard():
                _require(bridge._current() == current)
                if after_save:
                    _require(supervisor._read(fd, name, binding) == (claim, end))
                    _require(supervisor._load(fd, name + ".origin") == proof)
                    verify_origin()
                    _require(matches(db, bridge, *claim[2:]))
                    _require(load_index(db, journal.scope, upper, catalog, tuple(c["paths"]))[0] == saved_pin)
                bridge._release(file_only=True)
                if check:
                    check()

            guard()
            _require(rows == journal._rows())
            if approval is None:
                return dict(report, review_sha256=digest)
            _require(approval == digest)

            def commit_guard():
                actual = db.execute(
                    "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (journal.scope,)
                ).fetchall()
                _require(len(actual) == upper + 1 and actual[:-1] == prefix)
                guard()

            journal.record(event, upper + 1, current, _STEP, "reconciled", index=index, guard=commit_guard)
        return _confirmed(bridge, after_save=after_save)[1], window, after_save


_WATCH_EVENTS = ("initial", "next", "repeat", "gap", "refresh")
_WATCH_CHANGES = ("initial", "compared", "base_changed")
_WATCH_FIELDS = ("goal", "stage", "constraint", "risk", "term")
_WATCH_STATES = ("known", "unknown", "disputed", "verify")
_WATCH_LEVELS = ("removed", "file", "python_signatures")
_WATCH_UNAVAILABLE = dict(event="unavailable", next_action="recheck_access")


def _aliases(value):
    """Only unique catalog aliases from the live view; never paths or prose."""
    if type(value) is not list or len(value) > 200 or not all(map(_label, value)) or len(set(value)) != len(value):
        raise ValueError
    return list(value)


def module_update(config, *, module, cursor_dir, sequence):
    """Turn a host watch hint into an advisory review summary. Never an authorization.

    The notification itself carries no facts, paths or authority. Every field,
    alias and action below is read from the live read-only view that the watch
    recomputed under the current grant, Git baseline and cursor. A gap or a
    refresh only says the snapshot must be reviewed again; it never implies
    that earlier notifications were delivered.
    """
    try:
        _require(type(module) is str and _label(module))
        _require(type(sequence) is int and 0 < sequence < 2**63)
        # Late lookup: WATCH-VIEW-31 lands separately and may be absent here.
        from ..application import project_view

        result = project_view.watch_module(config, module=module, cursor_dir=cursor_dir, sequence=sequence)
        _require(type(result) is dict and set(result) == {"event", "sequence", "view"})
        event, view = result["event"], result["view"]
        _require(type(event) is str and event in _WATCH_EVENTS)
        _require(type(result["sequence"]) is int and result["sequence"] == sequence)
        _require(type(view) is dict and view.get("state") == "read_only" and view.get("module") == module)
        changes = view.get("changes")
        _require(type(changes) is dict and changes.get("state") in _WATCH_CHANGES)
        fields = view.get("fields")
        _require(type(fields) is dict and set(fields) <= set(_WATCH_FIELDS))
        _require({"goal", "stage", "constraint", "risk"} <= set(fields))
        states = {}
        for name in _WATCH_FIELDS:
            if name in fields:
                record = fields[name]
                _require(type(record) is dict and record.get("state") in _WATCH_STATES)
                states[name] = record["state"]
        direct = _aliases(changes.get("direct"))
        recheck = _aliases(changes.get("recheck"))
        moved = [] if "moved" not in changes else _aliases(changes["moved"])
        removed = [] if "removed" not in changes else _aliases(changes["removed"])
        interfaces = changes.get("interfaces")
        _require(type(interfaces) is dict)
        file_only = []
        for alias, record in interfaces.items():
            _require(_label(alias) and type(record) is dict and record.get("level") in _WATCH_LEVELS)
            if record["level"] == "file":
                file_only.append(alias)
        if changes["state"] == "base_changed":
            # Nothing derived from the previous baseline survives a branch change.
            direct = recheck = moved = removed = file_only = []
            states = dict.fromkeys(states, "verify")
            action = "refresh_baseline"
        elif event in ("gap", "refresh"):
            action = "review_snapshot"
        elif recheck or moved or removed or direct:
            action = "review_impact"
        else:
            action = "inspect"
        return dict(
            event=event,
            sequence=result["sequence"],
            module=module,
            next_action=action,
            fields=states,
            direct=direct,
            recheck=recheck,
            moved=moved,
            removed=removed,
            file_only=sorted(file_only),
        )
    except Exception:
        # Missing dependency, revoked grant, tampered cursor or malformed view:
        # the host learns only that access must be rechecked, never the cause.
        return dict(_WATCH_UNAVAILABLE)


# UX-DELIVERY-37: local SDK operator alerts. DELTA-DELIVERY-37 (host_delta.delivery)
# is the only grant, lineage, visibility, proof and cursor authority. This layer
# only validates its plain result and never holds or re-derives any content.
_TOKEN = re.compile(r"[0-9a-f]{64}")
_MODES = ("poll", "rebuild", "expire")
_ALERT_ORDER = ("changes", "recovery", "test_failed", "test_passed", "verify", "confirm")
# A tests-only page may carry unknown status before any test has finished.
_TEST_ALERTS = ("test_failed", "test_passed", "verify")
_ACK_STATES = ("acknowledged", "duplicate")
_PAGE_FIELDS = {"state", "token", "through", "more", "alerts"}
_RESET = dict(state="reset", next_action="discard_and_reauthorize")
_CURRENT = dict(state="current", next_action="none")


def _ordered_alerts(alerts):
    """Known, unique, fixed order; nonempty and confirm always last."""
    if type(alerts) is not list or not alerts:
        raise ValueError
    ranks = []
    for alert in alerts:
        if type(alert) is not str or alert not in _ALERT_ORDER:
            raise ValueError
        ranks.append(_ALERT_ORDER.index(alert))
    if ranks != sorted(ranks) or len(set(ranks)) != len(ranks) or alerts[-1] != "confirm":
        raise ValueError
    return list(alerts)


def _page(result, mode):
    """Validate one host_delta.delivery page against the mode that requested it."""
    if type(result) is not dict or set(result) != _PAGE_FIELDS:
        raise ValueError
    state = result["state"]
    # expire only resets; poll cannot snapshot; rebuild offers only a snapshot.
    if mode == "expire" or state not in ("pending", "snapshot") or (state == "snapshot") != (mode == "rebuild"):
        raise ValueError
    token, through, more = result["token"], result["through"], result["more"]
    if type(token) is not str or not _TOKEN.fullmatch(token):
        raise ValueError
    alerts = _ordered_alerts(result["alerts"])
    changes = "changes" in alerts
    if changes:
        if type(through) is not int or through <= 0:
            raise ValueError
    elif through is not None or state == "snapshot":
        # Only a tests-only page has no last visible sequence.
        raise ValueError
    if type(more) is not bool or (state == "snapshot" and more):
        raise ValueError
    if not changes:
        # No journal change: the page exists only for test status (unknown,
        # failed or passed) and is final. Refusing it would strand the cursor.
        if more or not set(alerts) & set(_TEST_ALERTS):
            raise ValueError
    if "recovery" in alerts and not changes:
        raise ValueError
    return dict(state=state, token=token, through=through, more=more, alerts=alerts, next_action="confirm_after_read")


def notifications(config, consumer, *, mode="poll", expected=None):
    """Trusted-controller operator alerts from one late host_delta.delivery lookup.

    ``expected`` is the token the operator believes is current; a page with any
    other token, a newer change, confirmation by another consumer, expiry,
    revocation, correction or any malformed result collapses to the same bare
    reset. Nothing from an old page is retained or exposed.
    """
    try:
        _require(_id(consumer))
        _require(type(mode) is str and mode in _MODES)
        if expected is not None:
            _require(type(expected) is str and _TOKEN.fullmatch(expected))
        # Expiry is a bare trusted-controller signal; never pair it with a belief.
        _require(mode != "expire" or expected is None)
        # Late lookup: DELTA-DELIVERY-37 lands separately and may be absent.
        from ..application import host_delta

        result = host_delta.delivery(config, consumer, mode=mode, expected=expected)
        if type(result) is not dict or "state" not in result or type(result["state"]) is not str:
            raise ValueError
        state = result["state"]
        if state == "current":
            # Only a plain initial poll can be reported as current.
            _require(set(result) == {"state"} and mode == "poll" and expected is None)
            return dict(_CURRENT)
        if state == "reset":
            _require(set(result) == {"state"})
            return dict(_RESET)
        page = _page(result, mode)
        _require(expected is None or page["token"] == expected)
        return page
    except Exception:
        # Scope loss, correction, removal, stale token or malformed upstream
        # output are indistinguishable to the SDK operator.
        return dict(_RESET)


def confirm_notification(config, consumer, *, token, consumed):
    """Explicit consumption only. Malformed calls never reach the cursor."""
    if consumed is not True or not _id(consumer) or type(token) is not str or not _TOKEN.fullmatch(token):
        return {"state": "reset"}
    try:
        from ..application import host_delta

        result = host_delta.acknowledge(config, consumer, token)
        state = result["state"] if type(result) is dict and set(result) == {"state"} else None
        if type(state) is str and state in _ACK_STATES:
            return {"state": state}
    except Exception:
        pass
    return {"state": "reset"}
