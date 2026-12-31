"""Recover the active personal handoff without guessing by age or inheriting authorization."""

import hashlib
import json
import os
import re
import stat
import sys
from argparse import Namespace
from contextlib import closing
from pathlib import Path

from ..application import host_background as bg
from ..application import host_restore
from ..application.host_bridge import _Bridge, _private
from ..application.host_checkpoint import _hash, _Journal
from ..application.host_grant import _control, _directory_lock
from ..governance.project_access import ProjectAccessRegistry
from .handoff import _PROFILE, _absolute, _execute, _installation, _label, _require, _task


def _identity(args, root, parent, *, with_target=False):
    project = _label(args.project)
    if args.memory_registry is None and args.memory_reader is None:
        _require(not with_target)
        return ("personal", str(os.getuid()), project, _PROFILE)
    _require(args.memory_registry and args.memory_reader)
    registry, reader = map(_absolute, (args.memory_registry, args.memory_reader))
    for file in (registry, reader):
        bg._identity(file, root, parent)
    live = ProjectAccessRegistry.open_existing(registry).authorize(bg._reader(reader), "recall")
    _require(live["project_id"] == project and live["tenant_id"] and live["user_id"])
    cfg = dict(
        reader=str(reader),
        registry=str(registry),
        binding_id=live["binding_id"],
        memory_space_id=live["memory_space_id"],
    )
    scope = (live["tenant_id"], live["user_id"], project)
    with bg._locked(cfg, root, parent, scope, None) as (pin, db, expected, check):
        identity = (*scope, f"project-cli-v1-{os.getuid()}-{pin}")
        if with_target:
            from ..storage.project_state import IDENTITY_FIELDS
            from .ingest import _target

            target = _target(
                dict(zip(IDENTITY_FIELDS, expected, strict=True)),
                registry,
                Path(db.execute("PRAGMA database_list").fetchone()[2]),
            )
        check()
    return (identity, target) if with_target else identity


def _matches(args):
    root, parent = _absolute(args.repo), _absolute(args.states)
    _require(root.is_dir() and not parent.is_relative_to(root))
    _private(parent, True)
    identity = _identity(args, root, parent)
    task = _label(args.task) if args.task is not None else None
    # A module narrows discovery, never the workspace uniqueness check on start.
    module = None if args.action == "start" else getattr(args, "module", None)
    if module is not None:
        _label(module)
    found = []
    # Never open repository files or a saved credential while selecting.
    for i, directory in enumerate(parent.iterdir()):
        _require(i < 1024)
        if not stat.S_ISDIR(directory.lstat().st_mode):
            continue
        witness = ".strata-control-" + hashlib.sha256(os.fsencode(directory)).hexdigest()
        try:
            (parent / witness).lstat()
        except FileNotFoundError:
            continue
        _require(host_restore._path(directory) == parent / witness)
        with _directory_lock(directory, shared=True):
            path = directory / "control.json"
            _private(path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            grant = _control(directory, digest)
            _require(grant.get("protect_restore") is True)
            if grant.get("enabled") is not True or grant["root"] != str(root) or grant["revision"] != _PROFILE:
                continue
            scope = grant["scope"]
            if (*scope[:3], scope[-1]) != identity or (task and task != scope[3]):
                continue
            (name,) = grant["sessions"]
            _require(re.fullmatch("[0-9a-f]{32}[.]json", name))
            session = directory / name
            _private(session)
            raw = session.read_bytes()
            _require(hashlib.sha256(raw).hexdigest() == grant["sessions"][name])
            if module is not None and json.loads(raw)["catalog"]["module"] != module:
                continue
            found.append((_label(scope[3]), str(session), digest))
    return sorted(found)


def _checkpoint(session, digest):
    path = Path(session)
    with _directory_lock(path.parent, shared=True):
        _control(path.parent, digest)
        bridge = _Bridge(path)
        with closing(bridge._open(read_only=True)) as db:
            journal = _Journal(db, bridge.scope)
            if len(journal._rows()) > bridge.c["upper"]:
                from ..application.host_session import _confirmed
                from .handoff_changes import _STEP

                point = journal.resume(bridge.c["upper"] + 1, bridge._current)
                _require(point.report == "reconciled" and point.step == _STEP)
                _confirmed(bridge)
                return "transfer_pending"
            return journal.resume(bridge.c["upper"], bridge._current).state


def _choices(matches):
    rows = []
    for task, path, _ in matches:
        try:
            status = _execute(Namespace(action="status", session=path))
        except bg._LostAccess:
            # A withdrawn predecessor vetoes only its own history. Control
            # corruption and unrelated failures still stop the entire scan.
            continue
        _require(status["state"] != "unavailable")
        rows.append((task, Path(path).stem, status["state"]))
    _require(rows and len({row[1] for row in rows}) == len(rows))
    return sorted(rows)


def _installation_pin(args, path, value):
    kind = "claude" if args.host == "claude-code" else "codex"
    exe, resolved, stat_before = _installation(value, kind, _absolute(args.repo), Path(path).parent)

    def identity(info):
        return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    before = identity(stat_before)
    _require(0 < stat_before.st_size <= 512 * 1024 * 1024)
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        _require(identity(os.fstat(fd)) == before)
        digest = hashlib.sha256()
        left = stat_before.st_size
        while left:
            chunk = source.read(min(left, 1024 * 1024))
            _require(chunk)
            digest.update(chunk)
            left -= len(chunk)
        _require(identity(os.fstat(fd)) == before)
    _require(exe.resolve(strict=True) == resolved and identity(resolved.stat()) == before)
    return _hash(["installation-v1", str(exe), str(resolved), before, digest.hexdigest()])


def _validated_plan_budget(plan, args):
    """Validate one local estimate and detach its approved scalar snapshot."""
    fields = (
        "state",
        "client",
        "meter",
        "total",
        "reserved",
        "selected",
        "minimum_total",
        "preferred_total",
        "next_action",
    )
    _require(type(plan) is dict and set(plan) == set(fields))
    _require(all(type(plan[key]) is str for key in ("state", "client", "meter", "next_action")))
    _require(
        type(args.total) is int
        and type(args.reserved) is int
        and plan["client"] == ("claude" if args.host == "claude-code" else "codex")
        and plan["meter"] == "o200k_base"
        and type(plan["total"]) is int
        and type(plan["reserved"]) is int
        and plan["total"] == args.total
        and plan["reserved"] == args.reserved
        and 0 <= plan["reserved"] < plan["total"] < 2**63
    )
    for key in ("minimum_total", "preferred_total"):
        value = plan[key]
        _require(value is None or (type(value) is int and plan["reserved"] < value < 2**63))
    minimum = plan["minimum_total"]
    preferred = plan["preferred_total"]
    if preferred is not None:
        _require(minimum is not None and minimum <= preferred)

    ready = minimum is not None and minimum <= plan["total"]
    _require(plan["state"] == ("budget_ready" if ready else "budget_blocked"))
    if ready:
        selected = plan["selected"]
        _require(
            type(selected) is int
            and selected > 0
            and minimum <= plan["reserved"] + selected <= plan["total"]
            and plan["next_action"] == "inspect"
        )
        if preferred is not None and preferred <= plan["total"]:
            _require(plan["reserved"] + selected == preferred)
    else:
        _require(
            plan["selected"] is None
            and plan["next_action"] == ("review_budget" if minimum is not None else "review_scope")
        )
    # Every approved value is an immutable scalar. A later backend read cannot
    # mutate this snapshot by retaining and changing its first response dict.
    return {key: plan[key] for key in fields}


def resume(args):
    launching = args.action == "continue"
    review_exit = getattr(args, "review_exit", False)
    review_changes = getattr(args, "review_changes", False)
    review_outcome = getattr(args, "review_outcome", False)
    plan_budget = getattr(args, "plan_budget", False)
    check_delivery = getattr(args, "check_delivery", False)
    if plan_budget:
        # A budget plan is a local measurement, never a review, guided preview or launch.
        _require(
            not launching
            and args.task
            and args.host
            and args.o200k_file
            and not args.review_saved
            and not (review_exit or review_changes or review_outcome)
            and not getattr(args, "brief", None)
            and not args.guided_stdin
            and args.plan_executable is None
            and getattr(args, "executable", None) is None
            and not args.approve_python_syntax
            and not args.plan_workspace_write
            and not getattr(args, "approve_workspace_write", False)
        )
    if check_delivery:
        # A delivery check performs one actual local MCP read, never a review or launch.
        _require(
            not launching
            and not plan_budget
            and args.task
            and args.host
            and args.o200k_file
            and not args.review_saved
            and not (review_exit or review_changes or review_outcome)
            and not getattr(args, "brief", None)
            and not args.guided_stdin
            and args.plan_executable is None
            and getattr(args, "executable", None) is None
            and not args.approve_python_syntax
            and not getattr(args, "approve_launch", False)
            and not args.plan_workspace_write
            and not getattr(args, "approve_workspace_write", False)
        )
    _require(not (review_exit or review_changes or review_outcome) or not launching)
    if getattr(args, "brief", None):
        _require(
            not launching
            and (args.host or args.review_saved or review_exit or review_changes)
            and not args.guided_stdin
        )
    executable = args.executable if launching else args.plan_executable
    _require(not args.guided_stdin or (args.host and executable))
    _require(executable is None or args.guided_stdin)
    if launching:
        _require(
            args.task and args.approve_launch and args.guided_stdin and re.fullmatch("[a-f0-9]{64}", args.cold_sha256)
        )
    else:
        _require(not args.plan_workspace_write or args.guided_stdin)
    _require((args.host is None) == (args.o200k_file is None))
    _require(not args.approve_python_syntax or args.host)
    reviewing = not launching and args.review_saved
    reviewing_exit = not launching and review_exit
    reviewing_changes = not launching and review_changes
    reviewing_outcome = not launching and review_outcome
    if reviewing:
        _require(args.task and args.host is None)
    if reviewing_exit:
        _require(
            args.task
            and not args.review_saved
            and args.host is None
            and executable is None
            and not args.guided_stdin
            and not args.approve_python_syntax
            and not args.plan_workspace_write
        )
    if reviewing_changes:
        # This is only a read-only prelaunch drift preview. It never inherits a
        # saved/exit review, host authority, guided input or merge-wide history.
        _require(
            args.task
            and not args.review_saved
            and not review_exit
            and args.host is None
            and executable is None
            and not args.guided_stdin
            and not args.approve_python_syntax
            and not args.plan_workspace_write
            and not getattr(args, "include_merges", False)
        )
    if reviewing_outcome:
        # This is a cold read of an explicitly carried receipt, never a new check.
        _require(
            args.task
            and not args.review_saved
            and not review_exit
            and not review_changes
            and not getattr(args, "brief", None)
            and args.host is None
            and executable is None
            and not args.guided_stdin
            and not args.approve_python_syntax
            and not args.plan_workspace_write
            and not getattr(args, "include_merges", False)
        )
    candidates = matches = _matches(args)
    # A guided nonlaunching preview remembers its initial installation pin (path, pin) so the
    # cold key is never returned after the reviewed executable changed in place.
    cold_pin = None
    if args.session_id is not None:
        # Never derive a path from the selector or fall back after revocation.
        _require(args.task is not None and re.fullmatch("[0-9a-f]{32}", args.session_id))
        matches = [row for row in candidates if Path(row[1]).stem == args.session_id]
        _require(len(matches) == 1)
    _require(matches)
    if len(matches) > 1:
        rows = _choices(matches)
        tasks = sorted({item[0] for item in rows})
        result = dict(
            state="selection_required", tasks=tasks, next_action="select_task" if len(tasks) > 1 else "inspect_by_state"
        )
        if len(tasks) == 1:
            result["choices"] = [dict(session_id=key, state=state) for _, key, state in rows]
        _require(_choices(matches) == rows)
    else:
        task, path, digest = matches[0]
        status_args = Namespace(action="status", session=path)
        status = _execute(status_args)
        _require(status["state"] != "unavailable")
        result = dict(status, project=args.project, task=task, session=path)
        if reviewing:
            _require(status["state"] == "recorded")
            save_args = Namespace(action="review-save", session=path)
            saved = _execute(save_args)
            result = dict(
                saved,
                project=args.project,
                task=task,
                session=path,
                session_id=Path(path).stem,
                next_action="review_then_next_or_close",
            )
        elif reviewing_exit:
            _require(status["state"] == "review_required")
            recover_args = Namespace(action="recover", session=path)
            recovered = _execute(recover_args)
            _require(recovered["state"] == "exit_review")
            result = dict(
                recovered,
                project=args.project,
                task=task,
                session=path,
                session_id=Path(path).stem,
                next_action="review_then_next_or_close",
            )
        pending = status["state"] == "not_started"
        freshness = _checkpoint(path, digest) if pending else None
        if pending:
            result["checkpoint_state"] = freshness
        if reviewing_changes:
            _require(pending and freshness == "stale")
            changes_args = Namespace(action="changes", session=path, include_merges=False)
            changes = _execute(changes_args)
            _require(changes["state"] == "workspace_review" and "after_save" not in changes)
            result = dict(
                changes,
                session=path,
                session_id=Path(path).stem,
                checkpoint_state="stale",
            )
        elif reviewing_outcome:
            _require(pending and freshness == "current")
            outcome_args = Namespace(action="outcome", session=path)
            outcome = _execute(outcome_args)
            _require(
                outcome["state"] == "observed"
                and outcome["recheck_required"] is True
                and outcome["training_allowed"] is False
                and outcome["consent"] == "private_handoff_only"
            )
            result = dict(
                state="historical_check",
                observed_at=outcome["observed_at"],
                verification_status=outcome["verification_status"],
                outcome_status=outcome["outcome_status"],
                recheck_required=True,
                next_action="recheck_before_use",
            )
            if "verdict" in outcome:
                result["verdict"] = outcome["verdict"]
        elif plan_budget:
            _require(pending and freshness == "current")
            budget_args = Namespace(
                action="check",
                session=path,
                host=args.host,
                o200k_file=args.o200k_file,
                total=args.total,
                reserved=args.reserved,
                plan_budget=True,
            )
            plan = _validated_plan_budget(_execute(budget_args), args)
            result = plan
        elif check_delivery:
            _require(pending and freshness == "current" and status.get("python_syntax") is None)
            delivery_args = Namespace(
                action="check",
                session=path,
                host=args.host,
                o200k_file=args.o200k_file,
                total=args.total,
                reserved=args.reserved,
                plan_budget=False,
            )
            if getattr(args, "workspace", None):
                from .handoff_workspace import recheck

                recheck(args)
            # Exactly one local stdio read: later drift checks never repeat MCP delivery.
            measured = _execute(delivery_args)
            fields = ("client", "state", "purpose", "tools", "meter", "tokens", "remaining")
            _require(type(measured) is dict and set(measured) == set(fields))
            tokens, remaining = measured["tokens"], measured["remaining"]
            _require(
                measured["client"] == ("claude" if args.host == "claude-code" else "codex")
                and measured["state"] == "measured"
                and measured["purpose"] == "handoff"
                and measured["meter"] == "o200k_base"
                and measured["tools"] == ["recovery_context", "save_checkpoint"]
                and type(tokens) is int
                and tokens > 0
                and type(remaining) is int
                and remaining >= 0
                and tokens + remaining + args.reserved == args.total
            )
            result = {key: measured[key] for key in fields}
        elif freshness == "transfer_pending":
            result["next_action"] = "retry_reviewed_transfer_or_close"
        elif pending and freshness != "current":
            result["next_action"] = "review_workspace"
        elif pending and args.host and status.get("python_syntax") and not args.approve_python_syntax:
            result["next_action"] = "review_syntax_check"
        elif args.host and pending:
            params = vars(args).copy()
            # Nested inspect/run consume the resolved paths, never rebind.
            params.pop("workspace", None)
            params.update(action="inspect", session=path)
            task_bytes = None
            if args.guided_stdin:
                task_bytes = _task(sys.stdin)
                installation = _installation_pin(args, path, executable)
                if getattr(args, "workspace", None):
                    _require(installation == args.bound_installation)
                if launching:
                    params.update(plan_workspace_write=args.approve_workspace_write)
            preview = _execute(Namespace(**params), task_bytes=task_bytes)
            _require(preview["state"] == "inspected")
            result = dict(preview, session=path, checkpoint_state=freshness, next_action="review_before_launch")
            if args.guided_stdin:
                # Bind the operator review to this exact checkout, grant, task,
                # installation and guided packet. Never launch from a label alone.
                key = _hash(["cold-v1", args.project, task, path, digest, installation, preview["review_sha256"]])
                if getattr(args, "workspace", None):
                    key = _hash(["workspace-v1", args.workspace_digest, key])
                result.update(session_id=Path(path).stem, cold_sha256=key)
                if launching:
                    _require(key == args.cold_sha256)
                    params.update(
                        action="run",
                        review_sha256=preview["review_sha256"],
                        instruction_stdin=False,
                        plan_workspace_write=False,
                    )

                    def guard():
                        if getattr(args, "workspace", None):
                            from .handoff_workspace import recheck

                            recheck(args)
                        _require(
                            _matches(args) == candidates and _installation_pin(args, path, executable) == installation
                        )

                    _require(_checkpoint(path, digest) == freshness and _execute(status_args) == status)
                    return _execute(Namespace(**params), task_bytes=task_bytes, cold_guard=guard)
                cold_pin = (path, installation)
        if pending:
            _require(_checkpoint(path, digest) == freshness)
        _require(_execute(status_args) == status)
    _require(_matches(args) == candidates)
    if cold_pin is not None:
        # Defined-instant check, not atomic execution: the selected executable may be edited in place
        # without changing its inode while the preview ran or after the checks above. Fail closed
        # without a key; never fall back to the stale pin.
        _require(_installation_pin(args, cold_pin[0], executable) == cold_pin[1])
    if reviewing and len(matches) == 1:
        _require(_execute(save_args) == saved)
    if reviewing_exit and len(matches) == 1:
        if getattr(args, "workspace", None):
            from .handoff_workspace import recheck

            recheck(args)
        _require(_execute(recover_args) == recovered)
    if reviewing_changes and len(matches) == 1:
        if getattr(args, "workspace", None):
            from .handoff_workspace import recheck

            recheck(args)
        _require(_execute(changes_args) == changes)
    if reviewing_outcome and len(matches) == 1:
        if getattr(args, "workspace", None):
            from .handoff_workspace import recheck

            recheck(args)
        _require(_execute(outcome_args) == outcome)
    if plan_budget and len(matches) == 1:
        if getattr(args, "workspace", None):
            from .handoff_workspace import recheck

            recheck(args)
        repeated = _validated_plan_budget(_execute(budget_args), args)
        _require(repeated == plan)
    if check_delivery and len(matches) == 1 and getattr(args, "workspace", None):
        from .handoff_workspace import recheck

        recheck(args)
    return result
