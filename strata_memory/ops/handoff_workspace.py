"""Explicit, owner-controlled shortcuts. A binding is never a grant."""

import hashlib
import json
import os
from argparse import Namespace
from pathlib import Path

from ..application.host_bridge import _private
from . import handoff
from .handoff import _absolute, _require
from .handoff_resume import _identity, _installation_pin, _matches


def _location(value):
    path = Path(value)
    _require(path.suffix == ".workspace" and path.is_absolute())
    _private(_absolute(path.parent), True)
    return path


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _digest(data):
    return hashlib.sha256(_encode(data)).hexdigest()


def _binding(args, path):
    root = _absolute(args.repo)
    _require(root.is_dir() and not path.parent.is_relative_to(root))
    return _digest(_identity(args, root, path.parent))


def bind(args):
    path = _location(args.workspace)
    scope = _binding(args, path)
    vocab = _absolute(args.o200k_file)
    _require(vocab.is_file() and not vocab.is_relative_to(_absolute(args.repo)))
    handoff.local_meter(vocab)
    hosts = {}
    for host, exe in (("codex", args.codex), ("claude-code", args.claude_code)):
        if exe is not None:
            context = Namespace(repo=args.repo, host=host)
            hosts[host] = [exe, _installation_pin(context, path, exe)]
    _require(hosts)
    data = dict(
        version=1,
        path=str(path),
        repo=args.repo,
        project=args.project,
        scope=scope,
        memory_reader=args.memory_reader,
        memory_registry=args.memory_registry,
        vocab=str(vocab),
        hosts=hosts,
    )
    raw = _encode([data, _digest(data)])
    _require(len(raw) <= 65536)
    # Exclusive create: a partial write is unusable, never replace a working binding.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(fd)
    return dict(state="bound", hosts=sorted(hosts), workspace_sha256=_digest(data))


def _read(value):
    path = _location(value)
    _private(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        before = os.fstat(f.fileno())
        _require(before == path.lstat())
        raw = f.read(65537)
        _private(path)
        _require(before.st_ino == path.lstat().st_ino and len(raw) <= 65536)
    data, digest = json.loads(raw)
    _require(raw == _encode([data, digest]) and digest == _digest(data) and data["path"] == str(path))
    _require(type(data["version"]) is int and data["version"] == 1)
    return path, data, digest


def recheck(args):
    path, data, digest = _read(args.workspace)
    _require(args.workspace_digest == digest and _binding(args, path) == data["scope"])


def resolve(source):
    path, data, digest = _read(source.workspace)
    args = Namespace(**vars(source))
    for key in (
        "memory_reader",
        "memory_registry",
        "repo",
        "project",
        "states",
        "executable",
        "plan_executable",
        "o200k_file",
    ):
        _require(getattr(args, key, None) is None)
    args.states = str(path.parent)
    for key in ("memory_reader", "memory_registry", "repo", "project"):
        setattr(args, key, data[key])
    args.workspace_digest = digest
    _require(_binding(args, path) == data["scope"])
    if args.action == "start":
        _require(args.state is None)
    elif args.action == "find":
        _require(args.registry is None and args.memory_registry and args.memory_reader)
        args.registry = args.memory_registry
    elif args.action in ("next", "changes", "recover"):
        _require(args.task)
        if args.action == "next":
            _require(sum(v is not None for v in (args.saved_sha256, args.refresh_sha256, args.recover_sha256)) == 1)
        choices = _matches(args)
        if args.session_id is not None:
            choices = [row for row in choices if Path(row[1]).stem == args.session_id]
        _require(len(choices) == 1)
        args.session = choices[0][1]
        recheck(args)
        # Discovery uses live credentials. Only explicit selection can pass cards.
        if args.action == "next" and not (args.reference or args.reuse_references):
            args.memory_registry = args.memory_reader = None
    elif args.host:
        exe, args.bound_installation = data["hosts"][args.host]
        args.o200k_file = data["vocab"]
        if args.guided_stdin:
            if args.action == "continue":
                args.executable = exe
            else:
                args.plan_executable = exe
    return args


def reader_target(args):
    # Operator privileges must not widen discovery beyond this reader's store.
    path, data, digest = _read(args.workspace)
    identity, target = _identity(args, _absolute(args.repo), path.parent, with_target=True)
    _require(args.workspace_digest == digest and _digest(identity) == data["scope"])
    return target


def check_start(args, scope):
    path, data, digest = _read(args.workspace)
    _require(args.workspace_digest == digest and _digest((*scope[:3], scope[-1])) == data["scope"])
    recheck(args)


def start(args):
    from ..application.host_grant import _directory_lock

    parent = Path(args.states)
    # Serialize discovery and grant creation across bindings in the same private directory.
    with _directory_lock(parent):
        recheck(args)
        _require(not _matches(args))
        # The 1024-entry cold scan must still fit the new task, witness and event store.
        for index, _ in enumerate(parent.iterdir()):
            _require(index < 1021)
        args.state = str(parent / ("task-" + os.urandom(16).hex()))
        return handoff._start(args)
