"""Personal host only. The operator pins an independently reviewed local release.

The grant is not a signature or an enterprise Resolver receipt. Only the trusted
controller supplies the path and approval digest. Never accept either via MCP.
"""

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from ..algorithms import contracts, evidence
from ..algorithms.evidence_reference import EvidenceReference
from . import host_sources, host_trace
from .host_bridge import _private
from .project_view import _label, capture_baseline


def _require(test):
    if not test:
        raise ValueError("RELEASE_UNAVAILABLE")


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _file(path, digest):
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    _private(path.parent, True)
    _private(path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        first = os.fstat(fd)
        _require(os.path.samestat(first, path.lstat()))
        data = f.read(65537)
        last = path.lstat()
        _require(
            len(data) <= 65536
            and len(data) == last.st_size
            and os.path.samestat(first, last)
            and first.st_ctime_ns == last.st_ctime_ns
            and hashlib.sha256(data).hexdigest() == digest
        )
    return data, [last.st_dev, last.st_ino, last.st_ctime_ns]


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def check(catalog):
    cfg = catalog.get("local_release")
    if cfg is not None:
        _, identity = _file(Path(cfg["path"]), cfg["sha256"])
        _require(identity == cfg["identity"] and host_sources._time(cfg["expires_at"]) > _now())


def load(root, directory, scope, sources, path, digest, memory=None, *, module, minimum=1):
    if path is None and digest is None:
        _require(minimum == 1)
        return {}
    _require(path and digest)
    if memory is None:
        _require(tuple(scope[:2]) == ("personal", str(os.getuid())) and scope[-1] == "personal-cli-v1")
    else:
        _require(scope[-1].startswith(f"project-cli-v1-{os.getuid()}-"))
    path = Path(path)
    _require(not path.is_relative_to(root) and not path.is_relative_to(directory))
    data, identity = _file(path, digest)
    obj = json.loads(data.decode(), object_pairs_hook=_unique)
    # A project grant cannot silently change module when the next editor starts.
    _require(type(obj) is dict)
    version = obj.get("version")
    _require(type(version) is int and minimum <= version <= 2)
    if version == 2:
        _require(_label(module) and obj.pop("module", None) == module)
    else:
        _require(module == scope[2])
    if memory is not None:
        # The scope comes from the live registry, never from a model or a manifest alone.
        expected = dict(
            binding_id=memory["binding_id"],
            memory_space_id=memory["memory_space_id"],
            tenant_id=scope[0],
            user_id=scope[1],
            project_id=scope[2],
        )
        _require(type(obj) is dict and obj.pop("project_scope", None) == expected)
    _require(
        type(obj) is dict
        and obj.keys()
        == {
            "version",
            "uid",
            "root",
            "project",
            "task",
            "purpose",
            "expires_at",
            "git_sources",
            "sources",
            "facts",
            "decisions",
        }
    )
    _require(
        type(obj["uid"]) is int
        and obj["uid"] == os.getuid()
        and obj["root"] == str(root)
        and obj["project"] == scope[2]
        and obj["task"] == scope[3]
        and obj["purpose"] == "handoff"
        and obj["sources"] == sources
        and host_sources._time(obj["expires_at"]) > _now()
    )
    extra = dict(
        git_sources=obj["git_sources"],
        facts=obj["facts"],
        decisions=obj["decisions"],
        pins={},
        local_release=dict(path=str(path), sha256=digest, identity=identity, expires_at=obj["expires_at"]),
    )
    fields = {"goal", "constraint", "stage", "risk"}
    if version == 2:
        fields.add("term")
        extra["local_release"]["version"] = version
    refs = set()
    for group in ("facts", "decisions"):
        _require(type(obj[group]) is list and len(obj[group]) <= 16)
        for row in obj[group]:
            keys = {
                "module",
                "ref",
                "source",
                "digest",
                "excerpt_approved",
                "occurred_at",
                "recorded_at",
                "evidence",
                "author",
                "reviewer",
            }
            keys.update(("field", "status") if group == "facts" else ("topic", "kind"))
            _require(
                type(row) is dict
                and row.keys() == keys
                and row["source"] in sources
                and all(_label(row[k]) for k in ("ref", "reviewer", "author"))
                and row["author"].casefold() != row["reviewer"].casefold()
                and row["ref"] not in refs
                and host_sources._time(row["recorded_at"]) <= _now()
            )
            if group == "facts":
                _require(row["field"] in fields and row["status"] == "approved")
            else:
                _require(_label(row["topic"]) and row["kind"] in ("approved", "pending", "rejected"))
            refs.add(row["ref"])
            extra["pins"][row["source"]] = row["digest"]
    catalog = dict(module=module, sources=sources, **extra)
    host_sources.bind(root, catalog, {})
    now = capture_baseline(
        root=root,
        scope=tuple(scope),
        paths=tuple(sources.values()),
        revision=scope[-1],
        policy=1,
        deletion=1,
        epoch="release-review",
        catalog=catalog,
    )
    resolved = host_sources.resolve(root, catalog, now)
    _require(all("citation" in r for group in ("facts", "decisions") for r in resolved[group]))
    check(catalog)
    return extra


_TRACE_SCOPE = ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id")


def _trace_alias(value):
    return type(value) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value, flags=re.ASCII) is not None


def _trace_pin(current):
    _require(callable(current))
    pin = current()
    _require(type(pin) is tuple and len(pin) == 3)
    epoch, digest, reviewers = pin
    _require(type(epoch) is int and 0 < epoch <= 2**63 - 1)
    _require(type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest, flags=re.ASCII) is not None)
    _require(
        type(reviewers) is tuple
        and 1 <= len(reviewers) <= 16
        and all(_trace_alias(reviewer) for reviewer in reviewers)
        and reviewers == tuple(sorted(set(reviewers)))
    )
    return pin


class _TraceMissing(Exception):
    pass


class _TraceChanged(Exception):
    pass


def _policy_digest(callback):
    _require(callable(callback))
    digest = callback()
    _require(type(digest) is str and re.fullmatch(r"[0-9a-f]{64}", digest, flags=re.ASCII) is not None)
    return digest


def verify_trace(*, root, path, scope, current):
    """Verify a local, independently pinned historical chain without reading its worktree."""
    return _verify_trace(root=root, path=path, scope=scope, current=current)


def _verify_trace(*, root, path, scope, current, current_policy=None):
    try:
        _require(isinstance(root, Path) and isinstance(path, Path) and root.is_absolute() and path.is_absolute())
        _require(root.resolve(strict=True) == root and not path.is_relative_to(root))
        _require(type(scope) is contracts.Scope)
        bound = {name: getattr(scope, name) for name in _TRACE_SCOPE}
        _require(contracts.Scope(**bound) == scope)

        pin = _trace_pin(current)
        try:
            data, identity = _file(path, pin[1])
        except FileNotFoundError:
            if current_policy is not None:
                raise _TraceMissing from None
            raise
        obj = json.loads(
            data.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique,
            parse_constant=lambda _: _require(False),
        )
        _require(
            type(obj) is dict
            and obj.keys()
            == {"version", "root", "scope", "purpose", "epoch", "repository_id", "expires_at", "entries", "chains"}
            and type(obj["version"]) is int
            and obj["version"] == 1
            and obj["root"] == str(root)
            and obj["scope"] == bound
            and obj["purpose"] == "trace"
            and obj["epoch"] == pin[0]
            and type(obj["epoch"]) is int
            and _trace_alias(obj["repository_id"])
            and host_sources._time(obj["expires_at"]) > _now()
        )
        entries = obj["entries"]
        _require(type(entries) is dict and 4 <= len(entries) <= 12 and all(map(_trace_alias, entries)))

        references = {}
        paths = set()
        commits = set()
        for alias, row in entries.items():
            _require(
                type(row) is dict
                and row.keys() == {"author", "reviewer", "evidence"}
                and _trace_alias(row["author"])
                and _trace_alias(row["reviewer"])
                and row["author"] != row["reviewer"]
                and row["reviewer"] in pin[2]
            )
            item = EvidenceReference.from_mapping(row["evidence"])
            _require(
                item.repository_id == obj["repository_id"]
                and item.document_id == alias
                and item.commit_algorithm == "sha1"
                and item.path not in paths
                and item.section.start_line == item.section.end_line
                and item.section.start_line <= 2**31 - 1
                and type(item.approval_ref) is str
                and bool(item.approval_ref)
                and not any(mark in item.approval_ref for mark in ("\r", "\n", "\x85", " ", " "))
            )
            paths.add(item.path)
            commits.add(item.commit)
            references[alias] = item
        _require(len(commits) == 1)
        if current_policy is not None:
            policy = current_policy["policy"]
            # These checks use this exact parsed trace, never a second file read.
            _require(
                obj["root"] == policy["root"]
                and obj["scope"] == policy["scope"]
                and obj["repository_id"] == policy["repository_id"]
                and not policy["revoked"]
                and all(item.approval_ref not in policy["retired"] for item in references.values())
            )

        chains = obj["chains"]
        _require(type(chains) is list and 1 <= len(chains) <= 8)
        host_trace.compile_chains(chains, entries)
        _require({ref for chain in chains for ref in chain} == entries.keys())

        requests = {
            alias: evidence._FixtureRequest(
                fixture_root=str(root),
                commit=item.commit,
                path=item.path,
                expected_blob_sha256=item.section.blob_sha256,
                first_line=item.section.start_line,
                last_line=item.section.end_line,
            )
            for alias, item in references.items()
        }
        citations = {}
        for alias, request in requests.items():
            loaded = evidence._load_fixture_git(request, threading.Event())
            _require(type(loaded) is evidence._LoadedFixture)
            _require(
                loaded.commit == request.commit
                and loaded.path == request.path
                and loaded.blob_sha256 == request.expected_blob_sha256
                and loaded.first_line == request.first_line
                and loaded.last_line == request.last_line
                and type(loaded.text) is str
            )
            # The loader returns strict UTF-8 text; encoding it recovers the selected original bytes.
            selected = loaded.text.encode("utf-8", errors="strict")
            line = selected.removesuffix(b"\r\n").removesuffix(b"\n")
            _require(bool(line) and hashlib.sha256(selected).hexdigest() == references[alias].section_sha256)
            citations[alias] = dict(
                commit=loaded.commit,
                line=loaded.first_line,
                section_sha256=references[alias].section_sha256,
            )

        _require(_trace_pin(current) == pin)
        if current_policy is not None:
            # The independent policy is live too. Recheck it after the final
            # controller read and before the final trace identity/expiry read.
            final_digest = _policy_digest(current_policy["callback"])
            if final_digest != current_policy["digest"]:
                raise _TraceChanged
            try:
                _, final_policy_identity = _file(current_policy["path"], final_digest)
            except FileNotFoundError:
                raise _TraceMissing from None
            except ValueError:
                raise _TraceChanged from None
            if final_policy_identity != current_policy["identity"]:
                raise _TraceChanged
        try:
            _, final_identity = _file(path, pin[1])
        except FileNotFoundError:
            if current_policy is not None:
                raise _TraceMissing from None
            raise
        _require(final_identity == identity and host_sources._time(obj["expires_at"]) > _now())
        if current_policy is not None and pin[0] < current_policy["policy"]["minimum_epoch"]:
            # A fully valid old trace is superseded, not malformed or approved.
            raise _TraceChanged
        return dict(epoch=pin[0], chains=chains, citations=citations)
    except evidence._CleanupFailure:
        raise
    except (_TraceMissing, _TraceChanged):
        raise
    except Exception:
        raise ValueError("TRACE_UNAVAILABLE") from None


def verify_current_trace(*, root, path, scope, current, policy_path, policy_digest):
    """Verify a trace against a separately published, live operator policy.

    The policy can only deny or supersede. It never supplies the trace pin and
    never relaxes any of the ordinary trace checks.
    """
    try:
        _require(isinstance(root, Path) and isinstance(path, Path) and isinstance(policy_path, Path))
        _require(root.is_absolute() and path.is_absolute() and policy_path.is_absolute())
        _require(root.resolve(strict=True) == root and not path.is_relative_to(root))
        _require(not policy_path.is_relative_to(root) and policy_path != path)

        digest = _policy_digest(policy_digest)
        try:
            data, identity = _file(policy_path, digest)
        except FileNotFoundError:
            raise _TraceMissing from None
        policy = json.loads(
            data.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique,
            parse_constant=lambda _: _require(False),
        )
        _require(
            type(policy) is dict
            and policy.keys() == {"version", "root", "scope", "repository_id", "minimum_epoch", "revoked", "retired"}
            and type(policy["version"]) is int
            and policy["version"] == 1
            and type(policy["root"]) is str
            and type(policy["scope"]) is dict
            and policy["scope"].keys() == set(_TRACE_SCOPE)
            and _trace_alias(policy["repository_id"])
            and type(policy["minimum_epoch"]) is int
            and 1 <= policy["minimum_epoch"] <= 2**63 - 1
            and type(policy["revoked"]) is bool
            and type(policy["retired"]) is list
            and len(policy["retired"]) <= 64
            and all(
                type(ref) is str
                and bool(ref)
                and not any(mark in ref for mark in ("\r", "\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", " ", " "))
                for ref in policy["retired"]
            )
            and len(set(policy["retired"])) == len(policy["retired"])
        )
        policy_root = Path(policy["root"])
        _require(policy_root.is_absolute() and policy_root.resolve(strict=True) == policy_root and policy_root == root)
        context = dict(policy=policy, path=policy_path, digest=digest, identity=identity, callback=policy_digest)
        return _verify_trace(root=root, path=path, scope=scope, current=current, current_policy=context)
    except evidence._CleanupFailure:
        raise
    except _TraceMissing:
        raise ValueError("TRACE_MISSING") from None
    except _TraceChanged:
        raise ValueError("TRACE_CHANGED") from None
    except Exception:
        raise ValueError("TRACE_DENIED") from None
