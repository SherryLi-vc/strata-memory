"""Static Python hints from authorized bytes only. No imports of project code."""

import ast
import hashlib
import re
import unicodedata

from strata_memory.algorithms.recovery_inputs import affected_ids


def partitioned(catalog):
    if "python_graph" not in catalog:
        return False
    if (
        "python_root" not in catalog
        or type(catalog["python_graph"]) is not str
        or catalog["python_graph"] != "partitioned-v1"
    ):
        raise ValueError("INVALID_PYTHON_GRAPH")
    return True


def version(catalog):
    if partitioned(catalog):
        return [["python-partitioned-v1", catalog["python_root"]]]
    # Do not change historical hashes when the extractor is off.
    return [["python-static-v1", catalog["python_root"]]] if "python_root" in catalog else []


def layout(root, sources):
    if type(root) is not str or not root or "\\" in root or "\0" in root:
        raise ValueError("INVALID_PYTHON_ROOT")
    if root != "." and any(p.casefold() in ("", ".", "..", ".git") for p in root.split("/")):
        raise ValueError("INVALID_PYTHON_ROOT")
    prefix = "" if root == "." else root + "/"
    modules, owners, seen = {}, {}, {}
    for ref, path in sources.items():
        if not path.endswith(".py") or not path.startswith(prefix):
            continue
        parts = path[len(prefix) : -3].split("/")
        package = parts[-1] == "__init__"
        if package:
            parts.pop()
        if not parts or not all(p.isidentifier() for p in parts):
            continue
        name = unicodedata.normalize("NFKC", ".".join(parts))
        owner = name + ".__init__" if package else name
        if len(owner) > 256:
            continue
        key = name.casefold()
        if key in seen:
            raise ValueError("AMBIGUOUS_MODULE")
        seen[key] = package
        modules[name] = ref
        owners[ref] = (name, owner)
    for key, package in seen.items():
        if not package and any(k.startswith(key + ".") for k in seen):
            raise ValueError("AMBIGUOUS_MODULE")
    return modules, owners


def parse(data):
    if not data or len(data) > 262144:
        return (), True
    for line in data.split(b"\n", 2)[:2]:
        cookie = re.match(rb"^[ \t\f]*#.*?coding[:=]\s*([-\w.]+)", line)
        if cookie and cookie[1].lower().replace(b"_", b"-") not in (b"utf-8", b"utf8"):
            return (), True
    try:
        tree = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, UnicodeError, ValueError, RecursionError, OverflowError):
        return (), True
    rows = []
    partial = False
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            rows.extend((0, alias.name, ()) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names = tuple(alias.name for alias in node.names)
            count += len(names)
            partial |= "*" in names
            rows.append((node.level, node.module or "", names))
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            partial |= name in ("__import__", "import_module", "exec", "eval")
        if len(rows) > 999 or count > 1000:
            return (), True
    return tuple(rows), partial


def record(index, structure, ref, data, digest):
    from strata_memory.algorithms.recovery_inputs import import_edges

    modules, owners = structure
    if ref not in owners:
        index["partial"].append(ref)
        return
    name, owner = owners[ref]
    if owner != name:
        # An initializer's parent package is the package itself.
        modules = modules.copy()
        del modules[name]
        modules[owner] = ref
    # Capture is empty for both a zero-length file and a file over the cap.
    rows, partial = ((), False) if digest == hashlib.sha256(b"").hexdigest() else parse(data)
    if any(level > owner.count(".") or level > 128 or len(base) > 256 for level, base, _ in rows):
        rows, partial = (), True
    if partial:
        index["partial"].append(ref)
    edges = import_edges(modules, owner, ((0, owner, ()), *rows))
    index["edges"][ref] = list(edges)


def routes(catalog, graph, changed):
    from strata_memory.algorithms.recovery_inputs import _walk_routes, impact_routes

    if not partitioned(catalog):
        return impact_routes(graph, changed)
    if (
        type(graph) is not dict
        or not 1 <= len(graph) <= 200
        or any(type(k) is not str or not k.strip() or len(k) > 64 for k in graph)
    ):
        raise ValueError("INVALID_GRAPH")
    # Keep the whole node set on every page. Check duplicate edges before
    # splitting a row, then run one traversal across all validated pages.
    batch = dict.fromkeys(graph, ())
    total = 0
    for node in sorted(graph):
        row = graph[node]
        if (
            type(row) is not tuple
            or len(row) > len(graph)
            or any(type(k) is not str for k in row)
            or len(set(row)) != len(row)
            or total + len(row) > 4000
        ):
            raise ValueError("INVALID_GRAPH")
        size = 1000 - total % 1000
        batch[node] = row[:size]
        if len(row) >= size:
            affected_ids(batch, frozenset())
            batch = dict.fromkeys(graph, ())
            batch[node] = row[size:]
        total += len(row)
    affected_ids(batch, changed)
    return _walk_routes(graph, changed)


def affected(catalog, graph, changed):
    if not partitioned(catalog):
        return affected_ids(graph, changed)
    return tuple(k for k, _, _ in routes(catalog, graph, changed))


def combine(graph, index, *, catalog=None):
    if not index["edges"].keys() <= graph.keys() or not set(index["partial"]) <= graph.keys():
        raise ValueError("INVALID_INDEX")
    result = {ref: tuple(sorted(set(edges).union(index["edges"].get(ref, ())))) for ref, edges in graph.items()}
    affected(catalog if catalog is not None else {}, result, frozenset())
    return result
