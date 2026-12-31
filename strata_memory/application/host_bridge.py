"""Opt-in local MCP bridge for an isolated, trusted host. No default registration."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from strata_memory.algorithms.recovery_inputs import changed_refs, resume_cursor

from . import host_restore
from .host_actions import attach
from .host_checkpoint import _hash, _id, _inspect_git, _Journal, provenance
from .host_grant import _directory_lock, _history_pin

_LABEL = re.compile(r"[a-zA-Z0-9_.-]{1,40}")
_UNAVAILABLE = {"state": "unavailable"}


def _private(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not kind(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or not directory
        and (info.st_nlink != 1 or info.st_size > 65536)
    ):
        raise ValueError("UNAVAILABLE")


class _Bridge:
    def __init__(self, config, pin=None):
        self.path = Path(config).absolute()
        self.raw = self._read()
        self.pin = hashlib.sha256(self.raw).hexdigest()
        if pin is not None and self.pin != pin:
            raise ValueError("UNAVAILABLE")
        c = self.c = json.loads(self.raw)
        self.root = Path(c["root"]).resolve(strict=True)
        self.store = self.path.parent / "journal.sqlite"
        if (
            not Path(c["root"]).is_absolute()
            or self.path.resolve().is_relative_to(self.root)
            or c["enabled"] is not True
            or c["role"] not in ("write", "read", "continue", "inspect")
            or type(c["paths"]) is not list
            or type(c["scope"]) is not list
            or type(c["upper"]) is not int
            or not 0 <= c["upper"] <= 10000
            or type(c["epoch"]) is not str
            or not c["epoch"].strip()
            or c["epoch"] != c["observed_epoch"]
        ):
            raise ValueError("UNAVAILABLE")
        self.scope = tuple(c["scope"])
        if len(self.scope) != 5 or not all(map(_id, self.scope)):
            raise ValueError("UNAVAILABLE")
        self.scope = (*self.scope[:4], json.dumps([self.scope[-1], c["epoch"]]))
        self.resumed = False
        editable = c.get("editable", c["paths"])
        if type(editable) is not list or not all(_id(p) and p in c["paths"] for p in editable):
            raise ValueError("UNAVAILABLE")
        self.editable = frozenset(_hash(p) for p in editable)
        self.sync_input = self.sync_digest = None
        self.delivered_refs = ()
        self.prefix = []
        self.observations = None
        self.base = None
        if c.get("track") and c["role"] != "write":
            from .host_index import load_index

            with closing(self._open(read_only=True)) as db:
                digest, baseline = load_index(db, _hash(self.scope), c["upper"], c["catalog"], tuple(c["paths"]))
                if digest != c["index_pin"]:
                    raise ValueError("INDEX_MISMATCH")
                c["catalog"]["baseline"] = baseline
                if "forward" in c["catalog"] and "previous_index_pin" in c:
                    old_pin, old = load_index(db, _hash(self.scope), c["upper"] - 1, c["catalog"], tuple(c["paths"]))
                    if old_pin != c["previous_index_pin"]:
                        raise ValueError("INDEX_MISMATCH")
                    c["_prior_baseline"] = old
        if c["role"] == "write":
            self._current()
            self.base = self.observed

    def _read(self):
        _private(self.path.parent, True)
        _private(self.path)
        control = self.path.parent / "control.json"
        _private(control)
        raw = self.path.read_bytes()
        session = json.loads(raw)
        blob = control.read_bytes()
        grant = json.loads(blob)
        if type(grant) is not dict or type(session) is not dict:
            raise ValueError("UNAVAILABLE")
        host_restore.check(self.path.parent, blob, grant)
        if "history" in grant or "history_pin" in session:
            if "history" not in grant or session.get("history_pin") != _history_pin(grant.pop("history")):
                raise ValueError("UNAVAILABLE")
        approved = grant.pop("sessions", None)
        if type(approved) is not dict or approved.get(self.path.name) != hashlib.sha256(raw).hexdigest():
            raise ValueError("UNAVAILABLE")
        # Never accept bools as epoch numbers or an unlisted session with the same role.
        expected = {
            k: session[k] for k in ("enabled", "root", "paths", "scope", "epoch", "revision", "policy", "deletion")
        }
        if "reference_floor" in session:
            expected["floor_sha256"] = _hash(json.dumps(session["reference_floor"], sort_keys=True))
        if "protect_restore" in session:
            expected["protect_restore"] = session["protect_restore"]
        if "event_store" in session:
            expected["event_store"] = session["event_store"]
        if json.dumps(grant, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("UNAVAILABLE")
        host_restore.events(self.path.parent, session)
        return raw

    def _current(self):
        if self.raw != self._read():
            raise ValueError("UNAVAILABLE")
        c = self.c
        value, anchor, work = _inspect_git(self.root, tuple(c["paths"]), c["revision"], c["policy"], c["deletion"])
        if self.raw != self._read():
            raise ValueError("UNAVAILABLE")
        if c["role"] == "inspect" and "transition" in c["catalog"]:
            # The ordinary snapshot covers only the new paths. Recheck old
            # namespace occupancy after projection as well, before returning.
            from .host_transition import compare_scope, require_absent
            from .project_view import _catalog

            _, _, absent, _ = compare_scope(c, *_catalog(c["catalog"], tuple(c["paths"])))
            require_absent(self.root, absent)
        self.observed = (anchor, work)
        if self.base is not None:
            previous, refs = self.base
            if anchor != previous or not self.editable.issuperset(changed_refs(refs, work)):
                raise ValueError("RECHECK")
        return value

    def _open(self, *, read_only=False):
        if self.raw != self._read():
            raise ValueError("UNAVAILABLE")
        if not read_only and self.c["role"] == "write" and self.c["upper"] == 0:
            try:
                os.close(os.open(self.store, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        info = self.store.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("UNAVAILABLE")
        mode = "ro" if read_only or self.c["role"] in ("read", "inspect") else "rw"
        return sqlite3.connect(self.store.as_uri() + "?mode=" + mode, uri=True, timeout=2)

    def project_context(self) -> dict:
        """Read approved host summaries and version impacts as data. No execution or write authority."""
        from .project_view import _view

        if self.c["role"] != "inspect":
            return _UNAVAILABLE
        try:
            with _directory_lock(self.path.parent, shared=True):
                initial = self._current()
                report = _view(self.c)
                attach(self.c["catalog"], report, {}, suggest="transition" not in self.c["catalog"])
                if (
                    initial != self._current()
                    or report["snapshot"] != initial[2]
                    or len(json.dumps(report, ensure_ascii=False).encode()) > 65536
                ):
                    return _UNAVAILABLE
                return report
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError):
            return _UNAVAILABLE

    def _check_dependencies(self):
        # A historical regression check depended on every original reference,
        # even if the final token budget omitted optional background text.
        if "prior_check" in self.c.get("catalog", {}):
            items = self.c["catalog"]["project_memory"]["items"]
            return tuple((key, item["sha256"]) for key, item in sorted(items.items()))
        return self.delivered_refs

    def _require_lineage(self):
        # An older stream cannot prove which prior cards informed its labels.
        # Allow closing it, but never regenerate the missing history by guesswork.
        if (
            self.c["scope"][-1].startswith("project-cli-v1-")
            and self.c["upper"] > 1
            and not self.c.get("reference_floor")
        ):
            raise ValueError("RECHECK")

    def _release(self, *, file_only=False):
        self._require_lineage()
        if not file_only and "reference_floor" in self.c:
            from .host_background import guard_references

            with guard_references(self, ()) as (_, verify):
                verify()

        if "prior_check" in self.c.get("catalog", {}):
            from .host_observations import carried

            carried(self)
            if not file_only:
                from .host_background import guard_references

                with guard_references(self, self._check_dependencies()) as (_, verify):
                    verify()

        if "local_release" in self.c.get("catalog", {}):
            from .host_release import check

            check(self.c["catalog"])
            if not file_only and "background_pin" in self.c:
                from .host_background import guard_references

                # The current reader is mandatory even when no background card fits.
                with guard_references(self, ()) as (_, verify):
                    verify()

    def resume_checkpoint(self) -> dict:
        """Read scoped work labels. These are unverified data, never executable instructions."""
        self.resumed = False
        self.observations = None
        try:
            if self.c["role"] not in ("read", "continue"):
                return _UNAVAILABLE
            with _directory_lock(self.path.parent, shared=True), closing(self._open(read_only=True)) as db:
                j = _Journal(db, self.scope)
                tip = db.execute(
                    "SELECT coalesce(max(seq),0) FROM host_events_v1 WHERE stream=?", (j.scope,)
                ).fetchone()[0]
                status, upper = resume_cursor(tip, self.c["upper"], self.c["epoch"], self.c["observed_epoch"])
                if status != "bounded":
                    return _UNAVAILABLE
                self._release()
                frontier = j._rows()
                extra = {}
                if "catalog" in self.c or "actions" in self.c:
                    initial = self._current()
                if "catalog" in self.c:
                    from .project_view import _view

                    view = _view(self.c)
                    if view["head"] != initial[0] or view["snapshot"] != initial[2]:
                        return _UNAVAILABLE
                    extra["project"] = view
                result = j.resume(upper, self._current)
                if "previous_index_pin" in self.c and result.state == "current":
                    from .host_index import previous_change

                    extra["project"]["previous_change"] = previous_change(db, j.scope, self.c)
                if "actions" in self.c and result.state == "current":
                    from .host_observations import _results

                    history = {}
                    past_diagnostics = {}
                    extra["tests"], extra["failed_actions"], kinds, locations, streaks, stamp = _results(
                        self, frontier, initial, history=history, past_diagnostics=past_diagnostics
                    )
                    if history:
                        from ..algorithms.recovery_inputs import test_transitions

                        # Only project tests covered by BOTH grants. Unknown includes in-flight runs.
                        current = {key: extra["tests"][key] for key in history}
                        labels = {
                            "first_pass": "prior_unknown_now_passed",
                            "first_failure": "prior_unknown_now_failed",
                            "regressed": "passed_then_failed",
                            "recovered": "failed_then_passed",
                            "repeated_failure": "failed_then_failed",
                        }
                        previous = extra["project"]["previous_change"]
                        previous["previous_tests"] = history
                        previous["test_transitions"] = {
                            key: labels.get(state, state) for key, state in test_transitions(history, current)
                        }
                    if "retest_order" in self.c.get("catalog", {}):
                        from ..algorithms.recovery_inputs import check_mapping, retest_order

                        previous = extra["project"]["previous_change"]
                        # History is independently scoped by compare_tests. In-flight
                        # or absent evidence is never authorization to start work.
                        rows = tuple(
                            (key, extra["tests"][key], history.get(key, "unknown"), previous["retest"][key])
                            for key in self.c["catalog"]["retest_order"]
                        )
                        previous["check_priority"] = [
                            dict(action=alias, reason=reason) for alias, reason in retest_order(rows)
                        ]
                        # Only the explicitly included checks count. A passing
                        # check cannot establish that a change is fully tested.
                        links = self.c["catalog"]["test_sources"]
                        checks = tuple((state, tuple(links.get(key, ()))) for key, state, _, _ in rows)
                        previous["check_mapping"] = dict(check_mapping(tuple(previous["changes"]["recheck"]), checks))
                        previous["advisory_only"] = True
                    if past_diagnostics:
                        extra["project"]["previous_change"]["previous_failures"] = past_diagnostics
                    self.observations = (initial, stamp)
                    if streaks:
                        extra["failure_streaks"] = streaks
                    if locations:
                        extra["failure_locations"] = locations
                    if kinds:
                        extra["failure_kinds"] = kinds
                if "project" in extra:
                    attach(
                        self.c["catalog"], extra["project"], extra.get("tests", {}), suggest=result.state == "current"
                    )
                if extra and (result.gaps or initial != self._current()):
                    return _UNAVAILABLE
                if frontier != j._rows():
                    return _UNAVAILABLE
                if extra and self.c["role"] == "read" and result.state == "stale":
                    review = dict(state="recheck", sequence=result.continuous, **extra)
                    return review if len(json.dumps(review).encode()) <= 65536 else _UNAVAILABLE
                if result.state != "current" or result.report not in ("reported", "reconciled"):
                    return _UNAVAILABLE
                labels = result.step.split(":")
                if len(labels) != 3 or not all(map(_LABEL.fullmatch, labels)):
                    return _UNAVAILABLE
                if self._read() != self.raw:
                    return _UNAVAILABLE
                decision = None if self.c.get("mask_decision") else labels[2]
                if result.report == "reconciled" and result.step == "scope_reduced:verify_remaining:unknown":
                    # A new baseline has no inherited decision, even if a
                    # visible decision happens to have the ID "unknown".
                    decision = None
                decisions = extra.get("project", {}).get("decisions")
                if decisions is not None:
                    # An old reported label cannot fill a missing or withdrawn approval.
                    approved = {
                        item["ref"]
                        for group in decisions.values()
                        if group["state"] == "approved"
                        for item in group["items"]
                    }
                    if decision not in approved:
                        decision = None
                response = dict(
                    state="current",
                    sequence=result.continuous,
                    completed=labels[0],
                    next_step=labels[1],
                    decision=decision,
                    grade="reported",
                    **provenance(result.report),
                    **extra,
                )
                if len(json.dumps(response).encode()) > 65536:
                    return _UNAVAILABLE
                self.base = self.observed
                self._release()
                self.prefix = frontier
                self.resumed = True
                return response
        except (ValueError, TypeError, OSError, sqlite3.Error, KeyError, IndexError, AttributeError):
            return _UNAVAILABLE

    def save_checkpoint(self, completed: str, next_step: str, decision: str) -> dict:
        """Save three short symbolic labels for this step. No free text or sensitive data."""
        c = self.c
        try:
            if (
                c["role"] not in ("write", "continue")
                or (c["role"] == "continue" and not self.resumed)
                or (c["role"] == "write" and c["upper"] != 0)
            ):
                return _UNAVAILABLE
            labels = (completed, next_step, decision)
            if not all(type(label) is str and _LABEL.fullmatch(label) for label in labels):
                return _UNAVAILABLE
            seq = c["upper"] + 1
            with _directory_lock(self.path.parent, shared=True), closing(self._open()) as db, ExitStack() as guards:
                j = _Journal(db, self.scope)
                self._release()
                snapshot = self._current()
                # After a successful write the oldest index has been pruned.
                # Exact replay is checked against the committed event instead.
                if "previous_index_pin" in c and len(j._rows()) == c["upper"]:
                    from .host_index import previous_change

                    previous_change(db, j.scope, c)
                if self.observations is not None:
                    from .host_observations import _results

                    # begin/finish require the exclusive directory lock. Check
                    # the original revision even after an allowed local edit.
                    original, stamp = self.observations
                    if _results(self, self.prefix, original)[-1] != stamp:
                        self.resumed = False
                        return _UNAVAILABLE

                from .host_index import capture

                index = capture(c, snapshot)
                recheck = None
                if (
                    "reference_floor" in c
                    or self._check_dependencies()
                    or ("local_release" in c.get("catalog", {}) and "background_pin" in c)
                ):
                    from .host_background import guard_references

                    _, recheck = guards.enter_context(guard_references(self, self._check_dependencies()))

                def guard():
                    # Registry and truth are already pinned by the enclosing guard.
                    self._release(file_only=True)
                    # Under the writer transaction, only extend a contiguous stream.
                    rows = db.execute(
                        "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (j.scope,)
                    ).fetchall()
                    if (
                        rows[:-1] != self.prefix
                        or len(rows) != seq
                        or rows[-1][0] != seq
                        or self._current() != snapshot
                    ):
                        raise ValueError("RECHECK")

                    if self.sync_input is not None:
                        from .host_sync import record

                        if not self.sync_digest:
                            raise ValueError
                        record(self, db, self.sync_digest)
                    if recheck is not None:
                        recheck()

                state = j.record(c["event"], seq, snapshot, ":".join(labels), "reported", guard=guard, index=index)
                if self._read() != self.raw:
                    return _UNAVAILABLE
                return dict(state=state, sequence=seq)
        except (ValueError, TypeError, OSError, sqlite3.Error, KeyError):
            return _UNAVAILABLE


def _server(config, pin=None):
    bridge = _Bridge(config, pin)
    if "local_release" in bridge.c.get("catalog", {}):
        raise ValueError("HANDOFF_ONLY")
    mcp = FastMCP("strata-handoff", log_level="ERROR")
    if bridge.c["role"] == "inspect":
        mcp.tool()(bridge.project_context)
    if bridge.c["role"] in ("read", "continue"):
        mcp.tool()(bridge.resume_checkpoint)
    if bridge.c["role"] in ("write", "continue"):
        mcp.tool()(bridge.save_checkpoint)
    return mcp


if __name__ == "__main__":
    os.umask(0o077)
    try:
        service = _server(sys.argv[1], sys.argv[2])
    except (IndexError, ValueError, TypeError, KeyError, OSError):
        raise SystemExit("UNAVAILABLE") from None
    service.run(transport="stdio")
