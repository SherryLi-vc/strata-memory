"""Display only host-approved, version-pinned local Python source landmarks."""

import ast
import hashlib
import keyword
import re

from strata_memory.algorithms.recovery_inputs import _valid_digest

_DECLARATIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _public(value):
    return (
        type(value) is str
        and 1 <= len(value) <= 128
        and value.isascii()
        and all(
            part.isidentifier() and not part.startswith("_") and not keyword.iskeyword(part)
            for part in value.split(".")
        )
        and value.count(".") <= 1
    )


def validate(catalog):
    targets = catalog["landmarks"]
    if type(targets) is not dict or not 1 <= len(targets) <= 16:
        raise ValueError("INVALID_LANDMARK")
    for ref, spec in targets.items():
        if (
            type(ref) is not str
            or ref not in catalog.get("map_refs", ())
            or type(spec) is not dict
            or spec.keys() != {"file", "digest", "symbols"}
            or not _valid_digest(spec["digest"])
        ):
            raise ValueError("INVALID_LANDMARK")
        path, names = spec["file"], spec["symbols"]
        if (
            type(path) is not str
            or len(path) > 256
            or path != catalog["sources"].get(ref)
            or not path.endswith(".py")
            or not path.isascii()
            or not all(part.isidentifier() for part in path[:-3].split("/"))
            or type(names) is not list
            or len(names) > 8
            or not all(map(_public, names))
            or len(set(names)) != len(names)
        ):
            raise ValueError("INVALID_LANDMARK")

    if "call_pairs" in catalog:
        pairs = catalog["call_pairs"]
        if type(pairs) is not list or not 1 <= len(pairs) <= 8:
            raise ValueError("INVALID_CALL")
        for i, pair in enumerate(pairs):
            if (
                type(pair) is not dict
                or pair.keys() != {"caller", "line", "target", "symbol"}
                or any(type(pair[k]) is not str for k in ("caller", "target", "symbol"))
                or pair["caller"] not in targets
                or pair["target"] not in targets
                or type(pair["line"]) is not int
                or not 1 <= pair["line"] <= 262144
                or "." in pair["symbol"]
                or pair["symbol"] not in targets[pair["target"]]["symbols"]
                or pair in pairs[:i]
            ):
                raise ValueError("INVALID_CALL")


def _declaration(body, name):
    # Count direct definitions only. Conditional definitions in the same
    # namespace invalidate a unique match, nested locals are a different scope.
    top = [node for node in body if isinstance(node, _DECLARATIONS) and node.name == name]
    if len(top) != 1:
        return None
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, _DECLARATIONS):
            if node is not top[0] and node.name == name:
                return None
        elif isinstance(node, ast.stmt | ast.ExceptHandler | ast.match_case):
            pending.extend(ast.iter_child_nodes(node))
    return top[0]


def _span(tree, name):
    parent, sep, member = name.partition(".")
    node = _declaration(tree.body, parent)
    if sep:
        node = _declaration(node.body, member) if isinstance(node, ast.ClassDef) else None
    return [node.lineno, node.end_lineno] if node else None


def locate(spec, data, digest, *, parsed=None):
    if spec["digest"] != digest:
        return {"state": "verify"}
    path = spec["file"]
    fallback = dict(state="file", file=path)
    if not data or len(data) > 262144 or b"\0" in data or hashlib.sha256(data).hexdigest() != digest:
        return fallback
    # Never invoke an arbitrary codec named by untrusted project text.
    try:
        source = data.decode("utf-8-sig")
        for line in source.split("\n", 2)[:2]:
            cookie = re.match(r"^[ \t\f]*#.*?coding[:=]\s*([-\w.]+)", line)
            if cookie and cookie[1].lower().replace("_", "-") not in ("utf-8", "utf8"):
                return fallback
        tree = ast.parse(source)
    except SyntaxError as exc:
        if type(exc.lineno) is int and 1 <= exc.lineno <= source.count("\n") + 1:
            return dict(state="syntax", file=path, line=exc.lineno)
        return fallback
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        return fallback
    if parsed is not None:
        parsed.append(tree)
    return dict(state="static", file=path, spans={name: _span(tree, name) for name in spec["symbols"]})


def compare(source, target, line, symbol):
    """Check syntax only. Never infer runtime binding, imports or argument values."""
    fn = _declaration(target.body, symbol)
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.decorator_list:
        return "verify"
    calls = [
        n
        for n in ast.walk(source)
        if isinstance(n, ast.Call) and n.lineno == line and isinstance(n.func, ast.Name) and n.func.id == symbol
    ]
    if len(calls) != 1:
        return "verify"
    call = calls[0]
    if any(isinstance(v, ast.Starred) for v in call.args) or any(k.arg is None for k in call.keywords):
        return "verify"
    args = fn.args
    positional = [v.arg for v in args.posonlyargs + args.args]
    named = {v.arg for v in args.args + args.kwonlyargs}
    all_names = positional + [v.arg for v in args.kwonlyargs] + [v.arg for v in (args.vararg, args.kwarg) if v]
    if len(set(all_names)) != len(all_names):
        return "verify"
    if len(call.args) > len(positional) and args.vararg is None:
        return "too_many_positional"
    assigned = set(positional[: len(call.args)])
    seen = set()
    for kw in call.keywords:
        if kw.arg in seen:
            return "multiple_values"
        seen.add(kw.arg)
        if kw.arg not in named:
            # A positional-only name can also be supplied through **kwargs.
            # That extra keyword never satisfies the positional requirement.
            if args.kwarg is None:
                return "positional_only" if kw.arg in positional else "unexpected_keyword"
            continue
        if kw.arg in assigned:
            return "multiple_values"
        assigned.add(kw.arg)
    required = set(positional[: len(positional) - len(args.defaults)])
    required.update(v.arg for v, d in zip(args.kwonlyargs, args.kw_defaults) if d is None)
    return "shape_matches" if required <= assigned else "missing_required"
