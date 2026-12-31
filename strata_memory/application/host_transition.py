"""Explicit host-approved read-only transitions across staged moves and removals."""

import os
import subprocess
from pathlib import Path

from .project_view import _binding, _catalog


def compare_scope(c, sources, graph):
    catalog = c["catalog"]
    prior = catalog["transition"]
    if c["role"] != "inspect" or type(prior) is not dict or prior.keys() != {"sources", "depends"}:
        raise ValueError("INVALID_TRANSITION")
    old, edges = _catalog(dict(prior, module=catalog["module"]), tuple(prior["sources"].values()))
    baseline = catalog["baseline"]
    binding = _binding(
        Path(c["root"]), tuple(c["scope"]), c["revision"], c["policy"], c["deletion"], c["epoch"], catalog, old, edges
    )
    if baseline["binding"] != binding or baseline["marks"].keys() != old.keys() or not sources.keys() <= old.keys():
        raise ValueError("SCOPE_CHANGED")
    removed = old.keys() - sources.keys()
    moved = {k for k in sources if old[k] != sources[k]}
    absent = sorted(old[k] for k in removed | moved)
    if not absent or set(absent).intersection(sources.values()):
        raise ValueError("AMBIGUOUS_TRANSITION")
    # Dropping an edge must not turn an obsolete dependent into valid evidence.
    combined = {k: tuple(sorted(set(edges[k]).union(graph.get(k, ())))) for k in old}
    changed = {k for k in sources if set(edges[k]) != set(graph[k])}
    return combined, moved | removed | changed, absent, dict(moved=sorted(moved), removed=sorted(removed))


def require_absent(root, paths):
    # Do not open previous file bodies. A dangling link is still an occupied path.
    for path in paths:
        parts = path.split("/")
        if any(p.lower() in ("", ".", "..", ".git") for p in parts):
            raise ValueError("INVALID_PATH")
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("OCCUPIED")
        finally:
            os.close(fd)
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--literal-pathspecs",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "--stage",
                "-z",
                "--",
                *paths,
            ],
            cwd=root,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=10,
            check=True,
        )
    except subprocess.SubprocessError:
        raise ValueError("UNAVAILABLE") from None
    if result.stdout:
        raise ValueError("INDEX_PRESENT")
