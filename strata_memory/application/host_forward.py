"""Bounded, explicit, path-filtered comparison across a bounded local Git history."""

import os
import re
import subprocess
import time

from .host_checkpoint import _hash


def _tree(git, commit, paths, *, allow_added=False):
    raw = git("ls-tree", "-z", commit, "--", *paths)
    rows = {}
    if allow_added and not raw:
        return rows
    if not raw.endswith(b"\0"):
        raise ValueError
    for record in raw[:-1].split(b"\0"):
        meta, tab, path = record.partition(b"\t")
        mode, kind, oid = meta.split(b" ")
        if (
            not tab
            or path not in paths
            or path in rows
            or mode not in (b"100644", b"100755")
            or kind != b"blob"
            or len(oid) != len(commit)
            or not re.fullmatch(rb"[a-f0-9]+", oid)
        ):
            raise ValueError
        rows[path] = meta
    if not allow_added and rows.keys() != paths.keys():
        raise ValueError
    return rows


def _reader(root):
    deadline = time.monotonic() + 8

    def git(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError
        return subprocess.check_output(
            ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=remaining,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_GRAFT_FILE": os.devnull,
            },
        )

    return git


def local_state(root, head, paths, index, working):
    """Compare mode and raw Git blob bytes, without invoking filters or reading other files."""
    try:
        selected = {os.fsencode(path): alias for alias, path in paths.items()}
        if not selected or len(selected) != len(paths):
            raise ValueError
        tree = _tree(_reader(root), head, selected, allow_added=True)
        result = {}
        for literal, alias in selected.items():
            staged = index[paths[alias]]
            state = "added"
            if literal in tree:
                mode, _, oid = tree[literal].split(b" ")
                state = "matches_head" if staged == _hash([mode.hex(), oid.hex()]) else "differs_from_head"
            result[alias] = dict(
                index=state, worktree="matches_index" if staged == working[alias] else "differs_from_index"
            )
        return result
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        raise ValueError("LOCAL_UNAVAILABLE") from None


def _merged(git, start, end, paths):
    # Do not let an older fork, truncated rev-list or a shallow boundary
    # silently omit an edge. Every parent chain must meet this exact start.
    if git("rev-parse", "--is-shallow-repository") != b"false\n":
        raise ValueError
    rows = git("rev-list", "--parents", "--max-count=17", end, "^" + start, "--").splitlines()
    if not 1 <= len(rows) <= 16:
        raise ValueError
    graph = {}
    for row in rows:
        ids = row.decode("ascii").split()
        if len(ids) not in (2, 3) or any(len(k) != len(end) or not re.fullmatch("[a-f0-9]+", k) for k in ids):
            raise ValueError
        if ids[0] in graph or ids[0] == start:
            raise ValueError
        graph[ids[0]] = ids[1:]

    trees = {start: _tree(git, start, paths)}
    touched = set()
    pending = set(graph)
    while pending:
        ready = {k for k in pending if all(parent in trees for parent in graph[k])}
        if not ready:
            raise ValueError
        for commit in ready:
            child = trees[commit] = _tree(git, commit, paths)
            for parent in graph[commit]:
                touched.update(alias for path, alias in paths.items() if child[path] != trees[parent][path])
        pending -= ready
    if end not in trees:
        raise ValueError
    return frozenset(touched)


def prove(root, catalog, before, after):
    """No source bodies or log text. A missing proof must never narrow invalidation."""
    git = _reader(root)
    try:
        window = catalog["forward"]
        start, end = before["head"], after["head"]
        if (
            type(window) is not dict
            or window not in ({"start": start, "end": end}, {"start": start, "end": end, "history": "all-parents-v1"})
            or start == end
            or before["binding"] != after["binding"]
            or before["marks"].keys() != after["marks"].keys()
            or not all(re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", x) for x in (start, end))
        ):
            raise ValueError
        branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
        if not branch.strip() or git("rev-parse", "--verify", "HEAD") != end.encode() + b"\n":
            raise ValueError
        for snapshot in (before, after):
            if _hash([snapshot["head"], branch.hex()]) != snapshot["anchor"]:
                raise ValueError
        paths = {os.fsencode(path): alias for alias, path in catalog["sources"].items()}
        if len(paths) != len(catalog["sources"]):
            raise ValueError
        if "history" in window:
            result = _merged(git, start, end, paths)
            if (
                git("symbolic-ref", "--quiet", "--short", "HEAD") != branch
                or git("rev-parse", "--verify", "HEAD") != end.encode() + b"\n"
            ):
                raise ValueError
            return result
        touched = set()
        current = end
        newer = _tree(git, end, paths)
        # Walk all parents, rejecting merges before following any side chain.
        for row in git("rev-list", "--parents", "--max-count=16", end, "--").splitlines():
            child, parent = row.split()
            if child != current.encode() or not re.fullmatch(rb"[a-f0-9]+", parent) or len(parent) != len(end):
                raise ValueError
            current = parent.decode("ascii")
            prior = _tree(git, current, paths)
            touched.update(alias for path, alias in paths.items() if newer[path] != prior[path])
            if current == start:
                if (
                    git("symbolic-ref", "--quiet", "--short", "HEAD") != branch
                    or git("rev-parse", "--verify", "HEAD") != end.encode() + b"\n"
                ):
                    raise ValueError
                return frozenset(touched)
            newer = prior
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        pass
    raise ValueError("UNPROVEN_FORWARD") from None
