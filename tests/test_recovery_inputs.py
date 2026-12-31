"""Offline engineering recovery. No access to a user's repository."""

import subprocess

import pytest

from strata_memory.algorithms.recovery_inputs import (
    _plan_resume,
    changed_paths,
    classify_replay,
    pack_budget,
)
from strata_memory.algorithms.recovery_optimizer import _Candidate, _Selection


def test_checkpoint_identity():
    key = ("project", "task", "host", "event")
    store = {key: "a" * 64}
    assert classify_replay(store, key, "a" * 64) == "replay"
    assert classify_replay(store, key, "b" * 64) == "conflict"
    for i in range(4):
        assert classify_replay(store, key[:i] + ("other",) + key[i + 1 :], "a" * 64) == "new"
    for bad in (None, "A" * 64, "a" * 63, "a" * 64 + "\n", 3):
        with pytest.raises(ValueError):
            classify_replay({key: bad}, key, "a" * 64)
        with pytest.raises(ValueError):
            classify_replay(store, key, bad)
    for invalid in ((), (" ",) * 4, list(key), (1,) * 4):
        with pytest.raises(ValueError):
            classify_replay(store, invalid, "b" * 64)
    assert store == {key: "a" * 64}


@pytest.mark.parametrize(
    "raw",
    [
        b"A",
        b"M\0",
        b"T\0\0",
        b"D\0/abs\0",
        b"A\0../outside\0",
        b"M\0a/../b\0",
        b"C100\0one\0",
        b"R101\0a\0b\0",
        b"R\0a\0b\0",
        b"R+1\0a\0b\0",
        b"U\0private\0",
        b"D\0bad",
        b"M\0a//b\0",
        b"R0100\0a\0b\0",
        None,
        False,
    ],
)
def test_reject_ambiguous_changes(raw):
    with pytest.raises(ValueError) as exc:
        changed_paths(raw)
    assert "private" not in str(exc.value)


def test_raw_paths():
    assert changed_paths(b"") == ()
    raw = b"A\0tab\t\0M\0tab\t\0T\0\xff\0D\0a\0R094\0old\0new\0C100\0src\0copy\n\0"
    assert changed_paths(raw) == (b"tab\t", b"\xff", b"a", b"old", b"new", b"copy\n")


def test_invalid_selection():
    from dataclasses import replace

    valid = _Selection(True, ("a",), ("a",), 2, (), (), (), "done")
    for bad in (
        dict(cost=True),
        dict(feasible=1),
        dict(feasible=False),
        dict(cost=-1),
        dict(dependency_order=("a", "a")),
        dict(selected_ids=(" ",)),
        dict(selected_ids=("b",)),
        dict(selected_ids=("a", "a")),
    ):
        with pytest.raises(ValueError):
            pack_budget(5, 1, 1, replace(valid, **bad), frozenset({"a"}))
    with pytest.raises(ValueError):
        pack_budget(5, 1, 1, valid, frozenset({"b"}))


def plan(diff=b"", total=8, required=("task",), evidence=None):
    return _plan_resume(
        (
            _Candidate("api", 2, 1, (), (), True),
            _Candidate("task", 3, 1, ("api",), ("resume",), True),
            _Candidate("extra", 1, 1, (), (), True),
        ),
        required=required,
        required_coverage=("resume",),
        conflicts=(),
        total=total,
        envelope=1,
        reserved=1,
        changed=diff,
        evidence={"api": (b"old.py",), "task": (b"task.py",), "extra": (b"extra",)} if evidence is None else evidence,
    )


def test_budget_and_missing_evidence():
    order, remaining = plan()
    assert set(order) == {"api", "task", "extra"} and order.index("api") < order.index("task")
    assert remaining == 0
    assert plan(total=7) == (("api", "task"), 0)
    assert plan(b"D\0extra\0") == (("api", "task"), 1)
    for total in (6, True, -1, 9.0):
        with pytest.raises(ValueError):
            plan(total=total)
    for incomplete in ({}, {"api": ()}, {"extra": (b"/x",)}, {"api": (b"../x",)}):
        with pytest.raises(ValueError):
            plan(evidence=incomplete)


def test_real_git_rename_invalidates_dependent(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=tmp_path)

    git("init", "-q")
    (tmp_path / "old.py").write_text("x = 1\n")
    git("add", "old.py")
    tree = git("write-tree").strip().decode()
    git("mv", "old.py", "new.py")
    raw = git("diff", "--cached", "--name-status", "-z", "-M", tree)
    assert changed_paths(raw) == (b"old.py", b"new.py")
    with pytest.raises(ValueError):
        plan(raw)
    assert git("diff", "--cached", "--name-status", "-z", "-M", tree) == raw


def test_invalid_optimizer_order(monkeypatch):
    import strata_memory.algorithms.recovery_inputs as recovery

    for order in (("task",), ("task", "api")):
        selected = _Selection(True, order, order, 5, ("resume",), (), (), "ok")
        monkeypatch.setattr(recovery, "_select_budget", lambda *a, **k: selected)
        with pytest.raises(ValueError, match="RECOVERY_UNAVAILABLE"):
            plan()


def test_delivery_closure():
    from strata_memory.algorithms.recovery_inputs import verify_delivery_order

    graph = {"a": ("b", "c"), "b": ("d",), "c": ("d",), "d": (), "unused": ()}
    required = frozenset("a")
    assert verify_delivery_order(tuple("dbca"), graph, required)
    for wrong in (("a",), tuple("dbc"), tuple("bdca"), tuple("dbbca"), ("d", [])):
        assert verify_delivery_order(wrong, graph, required) is False
    for bad in (([],), ("x",), ("b", "b"), "b"):
        assert verify_delivery_order(tuple("dbca"), dict(graph, unused=bad), required) is False
    assert verify_delivery_order(tuple("dbca"), dict(graph, d=("a",)), required) is False


def test_failed_action_history():
    from strata_memory.algorithms.recovery_inputs import failed_attempts

    rows = (
        (6, "lint", "dev", "new", "passed"),
        (1, "lint", "dev", "new", "failed"),
        (7, "test", "dev", "new", "reported"),
        (2, "test", "dev", "new", "failed"),
        (4, "test", "dev", "other", "passed"),
        (3, "test", "mac", "new", "passed"),
    )
    assert failed_attempts(rows, "dev", "new") == (("test", 2),)
    assert failed_attempts(rows, "mac", "new") == ()
    for bad in (rows[0], (False, "x", "y", "z", "failed"), (10, "x", "y", "z", []), ("unrelated",)):
        with pytest.raises(ValueError):
            failed_attempts(rows + (bad,), "dev", "new")


def test_fit_variant_complete_costs():
    from strata_memory.algorithms.recovery_inputs import fit_variant

    assert fit_variant(((65537, 1), (1, 6), (65536, 5), (1, 1)), 7, 2) == 2
    assert fit_variant(((8, 8), (5, 10), (4, 9)), 8, 1) == -1
    assert fit_variant(((1, 1),) * 16, 1, 0) == 0
    for costs in ((), [(1, 1)], ((1, 1),) * 17, ((1, 1), (1, True)), ((1, 1), (2**63, 1)), ((0, 1),)):
        with pytest.raises(ValueError, match="^invalid input$"):
            fit_variant(costs, 10, 1)


def test_impact_routes_shortest_cycle_and_validation():
    from strata_memory.algorithms.recovery_inputs import impact_routes

    graph = {"x": ("z", "y"), "y": ("x", "base"), "z": ("base",), "base": (), "lonely": ("lonely",)}
    assert impact_routes(graph, frozenset({"base"})) == (
        ("base", 0, "base"),
        ("x", 2, "y"),
        ("y", 1, "base"),
        ("z", 1, "base"),
    )
    assert impact_routes(graph, frozenset()) == ()
    for g in (
        {},
        {"x": ["x"]},
        {"x": ("x", "x")},
        {"x": ("absent",)},
        {"x": (False,)},
        {str(i): () for i in range(201)},
    ):
        with pytest.raises(ValueError):
            impact_routes(g, frozenset())


def test_verification_hints_private_aliases_and_validation():
    from strata_memory.algorithms.recovery_inputs import verification_hints

    assert verification_hints((("current", ""), ("stale", "ok"), ("unavailable", "ok"), ("disputed", ""))) == (
        True,
        ("ok",),
    )
    assert verification_hints((("current", "ok"),)) == (False, ())
    for bad in ((), (("unknown", "ok"),), (("unavailable", "wrong alias"),), (("current", "ø"),), (("stale", False),)):
        with pytest.raises(ValueError):
            verification_hints(bad)


def test_route_seed_must_be_exact_known_id():
    from strata_memory.algorithms.recovery_inputs import impact_routes

    class Name(str):
        pass

    with pytest.raises(ValueError):
        impact_routes({"api": ()}, frozenset({Name("api")}))


def test_first_current_check():
    from strata_memory.algorithms.recovery_inputs import first_check

    class Mask(str):
        pass

    ready = "ready_for_host_check"
    request = ("z", "a", "b")
    assert first_check(request, {"a": ready, "z": ready, "b": "blocked"}) == ("z", ready)
    assert first_check(request, {"a": "verify", "z": "blocked", "b": ready}) == ("b", ready)
    assert first_check(request, {"a": "verify", "z": "blocked", "b": "blocked"}) == ("a", "verify")
    assert first_check(request, dict.fromkeys(request, "blocked")) == ("z", "blocked")
    for states in (
        {"z": ready, "a": "unknown", "b": "blocked"},
        {"z": ready, "a": "verify", "b": Mask("blocked")},
        {Mask("z"): ready, "a": "verify", "b": "blocked"},
        {"z": ready},
        dict.fromkeys((*request, "extra"), ready),
    ):
        with pytest.raises(ValueError):
            first_check(request, states)
    for order in (
        (),
        list(request),
        ("z", Mask("a"), "b"),
        ("a", "a", "b"),
        (" ",),
        ("a" * 65,),
        tuple(map(str, range(201))),
    ):
        with pytest.raises(ValueError):
            first_check(order, dict.fromkeys(order, ready))


def test_first_check_rejects_key_before_set_comparison():
    from strata_memory.algorithms.recovery_inputs import first_check

    class NotPlain(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise AssertionError("unexpected comparison")

    with pytest.raises(ValueError, match="invalid input"):
        first_check(("build",), {NotPlain("build"): "verify"})


def test_retest_priority():
    from strata_memory.algorithms.recovery_inputs import retest_order

    rows = (
        ("last", "unknown", "unknown", "no_known_impact"),
        ("skip", "passed", "failed", "recheck"),
        ("z", "unknown", "unknown", "recheck"),
        ("maybe", "unknown", "passed", "unknown"),
        ("a", "unknown", "passed", "recheck"),
        ("prior", "unknown", "failed", "unknown"),
        ("now", "failed", "failed", "recheck"),
    )
    assert retest_order(rows) == (
        ("now", "review_failure"),
        ("prior", "prior_failure"),
        ("z", "affected"),
        ("a", "affected"),
        ("maybe", "unmapped"),
        ("last", "no_known_impact"),
    )
    assert retest_order((rows[1],)) == ()

    class Poison(str):
        def __eq__(self, other):
            pytest.fail("compared non-literal")

    for bad in (
        (),
        rows + rows,
        [rows[0]],
        (("a/b", *rows[0][1:]),),
        (("b", "unknown", "x", "unknown"),),
        ((Poison("x"), *rows[0][1:]),),
        (("bad", Poison("unknown"), "failed", "unknown"),),
        tuple((str(n), *rows[1][1:]) for n in range(65)),
    ):
        with pytest.raises(ValueError):
            retest_order(bad)


def test_check_mapping():
    from strata_memory.algorithms.recovery_inputs import check_mapping

    labels = tuple(map(str, range(200)))
    assert check_mapping((), ()) == ()
    assert check_mapping(
        ("c", "b", "a", "d"), (("passed", ("a", "b", "c", "extra")), ("failed", ("a",)), ("unknown", ("a", "b")))
    ) == (("a", "mapped_failure"), ("b", "mapped_pending"), ("c", "mapped_pass"), ("d", "unmapped"))
    checks = (("passed", labels),) * 5
    assert len(check_mapping(labels, checks)) == 200

    class Bad(str):
        def __hash__(self):
            raise AssertionError

    for row in [
        ((), checks + (("passed", ("x",)),)),
        (("a", "a"), ()),
        ((), (("passed", ("a", "a")),)),
        ((), ((Bad("passed"), ()),)),
        ((Bad("x"),), ()),
        ((), (("passed", ()),) * 65),
        (("bad/",), ()),
    ]:
        with pytest.raises(ValueError):
            check_mapping(*row)
