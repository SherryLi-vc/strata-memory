import pytest

from strata_memory.application.host_python import layout, parse


def test_static_only(tmp_path):
    marker = tmp_path / "never"
    rows, partial = parse(
        f"""import x as a, y
def lazy():
    from ..lib import helper as b
open({str(marker)!r},'w')
""".encode()
    )
    assert not partial and not marker.exists()
    assert rows == ((0, "x", ()), (0, "y", ()), (2, "lib", ("helper",)))


@pytest.mark.parametrize(
    "data", [b"import", b"\xff", b"from lib import *", b"import_module('x')", b"import a\n" * 1000, b"x" * 262145]
)
def test_incomplete(data):
    assert parse(data)[1]


@pytest.mark.parametrize("root", ["", "../src", "/src", "src//lib", ".git", "src/", True])
def test_root(root):
    with pytest.raises(ValueError):
        layout(root, {})


@pytest.mark.parametrize("other", ["src/a.py", "src/A/__init__.py", "src/Ａ.py", "src/a/sub.py"])
def test_conflicts(other):
    with pytest.raises(ValueError):
        layout("src", {"one": "src/a.py", "two": other})


def test_packages():
    assert layout("src", {"a": "src/lib/__init__.py", "b": "src/lib/util.py", "c": "other/util.py"}) == (
        {"lib": "a", "lib.util": "b"},
        {"a": ("lib", "lib.__init__"), "b": ("lib.util", "lib.util")},
    )


def test_init_and_cycles():
    import hashlib

    from strata_memory.application.host_python import combine, record

    files = {"a": "pkg/__init__.py", "b": "pkg/b.py", "c": "pkg/c.py", "d": "pkg/d.py"}
    g = {"edges": {}, "partial": []}
    for key, data in zip(files, (b"from . import b", b"from .c import x", b"import pkg.b", b""), strict=True):
        record(g, layout(".", files), key, data, hashlib.sha256(data).hexdigest())
    assert not g["partial"]
    assert combine(dict.fromkeys(files, ()), g) == {"a": ("b",), "b": ("a", "c"), "c": ("a", "b"), "d": ("a",)}
    assert parse(b"# coding: latin-1\nimport example")[1]


def test_prefix_and_schema():
    from strata_memory.algorithms.recovery_inputs import import_edges

    class Impostor(str):
        pass

    modules = {"pkg": "a", "pkg.util": "b", "pkg.services.x": "c", "pkg.services": "d", "pkg.utils": "e"}
    f = import_edges
    assert f(modules, "pkg.services.x", ((2, "", ("util",)), (1, "", ("*",)), (0, "pkg.util", ()))) == ("a", "b", "d")
    assert f(modules, "pkg.services.x", ((3, "pkg", ("util",)),)) == ()
    for item in [
        (0, "", ()),
        (True, "pkg", ()),
        (0, "pkg.", ()),
        (0, Impostor("pkg"), ()),
        (0, "pkg", (Impostor("*"),)),
        (0, "pkg", ("util",) * 1001),
    ]:
        with pytest.raises(ValueError):
            f(modules, "pkg.services.x", (item,))
    with pytest.raises(ValueError):
        f(dict(modules, other="b"), "pkg.services.x", ())


def test_no_graph_truncation():
    from strata_memory.application.host_python import combine

    graph = {str(i): () for i in range(33)}
    with pytest.raises(ValueError):
        combine(graph, {"edges": {k: list(set(graph) - {k}) for k in graph}, "partial": []})


def test_old_edges_not_shown_as_current():
    from strata_memory.application.project_view import _compare

    graph = {"a": (), "b": (), "c": ()}
    common = dict(binding="bound", anchor="base")

    def baseline(digest, edges):
        return dict(
            common,
            marks={k: dict(file=digest if k == "a" else "0" * 64, symbols=None) for k in graph},
            python=dict(partial=[], edges=edges),
        )

    before = baseline("1" * 64, {"b": ["a"], "c": ["b"]})
    now = baseline("2" * 64, {"c": ["b"]})
    current, changes, invalid = _compare(dict(python_root=".", map_refs=list(graph)), before, now, graph)
    assert not current["b"] and "b" not in changes["routes"]
    assert changes["recheck"] == list(invalid) == ["a", "b", "c"]


def _dense(n):
    # Fill independent rows first. Leave a chain spanning the page boundary.
    keys = [f"x{i:03}" for i in range(100)]
    graph = dict.fromkeys(keys, ())
    for key in keys:
        graph[key] = tuple(keys[: min(n, 100)])
        n -= len(graph[key])
    return graph


def test_partitioned_routes():
    from strata_memory.algorithms.recovery_inputs import impact_routes
    from strata_memory.application.host_python import routes

    graph = _dense(998)
    graph.update(x010=("x098", "x099"), x098=("x097",), x099=("x097",), x097=("x010",))
    seed = frozenset(["x097"])
    with pytest.raises(ValueError):
        impact_routes(graph, seed)
    result = routes({"python_root": ".", "python_graph": "partitioned-v1"}, graph, seed)
    assert ("x010", 2, "x098") in result
    assert ("x098", 1, "x097") in result
    assert ("x097", 0, "x097") in result
    assert ("x000", 1, "x097") in result
    assert not any(key == "x050" for key, _, _ in result)


def test_partitioned_limits():
    from strata_memory.application.host_python import routes, version
    from strata_memory.application.project_view import _catalog

    profile = dict(python_root=".", python_graph="partitioned-v1")
    assert version(profile) != version(dict(python_root="."))
    assert len(routes(profile, _dense(4000), frozenset(["x000"]))) == 40
    for graph in [_dense(4001), dict(_dense(1090), x090=("absent",)), dict(_dense(1101), x099=("x010", "x010"))]:
        with pytest.raises(ValueError):
            routes(profile, graph, frozenset())
    for extra in [
        dict(python_graph="partitioned-v1"),
        dict(python_root=".", python_graph=None),
        dict(python_root=".", python_graph="unknown"),
    ]:
        with pytest.raises(ValueError):
            _catalog(dict(module="pkg", sources={"x": "x.py"}, **extra), ("x.py",))
    manual = _dense(1001)
    sources = {k: k + ".py" for k in manual}
    with pytest.raises(ValueError):
        _catalog(
            dict(module="pkg", sources=sources, depends={k: list(v) for k, v in manual.items()}, **profile),
            tuple(sources.values()),
        )


def test_branch_change_does_not_narrow_partial_recheck():
    from strata_memory.application.project_view import _compare

    graph = {"a": (), "b": (), "c": ()}

    def snap(anchor):
        return dict(
            binding="same",
            anchor=anchor,
            marks={k: dict(file=(anchor[0] if k == "a" else "0") * 64, symbols=None) for k in graph},
            python={"partial": ["b"], "edges": {}},
        )

    _, changes, _ = _compare(dict(python_root="."), snap("before"), snap("after"), graph)
    assert changes["state"] == "base_changed"
    assert changes["recheck"] == ["a", "b", "c"]


def test_partitioned_history_and_visibility():
    from strata_memory.application.project_view import _compare, _retest

    graph = _dense(0)
    profile = dict(
        python_root=".",
        python_graph="partitioned-v1",
        sources={k: k + ".py" for k in graph},
        map_refs=["x097", "x010"],
        test_sources={"billing": ["x010"], "other": ["x072"]},
    )

    def snap(value):
        edges = _dense(998)
        edges.update(x010=("x098",), x098=("x097",) if value == "before" else (), x099=("x010", "x098"))
        return dict(
            binding="same",
            anchor="same",
            marks={k: dict(file=(value[0] if k == "x097" else "0") * 64, symbols=None) for k in graph},
            python={"partial": [], "edges": edges},
        )

    current, changes, invalid = _compare(profile, snap("before"), snap("after"), graph)
    assert current["x098"] == ()
    assert "x010" in invalid and "x010" not in changes["routes"]
    assert _retest(profile, ("billing", "other"), changes) == {"billing": "recheck", "other": "no_known_impact"}
