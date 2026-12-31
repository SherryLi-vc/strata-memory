from pathlib import Path

import pytest

from strata_memory.application.host_trace import compile_chains
from strata_memory.application.project_view import _catalog
from strata_memory.ops import handoff
from tests.test_handoff_changes import git
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_impact import add_source

# UX-POLICY-53: the real engine fixture is bound into this module now, so the later JOIN
# test can use the real trace setup here without any new import at that stage.
from tests.test_host_release import trace_pin as trace_pin


def mapping(*names):
    return [arg for ref in names for arg in ("--map-ref", ref)]


@pytest.fixture
def traced(args):
    root = Path(args[2])
    for alias, suffix in (
        ("req", ".md"),
        ("plan", ".md"),
        ("checks", ".py"),
        ("other", ".py"),
        ("separate", ".md"),
        ("otherplan", ".md"),
        ("spec", ".py"),
    ):
        add_source(args, alias + suffix, alias, "pass\n")
    git(root, "commit", "-qm", "register")
    args.extend(["--trace", "req:plan:api:checks", "--trace", "separate:otherplan:other:spec"])
    return args


@pytest.mark.parametrize(
    "bad", ["req:plan:api", "req:plan:api:missing", "req:plan:api:api", "req:plan:api:checks", "plan:req:api:checks"]
)
def test_invalid(traced, bad):
    with pytest.raises(ValueError):
        run(*traced, "--trace", bad)
    assert not Path(traced[4]).exists()


def test_tamper():
    sources = dict(zip("abcdef", "123456", strict=True))
    chains = [list("abcd"), list("efcd")]
    edges = compile_chains(chains, sources)
    assert edges == {"b": ["a"], "c": ["b", "f"], "d": ["c"], "f": ["e"]}
    edges["c"].remove("b")
    with pytest.raises(ValueError):
        _catalog(dict(module="m", sources=sources, depends=edges, trace_chains=chains), tuple(sources.values()))


@pytest.mark.parametrize("committed,project", [(True, True), (False, False)])
def test_selective(traced, monkeypatch, committed, project):
    labels = mapping("req", "plan", "api", "checks", "separate", "otherplan", "other", "spec")
    path = run(*traced, *labels)["session"]
    root = Path(traced[2])
    (root / "req.md").write_text("new condition\n")
    if committed:
        git(root, "commit", "-qm", "updated", "--", "req.md")
    receipt = run("changes", "--session", path)
    report = receipt["changes"]
    assert report["direct"] == ["req"] and set(report["recheck"]) == {"api", "req", "checks", "plan"}
    assert {r["test"]: r["check"] for r in report["trace_reviews"]} == {
        "checks": "retest",
        "spec": "no_registered_change",
    }
    assert report["routes"]["checks"]["distance"] == 3
    next_session = run(
        "next",
        "--session",
        path,
        "--approve-transfer",
        "--refresh-sha256",
        receipt["review_sha256"],
        *(labels if project else mapping("req", "checks")),
    )["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    for host in ("codex", "claude-code"):
        blocks = run(
            "inspect", "--host", host, "--session", next_session, "--o200k-file", next_session, "--total", "32000"
        )["packet"]["blocks"]
        old = blocks["previous_change"]["changes"]
        assert old["recheck"] == report["recheck"]
        if project:
            assert old["trace_reviews"] == report["trace_reviews"]
        else:
            assert "trace_reviews" not in str(blocks) and "checks" not in old["routes"]
    assert (root / "main.py").read_text().startswith("# ongoing work")


def test_imported_prerequisite(traced):
    root = Path(traced[2])
    add_source(traced, "support.py", "lib", "pass\n")
    (root / "main.py").write_text("import support\n")
    session = run(*traced, "--python-root", ".", *mapping("req", "plan", "api", "checks"))["session"]
    (root / "support.py").write_text("def extra(): pass\n")
    change = run("changes", "--session", session)["changes"]
    assert set(change["recheck"]) == {"lib", "api", "checks"}
    assert change["trace_reviews"][0]["check"] == "retest"


def test_decision_link_does_not_certify_validation(traced):
    import hashlib

    root = Path(traced[2])
    add_source(traced, "adr.md", "adr", "before")
    traced[traced.index("req:plan:api:checks")] = "req:plan:adr:api:checks"
    session = run(*traced, *mapping("req", "plan", "adr", "api", "checks"))["session"]
    (root / "adr.md").write_text("draft")
    review = run("changes", "--session", session)
    changes = review["changes"]
    assert set(changes["recheck"]) == {"adr", "api", "checks"}
    (row,) = changes["trace_reviews"]
    assert row["adr"] == "adr" and row["basis"] == "operator_declared" and row["check"] == "retest"
    snap = changes["trace_snapshot"]
    assert snap["head"] == review["head"] and snap["validation"] == "unknown"
    assert snap["worktree_sha256"]["adr"] == hashlib.sha256(b"draft").hexdigest()
    assert set(snap["worktree_sha256"]) == {"req", "plan", "adr", "api", "checks"}


# UX-TRACE-26: local view of one pinned requirement chain from host_release (solo).

UNAVAILABLE = dict(status="unavailable", chains=[])
COMMIT = "a" * 40


class StrSubclass(str):
    pass


def pinned(chains=None, epoch=7):
    chains = [["req", "plan", "api", "checks"], ["req", "plan", "adr", "api", "checks"]] if chains is None else chains
    aliases = list(dict.fromkeys(ref for chain in chains for ref in chain))
    citations = {alias: dict(commit=COMMIT, line=i + 1, section_sha256=f"{i:064x}") for i, alias in enumerate(aliases)}
    return dict(epoch=epoch, chains=chains, citations=citations)


def fake_verify(monkeypatch, reply=None, error=None):
    from strata_memory.application import host_release

    calls = []

    def engine(*, root, path, scope, current):
        calls.append(dict(root=root, path=path, scope=scope, current=current))
        if error is not None:
            raise error
        return reply

    # The upstream engine is absent until merge, so install it without raising.
    monkeypatch.setattr(host_release, "verify_trace", engine, raising=False)
    return calls


def inspect(requirement):
    from pathlib import Path

    from strata_memory.application.host_trace import inspect_trace

    return inspect_trace(
        root=Path("/operator/root"),
        path=Path("/private/trace.json"),
        scope=object(),
        current=lambda: None,
        requirement=requirement,
    )


def citation(ref, line):
    return dict(ref=ref, commit=COMMIT, line=line, section_sha256=f"{line - 1:064x}")


def test_inspect_trace_verified_exact_shape_and_passthrough(monkeypatch):
    import copy
    import json

    from strata_memory.application.host_trace import inspect_trace

    reply = pinned()
    before = copy.deepcopy(reply)
    # The first four kwargs are handed over untouched; current is never called here.
    sentinels = dict(root=object(), path=object(), scope=object(), current=lambda: pytest.fail("current invoked"))
    calls = fake_verify(monkeypatch, reply=reply)
    result = inspect_trace(**sentinels, requirement="req")
    assert result == dict(
        status="verified",
        epoch=7,
        historical_approval="unknown",
        test_result="unknown",
        chains=[
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "adr": citation("adr", 5),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
        ],
    )
    assert list(result) == ["status", "epoch", "historical_approval", "test_result", "chains"]
    assert list(result["chains"][0]) == ["requirement", "design", "code", "test"]
    assert list(result["chains"][1]) == ["requirement", "design", "adr", "code", "test"]
    assert list(result["chains"][0]["test"]) == ["ref", "commit", "line", "section_sha256"]
    assert json.loads(json.dumps(result)) == result and reply == before
    assert calls == [sentinels] and all(calls[0][k] is sentinels[k] for k in sentinels)
    # Each call performs a fresh lookup; nothing is reused.
    assert inspect_trace(**sentinels, requirement="req") == result and len(calls) == 2


def test_inspect_trace_filters_by_exact_first_alias_in_file_order(monkeypatch):
    calls = fake_verify(
        monkeypatch, reply=pinned([["other", "plan", "api", "checks"], ["req", "plan", "adr", "api", "checks"]])
    )
    (row,) = inspect("req")["chains"]
    assert list(row) == ["requirement", "design", "adr", "code", "test"] and row["requirement"]["ref"] == "req"
    (row,) = inspect("other")["chains"]
    assert list(row) == ["requirement", "design", "code", "test"] and row["code"]["ref"] == "api"
    assert inspect("plan") == UNAVAILABLE and inspect("adr") == UNAVAILABLE and inspect("ghost") == UNAVAILABLE
    assert len(calls) == 5
    # Alias characters and bounds pass through; several chains may share one requirement.
    wide = "a-b_c9"
    reply = pinned([[wide, "plan", "api", "checks"], [wide, "plan", "adr", "api", "checks"]], epoch=2**63 - 1)
    reply["citations"]["api"]["line"] = 2**31 - 1
    fake_verify(monkeypatch, reply=reply)
    result = inspect(wide)
    assert result["epoch"] == 2**63 - 1 and len(result["chains"]) == 2
    # The wide alias is the requirement; the code role is still the shared api alias.
    assert result["chains"][0]["requirement"]["ref"] == wide
    assert result["chains"][0]["code"]["ref"] == "api" and result["chains"][0]["code"]["line"] == 2**31 - 1
    assert inspect("api") == UNAVAILABLE


def test_inspect_trace_missing_engine_is_unavailable(monkeypatch):
    from strata_memory.application import host_release

    monkeypatch.delattr(host_release, "verify_trace", raising=False)
    assert inspect("req") == UNAVAILABLE
    for broken in (None, "verify_trace", 3, ("a", 1)):
        monkeypatch.setattr(host_release, "verify_trace", broken, raising=False)
        assert inspect("req") == UNAVAILABLE
    fake_verify(monkeypatch, reply=pinned())
    assert inspect("req")["status"] == "verified"


def test_inspect_trace_refusal_is_unavailable_but_cleanup_failures_propagate(monkeypatch):
    import json

    from strata_memory.algorithms import evidence

    class Refusal(ValueError):
        pass

    for error in (ValueError("TRACE_UNAVAILABLE"), Refusal("secret /tmp/trace.json"), ValueError()):
        fake_verify(monkeypatch, error=error)
        result = inspect("req")
        assert result == UNAVAILABLE and "secret" not in json.dumps(result)
    for error in (
        evidence._CleanupFailure(),
        RuntimeError("secret cleanup"),
        OSError("secret disk"),
        TypeError("secret"),
        KeyError("secret"),
        StopIteration,
    ):
        fake_verify(monkeypatch, error=error)
        # Entries are either instances or classes; both must propagate unchanged.
        with pytest.raises(error if isinstance(error, type) else type(error)):
            inspect("req")


def _malformed(case):
    reply = pinned()
    citations = reply["citations"]
    if case == "list":
        reply = []
    if case == "extra_key":
        reply["text"] = "private body"
    if case == "missing_key":
        del reply["citations"]
    if case == "epoch_bool":
        reply["epoch"] = True
    if case == "epoch_zero":
        reply["epoch"] = 0
    if case == "epoch_big":
        reply["epoch"] = 2**63
    if case == "epoch_str":
        reply["epoch"] = "7"
    if case == "epoch_float":
        reply["epoch"] = 7.0
    if case == "chains_empty":
        reply["chains"] = []
    if case == "chains_9":
        reply = pinned([[f"r{i}", "plan", "api", "checks"] for i in range(9)])
    if case == "chains_tuple":
        reply["chains"] = tuple(reply["chains"])
    if case == "chain_tuple":
        reply["chains"][0] = tuple(reply["chains"][0])
    if case == "chain_len3":
        reply["chains"][0] = reply["chains"][0][:3]
    if case == "chain_len6":
        reply["chains"][0] = ["req", "plan", "adr", "api", "checks", "extra"]
    if case == "ref_not_cited":
        reply["chains"][0] = ["ghost", "plan", "api", "checks"]
    if case == "citation_unreferenced":
        citations["extra"] = dict(commit=COMMIT, line=9, section_sha256=f"{8:064x}")
    if case == "citations_13":
        reply = pinned(
            [
                ["r0", "r1", "r2", "r3"],
                ["r4", "r5", "r6", "r7"],
                ["r8", "r9", "r10", "r11"],
                ["r12", "r1", "r6", "r3"],
            ]
        )
    if case == "citation_missing_key":
        del citations["req"]["line"]
    if case == "citation_extra_key":
        citations["req"]["blob"] = "x"
    if case == "citation_list":
        citations["req"] = [COMMIT, 1, f"{0:064x}"]
    if case == "commit_upper":
        citations["req"]["commit"] = "A" * 40
    if case == "commit_short":
        citations["req"]["commit"] = "a" * 39
    if case == "commit_split":
        citations["plan"]["commit"] = "b" * 40
    if case == "line_zero":
        citations["api"]["line"] = 0
    if case == "line_bool":
        citations["api"]["line"] = True
    if case == "line_big":
        citations["api"]["line"] = 2**31
    if case == "line_str":
        citations["api"]["line"] = "3"
    if case == "digest_upper":
        citations["checks"]["section_sha256"] = "B" * 64
    if case == "digest_short":
        citations["checks"]["section_sha256"] = "a" * 63
    if case == "digest_subclass":
        citations["checks"]["section_sha256"] = StrSubclass("a" * 64)
    if case == "alias_upper":
        reply["chains"][0][0] = "Req"
    if case == "alias_dotted":
        reply["chains"][0][0] = "re.q"
    if case == "alias_subclass":
        reply["chains"][0][0] = StrSubclass("req")
    if case == "alias_int":
        reply["chains"][0][0] = 1
    if case == "role_conflict":
        reply["chains"] = [["req", "plan", "api", "checks"], ["plan", "req", "api", "checks"]]
    if case == "duplicate_chain":
        reply["chains"] = [reply["chains"][0], list(reply["chains"][0])]
    if case == "citations_tuple":
        reply["citations"] = list(citations.items())
    if case == "citations_list":
        reply["citations"] = []
    if case == "citations_int_key":
        reply["citations"] = {1: citations["req"], **dict(list(citations.items())[1:])}
    return reply


@pytest.mark.parametrize(
    "case",
    [
        "list",
        "extra_key",
        "missing_key",
        "epoch_bool",
        "epoch_zero",
        "epoch_big",
        "epoch_str",
        "epoch_float",
        "chains_empty",
        "chains_9",
        "chains_tuple",
        "chain_tuple",
        "chain_len3",
        "chain_len6",
        "ref_not_cited",
        "citation_unreferenced",
        "citations_13",
        "citation_missing_key",
        "citation_extra_key",
        "citation_list",
        "commit_upper",
        "commit_short",
        "commit_split",
        "line_zero",
        "line_bool",
        "line_big",
        "line_str",
        "digest_upper",
        "digest_short",
        "digest_subclass",
        "alias_upper",
        "alias_dotted",
        "alias_subclass",
        "alias_int",
        "role_conflict",
        "duplicate_chain",
        "citations_tuple",
        "citations_list",
        "citations_int_key",
    ],
)
def test_inspect_trace_malformed_reply_is_unavailable(monkeypatch, case):
    import json

    fake_verify(monkeypatch, reply=_malformed(case))
    result = inspect("req")
    assert result == UNAVAILABLE and "private" not in json.dumps(result)


def test_inspect_trace_invalid_requirement_refused_before_lookup(monkeypatch):
    calls = fake_verify(monkeypatch, reply=pinned())
    # [a-z][a-z0-9_-]{0,47}: 48 characters are still a strict alias, 49 are not.
    for bad in ("", "Req", "1abc", "a" * 49, "a b", "a.b", "a/b", "a\n", "é", None, 3, b"req", ["req"]):
        with pytest.raises(ValueError, match="TRACE_INPUT"):
            inspect(bad)
    with pytest.raises(ValueError, match="TRACE_INPUT"):
        inspect(StrSubclass("req"))
    assert calls == []
    # A 48-character alias is accepted as input and reaches the engine; it simply matches nothing.
    assert inspect("a" * 48) == UNAVAILABLE and len(calls) == 1


# UX-TRACE-44: a trusted controller-supplied rollback floor on inspect_trace.
# The floor is a caller-supplied lower bound for the same scoped local chain;
# it is never a grant, a persistent watermark or a record of historical approval.


def test_inspect_trace_minimum_floor_default_and_lower_floors_keep_exact_projection(monkeypatch):
    import json

    from strata_memory.application.host_trace import inspect_trace

    sentinels = dict(root=object(), path=object(), scope=object(), current=lambda: pytest.fail("current invoked"))
    calls = fake_verify(monkeypatch, reply=pinned())
    expected = dict(
        status="verified",
        epoch=7,
        historical_approval="unknown",
        test_result="unknown",
        chains=[
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "adr": citation("adr", 5),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
        ],
    )
    # Without a floor the default is 1: the reply is projected exactly as before.
    assert inspect_trace(**sentinels, requirement="req") == expected
    # Equality verifies, and so does any lower floor. The floor never appears in the reply.
    for floor in (1, 2, 6, 7):
        result = inspect_trace(**sentinels, requirement="req", minimum_epoch=floor)
        assert result == expected and list(result) == list(expected)
        assert json.loads(json.dumps(result)) == result
        assert "minimum" not in json.dumps(result)
    # Each call is a fresh lookup handed the same four kwargs; the floor is not forwarded.
    assert len(calls) == 5 and all(call.keys() == {"root", "path", "scope", "current"} for call in calls)
    assert all(call[k] is sentinels[k] for call in calls for k in sentinels)


def test_inspect_trace_minimum_floor_hides_lower_epoch_but_not_equal_or_newer(monkeypatch):
    import json

    from strata_memory.application.host_trace import inspect_trace

    def floored(floor, requirement="req"):
        return inspect_trace(
            root=Path("/operator/root"),
            path=Path("/private/trace.json"),
            scope=object(),
            current=lambda: None,
            requirement=requirement,
            minimum_epoch=floor,
        )

    calls = fake_verify(monkeypatch, reply=pinned(epoch=7))
    # A valid reply below the floor returns the existing unavailable shape, even if valid internally.
    for floor in (8, 9, 2**63 - 1):
        result = floored(floor)
        assert result == UNAVAILABLE and list(result) == ["status", "chains"]
        assert "epoch" not in json.dumps(result)
    # The engine still ran for every hidden reply: the floor never skips the lookup or its cleanup.
    assert len(calls) == 3
    # Monotonic boundary around the reply epoch: floors 1..7 verify, 8 hides.
    statuses = [floored(floor)["status"] for floor in range(1, 9)]
    assert statuses == ["verified"] * 7 + ["unavailable"]
    assert len(calls) == 11
    verified = floored(7)
    assert verified["status"] == "verified" and verified["epoch"] == 7
    assert verified["historical_approval"] == "unknown" and verified["test_result"] == "unknown"
    assert len(calls) == 12
    # The newest reply epoch still verifies at the largest floor; nothing above that floor exists.
    fake_verify(monkeypatch, reply=pinned(epoch=2**63 - 1))
    newest = floored(2**63 - 1)
    assert newest["status"] == "verified" and newest["epoch"] == 2**63 - 1 and len(newest["chains"]) == 2
    assert floored(1)["epoch"] == 2**63 - 1
    # The floor is not a requirement: a non-requirement alias stays unavailable at any floor.
    for floor in (1, 7, 8):
        assert floored(floor, "plan") == UNAVAILABLE
    assert floored(7, "ghost") == UNAVAILABLE


def test_inspect_trace_minimum_floor_malformed_refused_before_engine(monkeypatch):
    import enum

    from strata_memory.application.host_trace import inspect_trace

    def floored(floor, requirement="req"):
        return inspect_trace(
            root=Path("/operator/root"),
            path=Path("/private/trace.json"),
            scope=object(),
            current=lambda: None,
            requirement=requirement,
            minimum_epoch=floor,
        )

    class IntSubclass(int):
        pass

    class Flag(enum.IntEnum):
        ONE = 1

    calls = fake_verify(monkeypatch, reply=pinned())
    # Exact plain int in [1, 2**63-1]: bool, float, str, bytes, subclasses and out-of-range are refused.
    for bad in (
        True,
        False,
        0,
        -1,
        2**63,
        7.0,
        1.0,
        "7",
        None,
        1j,
        IntSubclass(7),
        Flag.ONE,
        [7],
        (7,),
        b"7",
        {7},
    ):
        with pytest.raises(ValueError, match="TRACE_INPUT"):
            floored(bad)
        # A malformed floor is refused even when the requirement is also malformed.
        with pytest.raises(ValueError, match="TRACE_INPUT"):
            floored(bad, "Req")
    assert calls == []
    # Both boundaries are exact plain ints and reach the engine unchanged.
    assert floored(1) == dict(
        status="verified",
        epoch=7,
        historical_approval="unknown",
        test_result="unknown",
        chains=[
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
            {
                "requirement": citation("req", 1),
                "design": citation("plan", 2),
                "adr": citation("adr", 5),
                "code": citation("api", 3),
                "test": citation("checks", 4),
            },
        ],
    )
    assert floored(2**63 - 1) == UNAVAILABLE
    assert len(calls) == 2
    # The floor is keyword-only: a positional value is a caller error, not an engine lookup.
    with pytest.raises(TypeError):
        inspect_trace(object(), object(), object(), lambda: None, "req", 1)
    assert len(calls) == 2


def test_inspect_trace_minimum_floor_keeps_refusal_and_cleanup_failure_semantics(monkeypatch):
    from strata_memory.algorithms import evidence
    from strata_memory.application import host_release
    from strata_memory.application.host_trace import inspect_trace

    def floored(floor, requirement="req"):
        return inspect_trace(
            root=Path("/operator/root"),
            path=Path("/private/trace.json"),
            scope=object(),
            current=lambda: None,
            requirement=requirement,
            minimum_epoch=floor,
        )

    class Refusal(ValueError):
        pass

    for floor in (1, 7, 8, 2**63 - 1):
        # A refusal or a malformed reply is unavailable under every floor.
        for error in (ValueError("TRACE_UNAVAILABLE"), Refusal("secret /tmp/trace.json"), ValueError()):
            fake_verify(monkeypatch, error=error)
            assert floored(floor) == UNAVAILABLE
        for case in ("epoch_zero", "epoch_big", "commit_split", "extra_key"):
            fake_verify(monkeypatch, reply=_malformed(case))
            assert floored(floor) == UNAVAILABLE
        # Cleanup failures and other errors propagate unchanged; the floor never swallows them.
        for error in (
            evidence._CleanupFailure(),
            RuntimeError("secret cleanup"),
            OSError("secret disk"),
            TypeError("secret"),
            KeyError("secret"),
            StopIteration,
        ):
            fake_verify(monkeypatch, error=error)
            with pytest.raises(error if isinstance(error, type) else type(error)):
                floored(floor)
    # A missing or broken engine is unavailable regardless of the floor.
    monkeypatch.delattr(host_release, "verify_trace", raising=False)
    for floor in (1, 7, 2**63 - 1):
        assert floored(floor) == UNAVAILABLE
    for broken in (None, "verify_trace", 3, ("a", 1)):
        monkeypatch.setattr(host_release, "verify_trace", broken, raising=False)
        assert floored(8) == UNAVAILABLE
    # A malformed requirement is still refused first, under any floor.
    fake_verify(monkeypatch, reply=pinned())
    for floor in (1, 8):
        with pytest.raises(ValueError, match="TRACE_INPUT"):
            floored(floor, "a.b")
    assert floored(7) != UNAVAILABLE and floored(8) == UNAVAILABLE


# JOIN-26: the real local engine, private file and disposable Git behind inspect_trace.
# Nothing is patched: every reply comes from host_release.verify_trace itself.


def test_join26_trace(traced):
    import hashlib
    import json
    import subprocess
    from dataclasses import asdict

    from strata_memory.algorithms import contracts
    from strata_memory.application.host_trace import inspect_trace

    def sha(data):
        return hashlib.sha256(data).hexdigest()

    def git_bytes(*cmd):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *cmd], cwd=root
        )

    def selected(data):
        # The first line exactly as the fixture loader selects it, terminator included when present.
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        return lines[0] + (b"\n" if len(lines) > 1 or data.endswith(b"\n") else b"")

    root = Path(traced[2]).resolve()
    documents = {"req": "req.md", "plan": "plan.md", "api": "main.py", "checks": "checks.py"}
    commit = git_bytes("rev-parse", "HEAD").decode().strip()
    # Historical bytes come from the fixed commit, never from the worktree.
    original = {alias: git_bytes("show", f"{commit}:{name}") for alias, name in documents.items()}
    assert original["api"] == b"def sample(): pass" and original["checks"] == b"pass\n"
    # The fixture repository really is dirty: the worktree differs from the cited commit.
    assert (root / "main.py").read_bytes() == b"# ongoing work\ndef sample(): pass" != original["api"]

    entries = {
        alias: dict(
            author="owner",
            reviewer="peer",
            evidence=dict(
                repository_id="repo",
                document_id=alias,
                path=name,
                commit_algorithm="sha1",
                commit=commit,
                approval_ref="private-review",
                section_sha256=sha(selected(original[alias])),
                section=dict(kind="line_range", start_line=1, end_line=1, blob_sha256=sha(original[alias])),
            ),
        )
        for alias, name in documents.items()
    }
    scope = contracts.Scope("tenant", "user", "binding", "demo", "space", "demo")
    obj = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        purpose="trace",
        epoch=7,
        repository_id="repo",
        expires_at="2099-01-01T00:00:00Z",
        entries=entries,
        chains=[["req", "plan", "api", "checks"]],
    )
    # An independent private directory outside the repository; the file is sealed at mode 0600.
    private = Path(traced[4]).parent.parent / "join26"
    private.mkdir(mode=0o700)
    path = private.resolve() / "trace.json"
    assert not path.is_relative_to(root)
    live = [None]

    def seal(epoch, reviewer):
        obj["epoch"] = epoch
        for row in entries.values():
            row["reviewer"] = reviewer
        data = json.dumps(obj).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        assert path.stat().st_mode & 0o777 == 0o600
        live[0] = (epoch, sha(data), ("owner", "peer"))
        return live[0]

    def inspect():
        # The pin is a live, revocable callable; it is never read from the author file.
        return inspect_trace(root=root, path=path, scope=scope, current=lambda: live[0], requirement="req")

    citation = {
        alias: dict(ref=alias, commit=commit, line=1, section_sha256=sha(selected(original[alias])))
        for alias in documents
    }
    expected = dict(
        status="verified",
        epoch=7,
        historical_approval="unknown",
        test_result="unknown",
        chains=[
            dict(
                requirement=citation["req"],
                design=citation["plan"],
                code=citation["api"],
                test=citation["checks"],
            )
        ],
    )
    seal(7, "peer")
    result = inspect()
    assert result["status"] == "verified"
    assert result == expected
    (chain,) = result["chains"]
    # The test citation is the committed checks.py line; the code citation is the original main.py bytes.
    assert chain["test"]["section_sha256"] == sha(b"pass\n")
    assert chain["code"]["section_sha256"] == sha(b"def sample(): pass")
    assert str(root) not in json.dumps(result) and "ongoing work" not in json.dumps(result)

    # Advancing HEAD and dirtying the worktree never changes the pinned historical answer.
    git(root, "commit", "-qm", "later revision", "--", "main.py")
    assert git_bytes("rev-parse", "HEAD").strip().decode() != commit
    assert git_bytes("show", "HEAD:main.py") != original["api"]
    (root / "main.py").write_text("dirty worktree\n")
    assert inspect() == expected

    # Withdrawn pin: nothing is reused or kept as a stale fallback.
    previous = live[0]
    live[0] = None
    assert inspect() == UNAVAILABLE

    # A properly resealed file under a higher epoch verifies against the same historical commit,
    # while the previous pin is refused for the new file.
    seal(8, "peer")
    assert inspect() == dict(expected, epoch=8)
    live[0] = previous
    assert inspect() == UNAVAILABLE

    # Self-approval stays unavailable even when resealed under a higher epoch with the reviewer allowlisted.
    seal(9, "owner")
    assert inspect() == UNAVAILABLE


# JOIN-44: the controller-supplied freshness floor meets the real engine's final live pin read.
# Nothing is patched: the chain, the private sealed file and the final check all come from the real code.


def test_join44_freshness(traced):
    import hashlib
    import json
    import subprocess
    from dataclasses import asdict

    from strata_memory.algorithms import contracts
    from strata_memory.application.host_trace import inspect_trace

    def sha(data):
        return hashlib.sha256(data).hexdigest()

    def git_bytes(*cmd):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *cmd], cwd=root
        )

    def selected(data):
        # The first line exactly as the fixture loader selects it, terminator included when present.
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        return lines[0] + (b"\n" if len(lines) > 1 or data.endswith(b"\n") else b"")

    root = Path(traced[2]).resolve()
    documents = {"req": "req.md", "plan": "plan.md", "api": "main.py", "checks": "checks.py"}
    commit = git_bytes("rev-parse", "HEAD").decode().strip()
    # Historical bytes come from the fixed commit, never from the worktree.
    original = {alias: git_bytes("show", f"{commit}:{name}") for alias, name in documents.items()}
    entries = {
        alias: dict(
            author="owner",
            reviewer="peer",
            evidence=dict(
                repository_id="repo",
                document_id=alias,
                path=name,
                commit_algorithm="sha1",
                commit=commit,
                approval_ref="private-review",
                section_sha256=sha(selected(original[alias])),
                section=dict(kind="line_range", start_line=1, end_line=1, blob_sha256=sha(original[alias])),
            ),
        )
        for alias, name in documents.items()
    }
    scope = contracts.Scope("tenant", "user", "binding", "demo", "space", "demo")
    obj = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        purpose="trace",
        epoch=7,
        repository_id="repo",
        expires_at="2099-01-01T00:00:00Z",
        entries=entries,
        chains=[["req", "plan", "api", "checks"]],
    )
    # An independent private directory outside the repository; the file is sealed at mode 0600.
    private = Path(traced[4]).parent.parent / "join44"
    private.mkdir(mode=0o700)
    path = private.resolve() / "trace.json"
    assert not path.is_relative_to(root)
    live = [None]

    def seal(epoch):
        obj["epoch"] = epoch
        data = json.dumps(obj).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        # The pin is live and revocable; it is never read back from the author file.
        live[0] = (epoch, sha(data), ("owner", "peer"))
        return data

    def inspect(floor, on_call=None):
        calls = []

        def current():
            calls.append(None)
            if on_call is not None:
                on_call(len(calls))
            # Every callback returns the identical, unchanged pin.
            return live[0]

        result = inspect_trace(
            root=root, path=path, scope=scope, current=current, requirement="req", minimum_epoch=floor
        )
        return result, calls

    expected = dict(
        status="verified",
        epoch=7,
        historical_approval="unknown",
        test_result="unknown",
        chains=[
            dict(
                requirement=dict(ref="req", commit=commit, line=1, section_sha256=sha(selected(original["req"]))),
                design=dict(ref="plan", commit=commit, line=1, section_sha256=sha(selected(original["plan"]))),
                code=dict(ref="api", commit=commit, line=1, section_sha256=sha(selected(original["api"]))),
                test=dict(ref="checks", commit=commit, line=1, section_sha256=sha(selected(original["checks"]))),
            )
        ],
    )
    sealed = seal(7)
    # Equality: the floor at exactly the live epoch keeps the exact verified projection.
    result, calls = inspect(7)
    assert result == expected and len(calls) == 2
    # One above the live epoch is unavailable, although the real engine fully verified the chain.
    result, calls = inspect(8)
    assert result == UNAVAILABLE and len(calls) == 2

    # Equality again, but the sealed file is replaced by identical bytes on a new private inode during the
    # final callback while the pin itself stays unchanged. Only the live identity moved, so the final
    # identity check must refuse; the old engine order read the pin last and would have verified.
    before = path.stat()

    def replace_on_final(n):
        if n == 2:
            path.rename(path.with_suffix(".old"))
            path.write_bytes(sealed)
            path.chmod(0o600)

    result, calls = inspect(7, replace_on_final)
    after = path.stat()
    assert len(calls) == 2 and live[0] == (7, sha(sealed), ("owner", "peer"))
    assert path.read_bytes() == sealed and (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    assert result["status"] == "unavailable"
    assert result == UNAVAILABLE

    # Identical bytes on a new inode are not refused by themselves: a fresh verification at equality
    # succeeds, so the refusal above came from the replacement during the final check, not the file.
    result, calls = inspect(7)
    assert result == expected and len(calls) == 2


# UX-POLICY-53: inspect_current_trace, the local trusted operator read-only path that requires an
# independently pinned current policy on every invocation. The upstream engine is absent at SOLO
# stage, so it is installed with monkeypatch(raising=False); nothing here touches real data.


DENIED = dict(status="unavailable", chains=[], reason="denied", action="recheck_source")
POLICY = Path("/private/policy/demo/repo/policy.json")


def fake_current(monkeypatch, reply=None, error=None):
    from strata_memory.application import host_release

    calls = []

    def engine(*, root, path, scope, current, policy_path, policy_digest):
        calls.append(
            dict(
                root=root,
                path=path,
                scope=scope,
                current=current,
                policy_path=policy_path,
                policy_digest=policy_digest,
            )
        )
        if error is not None:
            raise error
        return reply

    # The upstream engine is absent until merge, so install it without raising.
    monkeypatch.setattr(host_release, "verify_current_trace", engine, raising=False)
    return calls


def guard_legacy(monkeypatch):
    """The policy-less verify_trace must never serve as a fallback."""
    from strata_memory.application import host_release

    calls = []

    def legacy(**keywords):
        calls.append(keywords)
        raise AssertionError("verify_trace was used as a fallback")

    monkeypatch.setattr(host_release, "verify_trace", legacy)
    return calls


def current_inspect(requirement="req", **overrides):
    from strata_memory.application.host_trace import inspect_current_trace

    keywords = dict(
        root=Path("/operator/root"),
        path=Path("/private/trace.json"),
        scope=object(),
        current=lambda: None,
        requirement=requirement,
        policy_path=POLICY,
        policy_digest=lambda: "0" * 64,
    )
    keywords.update(overrides)
    return inspect_current_trace(**keywords)


def test_inspect_current_trace_verified_same_projection_and_named_passthrough(monkeypatch):
    import copy
    import json

    from strata_memory.application.host_trace import inspect_current_trace, inspect_trace

    reply = pinned()
    before = copy.deepcopy(reply)
    # Every argument is handed over untouched by name; neither callback is ever called here.
    sentinels = dict(
        root=object(),
        path=object(),
        scope=object(),
        current=lambda: pytest.fail("current invoked"),
        policy_path=object(),
        policy_digest=lambda: pytest.fail("policy_digest invoked"),
    )
    # The reference projection comes from inspect_trace over the identical reply.
    legacy = fake_verify(monkeypatch, reply=reply)
    expected = inspect_trace(
        root=sentinels["root"],
        path=sentinels["path"],
        scope=sentinels["scope"],
        current=sentinels["current"],
        requirement="req",
    )
    assert expected["status"] == "verified" and len(legacy) == 1
    calls = fake_current(monkeypatch, reply=reply)
    guarded = guard_legacy(monkeypatch)
    result = inspect_current_trace(**sentinels, requirement="req")
    assert result == expected
    assert list(result) == ["status", "epoch", "historical_approval", "test_result", "chains"]
    assert list(result["chains"][0]) == ["requirement", "design", "code", "test"]
    assert list(result["chains"][1]) == ["requirement", "design", "adr", "code", "test"]
    assert list(result["chains"][0]["test"]) == ["ref", "commit", "line", "section_sha256"]
    assert result["chains"][1]["adr"] == citation("adr", 5)
    assert json.loads(json.dumps(result)) == result and reply == before
    assert "reason" not in result and "action" not in result
    # Exactly six named arguments, the same objects, in the engine's own signature.
    assert len(calls) == 1
    assert calls[0].keys() == {"root", "path", "scope", "current", "policy_path", "policy_digest"}
    assert all(calls[0][key] is sentinels[key] for key in sentinels)
    assert guarded == [] and len(legacy) == 1
    # The file order and the first-alias filter are the shared projection; fresh lookup every time.
    calls = fake_current(
        monkeypatch, reply=pinned([["other", "plan", "api", "checks"], ["req", "plan", "adr", "api", "checks"]])
    )
    (row,) = current_inspect("req")["chains"]
    assert list(row) == ["requirement", "design", "adr", "code", "test"]
    assert inspect_current_trace(**sentinels, requirement="req")["chains"] == [row]
    assert len(calls) == 2 and guarded == [] and len(legacy) == 1
    # Extreme valid values are projected exactly as inspect_trace does.
    wide = "a-b_c9"
    reply = pinned([[wide, "plan", "api", "checks"]], epoch=2**63 - 1)
    reply["citations"]["api"]["line"] = 2**31 - 1
    calls = fake_current(monkeypatch, reply=reply)
    result = current_inspect(wide)
    assert result["status"] == "verified" and result["epoch"] == 2**63 - 1
    assert result["chains"][0]["code"]["line"] == 2**31 - 1 and len(result["chains"]) == 1
    assert len(calls) == 1 and guarded == [] and len(legacy) == 1


def test_inspect_current_trace_absent_or_broken_engine_denies_without_fallback(monkeypatch):
    import json

    from strata_memory.application import host_release

    # A working policy-less engine is installed: it must never be consulted as a fallback.
    legacy = fake_verify(monkeypatch, reply=pinned())
    monkeypatch.delattr(host_release, "verify_current_trace", raising=False)
    assert current_inspect() == DENIED and list(current_inspect()) == ["status", "chains", "reason", "action"]
    for broken in (None, "verify_current_trace", 3, ("a", 1), object()):
        monkeypatch.setattr(host_release, "verify_current_trace", broken, raising=False)
        assert current_inspect() == DENIED
    assert legacy == []
    assert "secret" not in json.dumps(DENIED)
    # Once the engine exists the same inputs verify; no result was cached from the refusals.
    fake_current(monkeypatch, reply=pinned())
    assert current_inspect()["status"] == "verified" and legacy == []
    # The legacy path itself is untouched: inspect_trace still verifies without any policy engine.
    assert inspect("req")["status"] == "verified" and len(legacy) == 1


def test_inspect_current_trace_exact_engine_codes_only_and_no_leak(monkeypatch):
    import json

    class Refusal(ValueError):
        pass

    for error, reason in (
        (ValueError("TRACE_MISSING"), "missing"),
        (ValueError("TRACE_DENIED"), "denied"),
        (ValueError("TRACE_CHANGED"), "changed"),
    ):
        fake_current(monkeypatch, error=error)
        result = current_inspect()
        assert result == dict(DENIED, reason=reason)
        assert list(result) == ["status", "chains", "reason", "action"]
        assert result["chains"] == [] and json.dumps(result) == json.dumps(dict(DENIED, reason=reason))
    # Anything that is not the exact plain code is denied: other codes, subclasses, extra args,
    # private text, case variants and empty messages never reach the reply.
    for error in (
        ValueError("TRACE_UNAVAILABLE"),
        ValueError("TRACE_REPLY"),
        ValueError("TRACE_INPUT"),
        ValueError("trace_missing"),
        ValueError("TRACE_MISSING "),
        Refusal("TRACE_MISSING"),
        Refusal("secret /private/policy/demo/repo/policy.json"),
        ValueError("secret /private/trace.json"),
        ValueError("TRACE_MISSING", "extra"),
        ValueError(),
        ValueError(None),
        ValueError(1),
    ):
        fake_current(monkeypatch, error=error)
        assert current_inspect() == DENIED
    text = json.dumps([DENIED, dict(DENIED, reason="missing"), dict(DENIED, reason="changed")])
    for private in ("secret", "TRACE_", "/private", "policy", "trace.json", "extra"):
        assert private not in text


def test_inspect_current_trace_verified_report_without_requested_chain_is_missing(monkeypatch):
    import json

    calls = fake_current(monkeypatch, reply=pinned())
    missing = dict(DENIED, reason="missing")
    # A verified report whose chains start elsewhere is missing, never verified with an empty list.
    for requirement in ("plan", "adr", "ghost", "a" * 48):
        result = current_inspect(requirement)
        assert result == missing and list(result) == ["status", "chains", "reason", "action"]
        assert "epoch" not in json.dumps(result) and "citation" not in json.dumps(result)
    assert len(calls) == 4
    # The same report verifies for its own requirement alias.
    assert current_inspect("req")["status"] == "verified" and len(calls) == 5


@pytest.mark.parametrize(
    "case",
    [
        "list",
        "extra_key",
        "missing_key",
        "epoch_bool",
        "epoch_zero",
        "epoch_big",
        "epoch_str",
        "epoch_float",
        "chains_empty",
        "chains_9",
        "chains_tuple",
        "chain_tuple",
        "chain_len3",
        "chain_len6",
        "ref_not_cited",
        "citation_unreferenced",
        "citations_13",
        "citation_missing_key",
        "citation_extra_key",
        "citation_list",
        "commit_upper",
        "commit_short",
        "commit_split",
        "line_zero",
        "line_bool",
        "line_big",
        "line_str",
        "digest_upper",
        "digest_short",
        "digest_subclass",
        "alias_upper",
        "alias_dotted",
        "alias_subclass",
        "alias_int",
        "role_conflict",
        "duplicate_chain",
        "citations_tuple",
        "citations_list",
        "citations_int_key",
    ],
)
def test_inspect_current_trace_malformed_reply_is_denied(monkeypatch, case):
    import json

    fake_current(monkeypatch, reply=_malformed(case))
    result = current_inspect()
    assert result == DENIED and "private" not in json.dumps(result)


def test_inspect_current_trace_cleanup_failures_and_other_errors_propagate(monkeypatch):
    from strata_memory.algorithms import evidence

    class Refusal(ValueError):
        pass

    for error in (
        evidence._CleanupFailure(),
        RuntimeError("secret cleanup"),
        OSError("secret disk"),
        TypeError("secret"),
        KeyError("secret"),
        StopIteration,
    ):
        # Entries are either instances or classes; both propagate unchanged and uncoded.
        fake_current(monkeypatch, error=error)
        with pytest.raises(error if isinstance(error, type) else type(error)):
            current_inspect()
    # A refusal subclass is still a ValueError: it is reported, not raised.
    fake_current(monkeypatch, error=Refusal("TRACE_DENIED"))
    assert current_inspect() == DENIED


def test_inspect_current_trace_invalid_requirement_refused_before_lookup(monkeypatch):
    from strata_memory.application.host_trace import inspect_current_trace

    calls = fake_current(monkeypatch, reply=pinned())
    legacy = guard_legacy(monkeypatch)
    for bad in ("", "Req", "1abc", "a" * 49, "a b", "a.b", "a/b", "a\n", "é", None, 3, b"req", ["req"]):
        with pytest.raises(ValueError, match="TRACE_INPUT"):
            current_inspect(bad)
    with pytest.raises(ValueError, match="TRACE_INPUT"):
        current_inspect(StrSubclass("req"))
    assert calls == [] and legacy == []
    # A 48-character alias is accepted as input and reaches the engine; it matches nothing.
    assert current_inspect("a" * 48) == dict(DENIED, reason="missing") and len(calls) == 1
    # The inputs are keyword-only: a positional value is a caller error, not an engine lookup.
    with pytest.raises(TypeError):
        inspect_current_trace(object(), object(), object(), lambda: None, "req", POLICY, lambda: "0" * 64)
    assert len(calls) == 1


# JOIN-53: the real pinned-policy engine behind inspect_current_trace. The policy is a private
# file sealed next to the trace, outside the repository, published by the trusted operator; its
# digest callback is live and recomputed from the file on every call. Nothing is patched.


def test_join53_policy(trace_pin):
    import hashlib
    import json
    from dataclasses import asdict

    from strata_memory.application.host_trace import inspect_current_trace, inspect_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    current = publish()
    trace_data = path.read_bytes()
    pin = current()
    assert obj["epoch"] == pin[0] == 7
    policy_path = path.with_name("policy.json")
    assert not policy_path.is_relative_to(root) and policy_path != path
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=7,
        revoked=False,
        retired=[],
    )
    calls = []

    def publish_policy():
        data = json.dumps(policy).encode()
        policy_path.write_bytes(data)
        policy_path.chmod(0o600)
        assert policy_path.stat().st_mode & 0o777 == 0o600
        return hashlib.sha256(data).hexdigest()

    def policy_digest():
        # Trusted live pin: recomputed from the policy file on every invocation, never a stored value.
        calls.append(None)
        return hashlib.sha256(policy_path.read_bytes()).hexdigest()

    def inspect():
        return inspect_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            requirement="req",
            policy_path=policy_path,
            policy_digest=policy_digest,
        )

    assert publish_policy() == hashlib.sha256(policy_path.read_bytes()).hexdigest()
    # Decisive: the real engine verifies the unchanged trace at policy equality and the UX layer
    # returns exactly the inspect_trace projection over the same inputs.
    result = inspect()
    assert result["status"] == "verified"
    assert result == inspect_trace(root=root, path=path, scope=scope, current=current, requirement="req")
    assert list(result) == ["status", "epoch", "historical_approval", "test_result", "chains"]
    assert result["epoch"] == 7 and "reason" not in result and "action" not in result
    (chain,) = result["chains"]
    assert list(chain) == ["requirement", "design", "adr", "code", "test"]
    assert chain["requirement"]["ref"] == "req" and chain["code"]["ref"] == "api"
    assert chain["test"]["ref"] == "checks"
    # The policy pin was consulted live on this invocation; a reopen verifies identically.
    assert len(calls) >= 2
    assert inspect() == result and len(calls) >= 4
    assert str(root) not in json.dumps(result) and "private-review" not in json.dumps(result)
    assert str(policy_path) not in json.dumps(result)
    expected = result

    # Explicit supersession: the operator advances the floor beyond the trace. Trace file and
    # controller pin are untouched, so only the independent policy refuses the otherwise valid pair.
    policy["minimum_epoch"] = 8
    publish_policy()
    changed = dict(status="unavailable", chains=[], reason="changed", action="recheck_source")
    result = inspect()
    assert result == changed and list(result) == ["status", "chains", "reason", "action"]
    assert result["chains"] == [] and "epoch" not in result and "citations" not in result

    # Revoke with the floor reset to equality: revoked denies the entire chain regardless of the floor.
    policy["minimum_epoch"] = 7
    policy["revoked"] = True
    publish_policy()
    denied = dict(status="unavailable", chains=[], reason="denied", action="recheck_source")
    result = inspect()
    assert result == denied and list(result) == ["status", "chains", "reason", "action"]
    assert result["chains"] == [] and "epoch" not in result and "citations" not in result

    # The old trace is exactly what it was: never returned by the policy path, and no path, policy,
    # approval or private text leaks through either refusal.
    assert path.read_bytes() == trace_data and current() == pin
    for private in (str(root), str(path), str(policy_path), "policy", "private-review", "TRACE_"):
        assert private not in json.dumps([changed, denied])
    # Without a policy the same old pair still verifies with the earlier projection: only the
    # independent policy supersedes or revokes it; the policy path never fell back to that answer.
    assert inspect_trace(root=root, path=path, scope=scope, current=current, requirement="req") == expected
    assert inspect()["status"] == "unavailable"
