"""Local, host-filtered project views. Never parse repository text as instructions."""

import ast
import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path

from strata_memory.algorithms.recovery_inputs import _valid_digest, affected_ids, changed_refs

from . import host_landmarks, host_python
from .host_checkpoint import _fingerprint, _hash, _id, _inspect_git

_MAIN_TEST = ast.dump(ast.parse('__name__ == "__main__"', mode="eval").body)
_REF = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _label(value):
    return type(value) is str and _REF.fullmatch(value) is not None


def interface_review(changes):
    """Project scoped interface-review evidence without asserting compatibility."""
    if type(changes) is not dict or not all(type(key) is str for key in changes):
        return ()
    if type(changes.get("state")) is not str or changes["state"] != "compared":
        return ()
    direct = changes.get("direct")
    if (
        type(direct) is not list
        or not 1 <= len(direct) <= 200
        or not all(map(_label, direct))
        or len(set(direct)) != len(direct)
    ):
        return ()
    interfaces = changes.get("interfaces")
    if (
        type(interfaces) is not dict
        or not all(type(key) is str for key in interfaces)
        or set(interfaces) != set(direct)
    ):
        return ()

    groups = {category: [] for category in ("removed_file", "signature_review", "file_only", "additions")}
    for alias in direct:
        record = interfaces[alias]
        if type(record) is not dict or not all(type(key) is str for key in record):
            return ()
        level = record.get("level")
        if type(level) is not str:
            return ()
        if level in ("removed", "file"):
            if set(record) != {"level"}:
                return ()
            groups["removed_file" if level == "removed" else "file_only"].append(alias)
            continue
        if level != "python_signatures" or set(record) != {"level", "added", "removed", "changed"}:
            return ()
        counts = {key: record[key] for key in ("added", "removed", "changed")}
        if any(type(count) is not int or not 0 <= count <= 500 for count in counts.values()):
            return ()
        if counts["added"] + counts["changed"] > 500 or counts["removed"] + counts["changed"] > 500:
            return ()
        if counts["removed"] or counts["changed"]:
            groups["signature_review"].append(alias)
        elif counts["added"]:
            groups["additions"].append(alias)
        # All-zero counts are deliberately omitted, never treated as a verdict.
    return tuple((category, alias) for category in groups for alias in sorted(groups[category]))


def visible_impact_steps(changes):
    """Project only validated non-root hops already present in scoped routes."""
    if type(changes) is not dict or not all(type(key) is str for key in changes):
        return ()
    if type(changes.get("state")) is not str or changes["state"] != "compared":
        return ()
    direct = changes.get("direct")
    recheck = changes.get("recheck")
    for group in (direct, recheck):
        if type(group) is not list or len(group) > 200 or not all(map(_label, group)) or len(set(group)) != len(group):
            return ()
    routes = changes.get("routes")
    visible = set(direct).union(recheck)
    if type(routes) is not dict or len(routes) > 200 or not all(map(_label, routes)) or not routes.keys() <= visible:
        return ()

    # Validate every record before following a hop. A valid subset may omit
    # aliases, but an omitted or malformed hop invalidates the whole projection.
    for record in routes.values():
        if (
            type(record) is not dict
            or not all(type(key) is str for key in record)
            or set(record) != {"distance", "next_hop"}
            or type(record["distance"]) is not int
            or not 0 <= record["distance"] <= 199
            or not _label(record["next_hop"])
        ):
            return ()

    direct = set(direct)
    recheck = set(recheck)
    for alias, record in routes.items():
        distance = record["distance"]
        hop = record["next_hop"]
        if distance == 0:
            if alias not in direct or hop != alias:
                return ()
        elif (
            alias not in recheck
            or alias in direct
            or hop == alias
            or hop not in routes
            or routes[hop]["distance"] != distance - 1
        ):
            return ()
    return tuple(
        (alias, routes[alias]["next_hop"])
        for alias in sorted(routes, key=lambda key: (routes[key]["distance"], key))
        if routes[alias]["distance"] != 0
    )


def _symbols(data):
    """A conservative public Python signature subset. Unsupported input means file-only."""
    if not data:
        return None
    signatures = {}
    try:
        tree = ast.parse(data.decode("utf-8-sig"), type_comments=True)

        def collect(body, prefix):
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name.startswith("_") and node.name != "__init__":
                        continue
                    key = _hash(prefix + node.name)
                    if key in signatures or len(signatures) >= 500:
                        raise ValueError
                    if isinstance(node, ast.ClassDef):
                        collect(node.body, prefix + node.name + ".")
                    # Signatures include decorators, annotations, defaults, class bases
                    # and async status. Never persist code or original symbol names.
                    node.body = []
                    signatures[key] = _hash(ast.dump(node, include_attributes=False))
                elif isinstance(node, ast.If) and not prefix and not node.orelse and ast.dump(node.test) == _MAIN_TEST:
                    # The script entry point cannot add to the imported public API.
                    continue
                elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.Match)):
                    raise ValueError

        collect(tree.body, "")
    except (SyntaxError, UnicodeError, ValueError, RecursionError, OverflowError):
        return None
    return signatures


def _catalog(catalog, paths):
    if type(catalog) is not dict or not _label(catalog.get("module")):
        raise ValueError("INVALID_INDEX")
    sources = catalog["sources"]
    if (
        type(sources) is not dict
        or not 1 <= len(sources) <= 200
        or not all(map(_label, sources))
        or not all(map(_id, sources.values()))
        or len(sources) != len(paths)
        or set(sources.values()) != set(paths)
    ):
        raise ValueError("INVALID_SCOPE")
    if "worktree_refs" in catalog:
        refs = catalog["worktree_refs"]
        if (
            type(refs) is not list
            or not 1 <= len(refs) <= len(sources)
            or any(type(ref) is not str or ref not in sources for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ValueError("INVALID_WORKTREE_REFS")
    if "map_refs" in catalog:
        refs = catalog["map_refs"]
        if (
            "transition" in catalog
            or type(refs) is not list
            or not 1 <= len(refs) <= len(sources)
            or any(not _label(k) or k not in sources for k in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ValueError("INVALID_MAP")
    host_python.partitioned(catalog)
    if "python_root" in catalog:
        if "transition" in catalog:
            raise ValueError("INVALID_TRANSITION")
        host_python.layout(catalog["python_root"], sources)
    if "landmarks" in catalog or "call_pairs" in catalog:
        host_landmarks.validate(catalog)
    links = catalog.get("depends", {})
    if "trace_chains" in catalog:
        from .host_trace import compile_chains

        if compile_chains(catalog["trace_chains"], sources) != links:
            raise ValueError("INVALID_TRACE")
    if (
        type(links) is not dict
        or not links.keys() <= sources.keys()
        or any(type(v) is not list for v in links.values())
    ):
        raise ValueError("INVALID_DEPENDENCY")
    graph = {ref: tuple(links.get(ref, [])) for ref in sources}
    affected_ids(graph, frozenset())
    return sources, graph


def _binding(root, scope, revision, policy, deletion, epoch, catalog, sources, graph):
    info = root.stat()
    return _hash(
        [
            scope,
            revision,
            policy,
            deletion,
            epoch,
            catalog["module"],
            sorted(sources.items()),
            sorted(graph.items()),
            str(root),
            info.st_dev,
            info.st_ino,
            *host_python.version(catalog),
        ]
    )


def capture_baseline(*, root, scope, paths, revision, policy, deletion, epoch, catalog, _locations=None, _local=None):
    """Trusted, filtered host only. Persist no source text; never certify approval."""
    root = Path(root).resolve(strict=True)
    if type(scope) is not tuple or len(scope) != 5 or not all(map(_id, scope)) or not _id(epoch):
        raise ValueError("INVALID_SCOPE")
    sources, graph = _catalog(catalog, paths)
    args = root, paths, revision, policy, deletion
    details = {}
    snap, anchor, work = _inspect_git(*args, details=details)
    binding = _binding(root, scope, revision, policy, deletion, epoch, catalog, sources, graph)
    marks = {}
    python = {"edges": {}, "partial": []}
    if "python_root" in catalog:
        layout = host_python.layout(catalog["python_root"], sources)
    selected = {ref: sources[ref] for ref in catalog.get("worktree_refs", ())} if _local is not None else {}
    working = {}
    trees = {}
    needed = {p[k] for p in catalog.get("call_pairs", ()) for k in ("caller", "target")}
    symbols_remaining = 200
    for ref, path in sorted(sources.items()):
        capture = bytearray() if path.endswith(".py") else None
        if ref in selected:
            blob = hashlib.new("sha1" if len(snap[0]) == 40 else "sha256")
            mode, digest = _fingerprint(root, path, capture=capture, blob=blob)
            raw_mode = b"100755" if mode & 0o100 else b"100644"
            working[ref] = _hash([raw_mode.hex(), blob.hexdigest().encode("ascii").hex()])
        else:
            mode, digest = _fingerprint(root, path, capture=capture)
        if _hash((mode, digest)) != work[_hash(path)]:
            raise ValueError("RECHECK")
        if "python_root" in catalog and capture is not None:
            host_python.record(python, layout, ref, capture, digest)
        if _locations is not None and ref in catalog.get("landmarks", {}):
            parsed = [] if ref in needed else None
            _locations[ref] = host_landmarks.locate(catalog["landmarks"][ref], capture, digest, parsed=parsed)
            if parsed:
                trees[ref] = parsed[0]
        symbols = _symbols(capture)
        if symbols is not None:
            if len(symbols) > symbols_remaining:
                symbols = None
            else:
                symbols_remaining -= len(symbols)
        marks[ref] = {
            "sha": digest,
            "file": _hash([work[_hash(path)], details["index"][path]]),
            "symbols": symbols,
        }
    if _locations is not None:
        for pair in catalog.get("call_pairs", ()):
            caller, target = pair["caller"], pair["target"]
            if caller not in trees or target not in trees:
                continue
            state = host_landmarks.compare(trees[caller], trees[target], pair["line"], pair["symbol"])
            _locations[caller].setdefault("static_call_shapes", []).append(
                dict(line=pair["line"], target=target, symbol=pair["symbol"], state=state)
            )
    if selected:
        from .host_forward import local_state

        _local.update(local_state(root, snap[0], selected, details["index"], working))
    if (snap, anchor, work) != _inspect_git(*args):
        raise ValueError("RECHECK")
    result = dict(binding=binding, head=snap[0], anchor=details["base"], snapshot=snap[2], marks=marks)
    if "python_root" in catalog:
        host_python.combine(graph, python, catalog=catalog)
        result["python"] = python
    return result


def _routes(catalog, graph, changes, now):
    if "map_refs" not in catalog or changes["state"] != "compared":
        return
    if "trace_chains" in catalog:
        from .host_trace import attach

        attach(catalog, changes, now)
    # The full impact calculation remains authoritative. A route through a
    # hidden prerequisite must not be disclosed, even via a distance.
    allowed = set(catalog["map_refs"])
    subset = {k: tuple(d for d in graph[k] if d in allowed) for k in allowed}
    seeds = frozenset(allowed.intersection(changes["direct"]))
    routes = host_python.routes(catalog, subset, seeds)
    changes["routes"] = {key: dict(distance=n, next_hop=hop) for key, n, hop in routes}


def _differences(before, now, graph, *, forced=None, catalog=None, forward=None):
    if before is None:
        return {"state": "initial", "direct": [], "recheck": [], "interfaces": {}}
    if forced is None and (before["binding"] != now["binding"] or before["marks"].keys() != now["marks"].keys()):
        raise ValueError("SCOPE_CHANGED")
    old, new = before["marks"], now["marks"]
    direct = changed_refs({k: r["file"] for k, r in old.items()}, {k: r["file"] for k, r in new.items()})
    if forced is not None:
        direct = sorted(set(direct) | forced)
    details = {}
    if forward is not None:
        merged = (catalog or {}).get("forward", {}).get("history") == "all-parents-v1"
        details = dict(
            basis="all_parents_forward" if merged else "linear_forward",
            committed=sorted(forward),
            workspace=list(direct),
        )
        direct = sorted(set(direct) | forward)
    changed_base = forward is None and before["anchor"] != now["anchor"]
    recheck = host_python.affected(catalog or {}, graph, frozenset(graph if changed_base else direct))
    interfaces = {}
    for ref in direct:
        if ref not in new:
            interfaces[ref] = {"level": "removed"}
            continue
        a, b = old[ref]["symbols"], new[ref]["symbols"]
        if a is None or b is None:
            interfaces[ref] = {"level": "file"}
        else:
            from strata_memory.algorithms.recovery_inputs import symbol_changes

            changes = symbol_changes(tuple(a.items()), tuple(b.items()))
            interfaces[ref] = {
                "level": "python_signatures",
                **{k: sum(status == k for _, status in changes) for k in ("added", "removed", "changed")},
            }
    return dict(
        state="base_changed" if changed_base else "compared",
        direct=list(direct),
        recheck=list(recheck),
        interfaces=interfaces,
        **details,
    )


def _facts(catalog, now, graph, invalidated=()):
    from strata_memory.algorithms.recovery_inputs import overview_fields

    facts = catalog["facts"]
    pins = catalog.get("pins", {})
    if (
        type(facts) is not list
        or len(facts) > 200
        or type(pins) is not dict
        or not pins.keys() <= graph.keys()
        or not all(map(_valid_digest, pins.values()))
    ):
        raise ValueError("INVALID_INDEX")
    marks = now["marks"]
    unpinned = {ref for ref in graph if ref not in marks or marks[ref]["sha"] != pins.get(ref)}
    stale = set(host_python.affected(catalog, graph, frozenset(unpinned)))
    selected = {}
    withdrawn = set()
    for fact in facts:
        if fact["module"] != catalog["module"]:
            continue
        ref = fact["ref"]
        if not _label(ref) or fact["status"] not in ("approved", "draft", "withdrawn"):
            raise ValueError("INVALID_FACT")
        if fact["status"] == "withdrawn":
            withdrawn.add(ref)
        elif fact["status"] == "approved":
            if ref in selected and selected[ref] != fact:
                raise ValueError("AMBIGUOUS_FACT")
            selected[ref] = fact
    rows = []
    display = {}
    glossary = catalog.get("local_release", {}).get("version") == 2
    stale_fields = set()
    for ref, record in sorted(selected.items()):
        if ref in withdrawn:
            continue
        field, source = record["field"], record["source"]
        if source not in graph or not (
            field in ("goal", "stage", "constraint", "risk") or glossary and field == "term"
        ):
            raise ValueError("INVALID_FACT")
        if (
            source in invalidated
            or record["digest"] != marks[source]["sha"]
            or source in pins
            and source in stale
            or stale.intersection(graph[source])
        ):
            stale_fields.add(field)
            continue
        text = record["text"]
        if not _id(text) or not text.isprintable():
            raise ValueError("INVALID_FACT")
        rows.append((catalog["module"], field, "approved", ref))
        display[ref] = {"ref": ref, "source": source, "version": record["digest"], "text": text}
        if "git_sources" in catalog:
            display[ref]["citation"] = record["citation"]
    result = {}
    for field, state, refs in overview_fields(tuple(rows), catalog["module"], glossary=glossary):
        if field in stale_fields:
            state, refs = "verify", ()
        result[field] = {"state": state, "items": [display[ref] for ref in refs]}
    return result


def _retest(catalog, actions, changes):
    from strata_memory.algorithms.recovery_inputs import retest_plan

    mapping = catalog["test_sources"]
    if (
        type(mapping) is not dict
        or type(actions) not in (tuple, list)
        or not mapping.keys() <= set(actions)
        or any(type(v) is not list for v in mapping.values())
    ):
        raise ValueError("INVALID_TEST_SOURCES")
    plan = retest_plan(
        {k: tuple(mapping.get(k, ())) for k in actions}, frozenset(catalog["sources"]), frozenset(changes["recheck"])
    )
    if changes["state"] == "initial":
        return dict.fromkeys(actions, "unknown")
    return dict(plan)


def _compare(catalog, before, now, graph, forced=None, *, forward=None):
    if "python_root" not in catalog:
        changes = _differences(before, now, graph, forced=forced, catalog=catalog, forward=forward)
        _routes(catalog, graph, changes, now)
        return graph, changes, changes["recheck"] if forward is not None else ()
    current = host_python.combine(graph, now["python"], catalog=catalog)
    impact = current
    partial = set(now["python"]["partial"])
    if before is not None:
        impact = host_python.combine(current, before["python"], catalog=catalog)
        partial.update(before["python"]["partial"])
    changes = _differences(before, now, impact, catalog=catalog, forward=forward)
    changes["python"] = "partial" if partial else "static_only"
    # Partial parsing must not turn a changed upstream into a clean bill of health.
    if changes["direct"] and partial:
        changes["recheck"] = list(host_python.affected(catalog, impact, frozenset(partial.union(changes["recheck"]))))
    _routes(catalog, current, changes, now)
    invalidated = host_python.affected(catalog, impact, frozenset(partial.union(changes["recheck"])))
    return current, changes, invalidated


def _view(c):
    catalog = c["catalog"]
    paths = tuple(c["paths"])
    sources, graph = _catalog(catalog, paths)
    forced = None
    if "transition" in catalog:
        from .host_transition import compare_scope, require_absent

        graph, forced, absent, labels = compare_scope(c, sources, graph)
        require_absent(c["root"], absent)
    # This projection is live only. It is never part of the saved index.
    locations = {}
    local = {}
    now = capture_baseline(
        _local=local,
        _locations=locations,
        root=c["root"],
        scope=tuple(c["scope"]),
        paths=paths,
        revision=c["revision"],
        policy=c["policy"],
        deletion=c["deletion"],
        epoch=c["epoch"],
        catalog=catalog,
    )
    forward = None
    carried = ()
    if "forward" in catalog:
        from .host_forward import prove

        if "previous_index_pin" in c:
            # Reviewing the new checkpoint did not reapprove stale project facts.
            prior, saved = c["_prior_baseline"], catalog["baseline"]
            touched = prove(c["root"], catalog, prior, saved)
            _, previous, _ = _compare(catalog, prior, saved, graph, forward=touched)
            carried = previous["recheck"]
        else:
            forward = prove(c["root"], catalog, catalog["baseline"], now)
    graph, changes, invalidated = _compare(catalog, catalog.get("baseline"), now, graph, forced, forward=forward)
    if forced is not None:
        require_absent(c["root"], absent)
        changes.update(labels)
        invalidated = changes["recheck"]
    if local:
        changes.update(local=local, local_basis="raw_blob_and_mode")
    if "git_sources" in catalog:
        from .host_sources import resolve

        catalog = resolve(c["root"], catalog, now)
    if carried:
        renewed = set()
        if "refresh_release" in catalog and "local_release" in catalog:
            from .host_release import check

            check(catalog)
            if catalog["refresh_release"] == catalog["local_release"]["sha256"]:
                # Only subtract historical invalidations. Current workspace,
                # dependency, withdrawal and conflict checks still apply.
                for group in ("facts", "decisions"):
                    for row in catalog.get(group, ()):
                        citation = row.get("citation", {})
                        if (
                            citation.get("verification") == "git_line_match"
                            and citation["commit"] == now["head"] == catalog["forward"]["end"]
                            and row["digest"] == now["marks"][row["source"]]["sha"]
                        ):
                            renewed.add(row["source"])
        invalidated = set(invalidated).union(set(carried) - renewed)
    fields = _facts(catalog, now, graph, invalidated)
    if changes["state"] == "base_changed":
        fields = {key: {"state": "verify", "items": []} for key in fields}
    extras = {}
    if locations:
        extras["locations"] = (
            {ref: {"state": "verify"} for ref in locations} if changes["state"] == "base_changed" else locations
        )
    if "map_refs" in catalog:
        # Only explicitly selected aliases and edges within the projection.
        # A missing edge never certifies that there are no other dependencies.
        allowed = set(catalog["map_refs"])
        if changes["state"] == "base_changed":
            extras["dependency_map"] = dict(state="verify", requires={})
        else:
            extras["dependency_map"] = dict(
                state="scoped", requires={key: sorted(allowed.intersection(graph[key])) for key in sorted(allowed)}
            )
    if "test_sources" in catalog:
        extras["retest"] = _retest(catalog, c["actions"], changes)
    if "decisions" in catalog:
        extras["decisions"] = _decisions(catalog, now, graph, changes["state"] == "base_changed", invalidated)
    return dict(
        state="read_only",
        **extras,
        module=catalog["module"],
        revision=c["revision"],
        head=now["head"],
        snapshot=now["snapshot"],
        fields=fields,
        changes=changes,
    )


def _decisions(catalog, now, graph, base_changed, invalidated=()):
    from strata_memory.algorithms.recovery_inputs import decision_summary

    rows = catalog["decisions"]
    if type(rows) is not list or len(rows) > 200:
        raise ValueError("INVALID_DECISIONS")
    module = catalog["module"]
    tuples = tuple((r["module"], r["topic"], r["ref"], r["kind"]) for r in rows)
    grouped = decision_summary(tuples, module)
    withdrawn = {ref for m, _, ref, kind in tuples if m == module and kind == "withdrawn"}
    marks = now["marks"]
    pins = catalog.get("pins", {})
    stale = set(
        host_python.affected(
            catalog, graph, frozenset(k for k in graph if k not in marks or marks[k]["sha"] != pins.get(k))
        )
    )
    invalid = set()
    visible = {}
    for r in rows:
        topic, ref = r["topic"], r["ref"]
        if r["module"] != module or ref in withdrawn or r["kind"] == "discussion":
            continue
        source = r["source"]
        if not _label(topic) or not _label(ref) or not _label(source) or source not in graph:
            raise ValueError("INVALID_DECISION")
        if ref in visible and visible[ref] != r:
            raise ValueError("CONFLICTING_REF")
        visible[ref] = r
        # Invalidation cannot make a pending or competing proposal authoritative.
        if (
            base_changed
            or source in invalidated
            or r["digest"] != marks[source]["sha"]
            or source in stale
            or stale.intersection(graph[source])
        ):
            invalid.add(topic)
    output = {}
    for topic, state, refs in grouped:
        if topic in invalid:
            state, refs = "verify", ()
        items = []
        for ref in refs:
            record = visible[ref]
            text = record["text"]
            if not _id(text) or not text.isprintable():
                raise ValueError("INVALID_DECISION")
            items.append(dict(ref=ref, source=record["source"], version=record["digest"], text=text))
            if "git_sources" in catalog:
                items[-1]["citation"] = record["citation"]
        output[topic] = dict(state=state, items=items)
    return output


def _watch_pairs(pairs):
    result = {}
    for key, value in pairs:
        if type(key) is not str or key in result:
            raise ValueError
        result[key] = value
    return result


def _watch_file(path, stream):
    """Read one bounded cursor without ever following links or blocking on a FIFO."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_uid != os.getuid()
        or before.st_mode & 0o777 != 0o600
        or before.st_nlink != 1
        or not 0 < before.st_size <= 1024
    ):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        after = os.fstat(fd)
        if not os.path.samestat(before, after) or after.st_size != before.st_size:
            raise ValueError
        data = os.read(fd, 1025)
        if len(data) != before.st_size or os.read(fd, 1):
            raise ValueError
    finally:
        os.close(fd)
    cursor = json.loads(data, object_pairs_hook=_watch_pairs)
    if (
        type(cursor) is not dict
        or set(cursor) != {"version", "stream", "sequence", "observation"}
        or type(cursor["version"]) is not int
        or cursor["version"] != 1
        or type(cursor["stream"]) is not str
        or cursor["stream"] != stream
        or type(cursor["sequence"]) is not int
        or not 1 <= cursor["sequence"] < 2**63
        or type(cursor["observation"]) is not str
        or re.fullmatch(r"[0-9a-f]{64}", cursor["observation"]) is None
    ):
        raise ValueError
    return cursor


def _watch_publish(directory, fd, path, cursor):
    """Atomically replace only the single opaque stream cursor, cleaning up on failure."""
    data = json.dumps(cursor, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(data) > 1024:
        raise ValueError
    name = ".watch-" + secrets.token_hex(16) + ".tmp"
    _temp = directory / name
    try:
        out = os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd), "wb")
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def watch_module(config, *, module, cursor_dir, sequence):
    """Recompute an inspect view and record only its host-supplied ordinal and digest."""
    try:
        if type(module) is not str or type(sequence) is not int or not 1 <= sequence < 2**63:
            raise ValueError
        if not isinstance(cursor_dir, Path) or not cursor_dir.is_absolute():
            raise ValueError
        from .host_bridge import _Bridge
        from .host_grant import _directory_lock

        bridge = _Bridge(config)
        if bridge.c["role"] != "inspect" or module != bridge.c["catalog"]["module"]:
            raise ValueError
        directory = cursor_dir.resolve(strict=True)
        if directory != cursor_dir:
            raise ValueError
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o700:
            raise ValueError
        host = bridge.path.parent.resolve(strict=True)
        root = bridge.root.resolve(strict=True)
        if any(a == b or a.is_relative_to(b) or b.is_relative_to(a) for a, b in ((directory, host), (directory, root))):
            raise ValueError

        # Pin directories, not merely names, so restored or same-named projects
        # cannot share a cursor. Grant pins deliberately belong to observations:
        # rotating authority for the same stream is a refresh, not a new stream.
        host_info, root_info = host.stat(), root.stat()
        stream = _hash(
            [
                "watch-stream-v1",
                str(host),
                host_info.st_dev,
                host_info.st_ino,
                str(root),
                root_info.st_dev,
                root_info.st_ino,
                bridge.c["scope"],
                bridge.c["epoch"],
                module,
            ]
        )
        path = directory / (stream + ".json")
        # Keep the grant live through final revalidation and publication. The
        # exclusive cursor lock serializes all sequences for every stream here.
        with _directory_lock(host, shared=True), _directory_lock(directory) as fd:
            if not os.path.samestat(info, os.fstat(fd)):
                raise ValueError
            previous = _watch_file(path, stream)
            if previous is not None and sequence < previous["sequence"]:
                raise ValueError
            view = bridge.project_context()
            if view.get("state") != "read_only" or view.get("module") != module:
                raise ValueError
            observation = _hash([bridge.pin, view])
            if previous is None:
                event = "initial" if sequence == 1 else "gap"
            elif sequence > previous["sequence"]:
                event = "next" if sequence == previous["sequence"] + 1 else "gap"
            elif observation == previous["observation"]:
                event = "repeat"
            else:
                event = "refresh"

            # A repeat is not cached delivery: it still requires an independently
            # reopened grant and a byte-for-byte equal, current live projection.
            fresh = _Bridge(config, bridge.pin)
            if fresh.project_context() != view:
                raise ValueError
            if event != "repeat":
                _watch_publish(
                    directory,
                    fd,
                    path,
                    dict(version=1, stream=stream, sequence=sequence, observation=observation),
                )
            return dict(event=event, sequence=sequence, view=view)
    except Exception:
        raise ValueError("WATCH_UNAVAILABLE") from None
