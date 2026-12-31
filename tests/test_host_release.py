import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from strata_memory.application import host_bridge, host_pack
from strata_memory.application import host_session as handover34_session
from strata_memory.application.host_checkpoint import _hash as handover34_hash
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run


def sha(x):
    return hashlib.sha256(x).hexdigest()


@pytest.fixture
def release(args):
    root = Path(args[2])
    text = b"neighbor private\nMake deployments reversible.\nOnly local edits.\n"
    (root / "spec.md").write_bytes(text)

    def git(*params):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Author",
                "-c",
                "user.email=a@example.invalid",
                *params,
            ],
            cwd=root,
        )

    git("add", "spec.md")
    git("commit", "-qm", "spec")
    commit = git("rev-parse", "HEAD").decode().strip()

    def row(line, field):
        return dict(
            module="demo",
            source="spec",
            field=field,
            status="approved",
            ref=field,
            author="owner",
            reviewer="peer",
            excerpt_approved=True,
            occurred_at="2026-01-01T00:00:00Z",
            recorded_at="2026-01-02T00:00:00Z",
            digest=sha(text),
            evidence=dict(
                repository_id="spec",
                document_id="spec",
                path="spec.md",
                commit_algorithm="sha1",
                commit=commit,
                approval_ref="private-review",
                section_sha256=sha(text.splitlines(keepends=True)[line - 1]),
                section=dict(kind="line_range", start_line=line, end_line=line, blob_sha256=sha(text)),
            ),
        )

    obj = dict(
        version=1,
        uid=os.getuid(),
        root=str(root),
        project="demo",
        task="repair",
        purpose="handoff",
        expires_at="2099-01-01T00:00:00Z",
        git_sources=dict(repository_id="spec", revision=1),
        sources=dict(api="main.py", spec="spec.md"),
        facts=[row(2, "goal"), row(3, "constraint")],
        decisions=[],
    )
    path = Path(args[4]).parent / "release.json"
    args.extend(["--source", "spec=spec.md"])

    def publish():
        data = json.dumps(obj).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        return ["--source-release", str(path), "--release-sha256", sha(data)]

    return obj, path, publish


def test_release(args, release):
    obj, path, publish = release
    session = run(*args, *publish())["session"]
    payload, _ = host_pack.compose(session, "handoff", 16000, 0, len)
    blocks = json.loads(payload)["blocks"]
    assert blocks["goal"]["items"][0]["text"] == "Make deployments reversible."
    assert blocks["constraint"]["items"][0]["citation"]["line"] == 3
    assert b"neighbor private" not in payload and b"private-review" not in payload and b"peer" not in payload
    with pytest.raises(ValueError):
        host_pack.compose(session, "resume", 16000, 0, len)
    with pytest.raises(ValueError):
        host_bridge._server(session)
    editor = host_bridge._Bridge(session)
    assert editor.resume_checkpoint()["state"] == "current"
    data = path.read_bytes()
    path.rename(path.with_suffix(".old"))
    path.write_bytes(data)
    path.chmod(0o600)
    assert editor.save_checkpoint("done", "next", "ready")["state"] == "unavailable"
    with pytest.raises(ValueError):
        host_pack.compose(session, "handoff", 16000, 0, len)
    assert run("close", "--session", session)["state"] == "revoked"


@pytest.mark.parametrize(
    "case", ["uid", "project", "task", "purpose", "expiry", "self", "commit", "line", "digest", "dirty"]
)
def test_denials(args, release, case):
    obj, path, publish = release
    row = obj["facts"][0]
    if case in ("project", "task", "purpose"):
        obj[case] = "other"
    if case == "uid":
        obj["uid"] += 1
    if case == "expiry":
        obj["expires_at"] = "2020-01-01T00:00:00Z"
    if case == "self":
        row["reviewer"] = "OWNER"
    if case == "commit":
        row["evidence"]["commit"] = "a" * 40
    if case == "line":
        row["evidence"]["section_sha256"] = "0" * 64
    if case == "dirty":
        (Path(args[2]) / "spec.md").write_text("changed")
    flags = publish()
    if case == "digest":
        flags[-1] = "f" * 64
    with pytest.raises(ValueError):
        run(*args, *flags)
    assert not Path(args[4]).exists()


def test_conflict(args, release):
    obj, _, publish = release
    obj["facts"][1]["field"] = "goal"
    session = run(*args, *publish())["session"]
    blocks = json.loads(host_pack.compose(session, "handoff", 16000, 0, len)[0])["blocks"]
    assert blocks["goal"] == {"state": "disputed", "items": []}


def test_expiry_during_delivery(args, release, monkeypatch):
    from datetime import datetime

    from strata_memory.application import host_release

    obj, _, publish = release
    session = run(*args, *publish())["session"]

    def meter(data):
        monkeypatch.setattr(host_release, "_now", lambda: datetime(2099, 1, 1))
        return len(data)

    with pytest.raises(ValueError):
        host_pack.compose(session, "handoff", 16000, 0, meter)
    assert run("close", "--session", session)["state"] == "revoked"


def test_reissue(args, release, monkeypatch):
    from strata_memory.application.host_pack_server import _Delivery
    from strata_memory.ops import handoff

    obj, path, publish = release
    flags = publish()
    session = run(*args, *flags)["session"]

    def launch(kind, opts, attempt):
        cfg = json.loads(opts[2])["mcpServers"]["strata"]
        editor = _Delivery(*cfg["args"][-5:])
        assert "Make deployments reversible." in editor.recovery_context()
        assert editor.save_checkpoint("done", "verify", "unknown")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    orig = handoff.supervisor.run_once
    monkeypatch.setattr(handoff.supervisor, "run_once", lambda *a, **kw: orig(*a, **dict(kw, launch=launch)))
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    fake = path.parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)
    assert (
        run(
            "run",
            "--session",
            session,
            "--host",
            "claude-code",
            "--approve-launch",
            "--executable",
            str(fake),
            "--o200k-file",
            str(fake),
            "--total",
            "32000",
        )["state"]
        == "recorded"
    )
    cmd = ["next", "--session", session, "--approve-transfer"]
    with pytest.raises(ValueError):
        run(*cmd)
    obj["facts"] = []
    with pytest.raises(ValueError):
        run(*cmd, *publish())
    obj["git_sources"]["revision"] = 2
    nxt = run(*cmd, *publish())["session"]
    data = host_pack.compose(nxt, "handoff", 16000, 0, len)[0]
    assert b"Make deployments reversible." not in data
    assert json.loads(data)["blocks"]["goal"] == dict(state="unknown", items=[])


@pytest.fixture
def trace_pin(args, monkeypatch):
    import shutil
    from dataclasses import asdict

    from strata_memory.algorithms import contracts, evidence

    # Some local images provide a broken /usr/bin/git Xcode shim. Keep every
    # loader check, but execute its real Git commands with the working test Git.
    executable = shutil.which("git")
    if executable != "/usr/bin/git":
        popen = evidence._subprocess.Popen

        def local_git(command, *positional, **keywords):
            if command[0] == "/usr/bin/git":
                command = [executable, *command[1:]]
            return popen(command, *positional, **keywords)

        monkeypatch.setattr(evidence._subprocess, "Popen", local_git)

    root = Path(args[2]).resolve()
    documents = {
        "req": ("archive/conversation.txt", b"original requirement\r\narchived context\r\n"),
        "plan": ("design/trace.md", b"approved design\n"),
        "adr": ("design/adr.md", b"approved adr\n"),
        "api": ("main.py", b"def sample(): return 1\n"),
        "checks": ("tests/test_sample.py", b"def test_sample(): pass\n"),
    }

    def git(*params):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Author",
                "-c",
                "user.email=a@example.invalid",
                *params,
            ],
            cwd=root,
        )

    for alias, (name, data) in documents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git("add", *(name for name, _ in documents.values()))
    git("commit", "-qm", "reviewed trace")
    commit = git("rev-parse", "HEAD").decode().strip()
    (root / "main.py").write_bytes(b"def sample(): return 2\n")
    git("commit", "-qm", "later revision", "--", "main.py")
    later = git("rev-parse", "HEAD").decode().strip()
    (root / "main.py").write_bytes(b"dirty worktree\n")

    entries = {}
    for alias, (name, data) in documents.items():
        line = data.splitlines(keepends=True)[0]
        entries[alias] = dict(
            author="owner",
            reviewer="peer",
            evidence=dict(
                repository_id="repo",
                document_id=alias,
                path=name,
                commit_algorithm="sha1",
                commit=commit,
                approval_ref="private-review",
                section_sha256=sha(line),
                section=dict(kind="line_range", start_line=1, end_line=1, blob_sha256=sha(data)),
            ),
        )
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
        chains=[["req", "plan", "adr", "api", "checks"]],
    )
    path = Path(args[4]).parent.resolve() / "trace.json"

    def publish():
        data = json.dumps(obj).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        pin = (7, sha(data), ("peer",))
        return lambda: pin

    return root, path, scope, obj, publish, commit, later


def test_trace_revisioned_chain(trace_pin):
    from strata_memory.application.host_release import verify_trace

    root, path, scope, obj, publish, commit, later = trace_pin
    result = verify_trace(root=root, path=path, scope=scope, current=publish())
    expected = {
        alias: dict(
            commit=commit,
            line=1,
            section_sha256=row["evidence"]["section_sha256"],
        )
        for alias, row in obj["entries"].items()
    }
    assert result == dict(epoch=7, chains=obj["chains"], citations=expected)
    assert commit != later and (root / "main.py").read_bytes() == b"dirty worktree\n"
    assert result["citations"]["req"]["section_sha256"] == sha(b"original requirement\r\n")
    assert str(root) not in json.dumps(result) and "archived context" not in json.dumps(result)


@pytest.mark.parametrize("case", ["self", "unlisted", "scope", "stale", "tampered"])
def test_trace_pin_denials(trace_pin, case):
    from strata_memory.application.host_release import verify_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    row = obj["entries"]["req"]
    if case == "self":
        row["reviewer"] = "owner"
    if case == "unlisted":
        row["reviewer"] = "other"
    if case == "scope":
        obj["scope"]["project_id"] = "other"
    if case == "stale":
        obj["epoch"] = 6
    if case == "tampered":
        row["evidence"]["section_sha256"] = "0" * 64
    live = publish()
    if case == "self":
        pin = live()

        def live():
            return (pin[0], pin[1], ("owner", "peer"))

    with pytest.raises(ValueError) as denied:
        verify_trace(root=root, path=path, scope=scope, current=live)
    assert denied.value.args == ("TRACE_UNAVAILABLE",)


@pytest.mark.parametrize("case", ["revoked", "replaced", "expired"])
def test_trace_revalidates_after_git(trace_pin, case, monkeypatch):
    from datetime import datetime

    from strata_memory.algorithms import evidence
    from strata_memory.application import host_release

    root, path, scope, _, publish, _, _ = trace_pin
    original = evidence._load_fixture_git
    live_pin = publish()()
    live = [live_pin]
    changed = [False]

    def read(request, cancel):
        if not changed[0]:
            changed[0] = True
            if case == "revoked":
                live[0] = None
            if case == "replaced":
                data = path.read_bytes()
                path.rename(path.with_suffix(".old"))
                path.write_bytes(data)
                path.chmod(0o600)
            if case == "expired":
                monkeypatch.setattr(host_release, "_now", lambda: datetime(2099, 1, 1))
        return original(request, cancel)

    monkeypatch.setattr(evidence, "_load_fixture_git", read)
    with pytest.raises(ValueError) as denied:
        host_release.verify_trace(root=root, path=path, scope=scope, current=lambda: live[0])
    assert denied.value.args == ("TRACE_UNAVAILABLE",)


def test_trace_cleanup_failure_is_not_unavailable(trace_pin, monkeypatch):
    from strata_memory.algorithms import evidence
    from strata_memory.application import host_release

    root, path, scope, _, publish, _, _ = trace_pin
    monkeypatch.setattr(evidence, "_load_fixture_git", lambda *_: (_ for _ in ()).throw(evidence._CleanupFailure()))
    with pytest.raises(evidence._CleanupFailure):
        host_release.verify_trace(root=root, path=path, scope=scope, current=publish())


# HANDOVER-DIFF-34: append-only SDK coverage using the real release fixtures.


def test_handover34_real_comparison_delivery_and_save(args, release):
    from strata_memory.application.host_pack_server import _Delivery

    _, _, publish = release
    session = run(*args, *publish())["session"]
    result = handover34_session.compare_handoff(session, previous=None, total=100000, reserved=17, count=len)
    assert type(result) is dict and set(result) == {
        "payload",
        "fields",
        "changed",
        "review",
        "tools",
        "remaining",
        "args",
    }
    payload = result["payload"]
    envelope = json.loads(payload)
    expected = {}
    for field in ("goal", "constraint"):
        citations = [item["citation"] for item in envelope["blocks"][field]["items"]]
        assert all(row["verification"] == "git_line_match" for row in citations)
        expected[field] = handover34_hash(
            ["requirements-v1", field, sorted(row["section_sha256"] for row in citations)]
        )
    assert result["fields"] == expected and result["changed"] == []
    assert result["remaining"] == 100000 - 17 - len(payload)
    assert result["tools"] == ["recovery_context", "save_checkpoint"]
    pin = host_bridge._Bridge(session).pin
    digest = sha(payload)
    assert result["args"] == handover34_session._stdio(
        "strata_memory.application.host_pack_server", host_bridge._Bridge(session)
    ) + ["handoff", digest]
    assert result["review"] == handover34_hash(["handover-v1", pin, None, digest, 100000, 17, result["remaining"]])

    unchanged = handover34_session.compare_handoff(
        session, previous=dict(result["fields"]), total=100000, reserved=17, count=len
    )
    assert unchanged["changed"] == [] and unchanged["payload"] == payload
    assert unchanged["review"] == handover34_hash(
        ["handover-v1", pin, [expected["goal"], expected["constraint"]], digest, 100000, 17, result["remaining"]]
    )
    stale = dict(expected, goal="0" * 64)
    changed = handover34_session.compare_handoff(session, previous=stale, total=100000, reserved=17, count=len)
    assert changed["changed"] == ["goal"] and stale["goal"] == "0" * 64
    both = handover34_session.compare_handoff(
        session, previous=dict(goal="0" * 64, constraint="0" * 64), total=100000, reserved=17, count=len
    )
    assert both["changed"] == ["constraint", "goal"]

    delivery = _Delivery(*result["args"][-4:])
    assert delivery.recovery_context().encode() == payload
    assert delivery.save_checkpoint("done", "verify", "unknown")["state"] == "new"


def test_handover34_malformed_previous_is_unavailable(args, release):
    _, _, publish = release
    session = run(*args, *publish())["session"]

    class DictSubclass(dict):
        pass

    valid = "a" * 64
    malformed = [
        {},
        [],
        "previous",
        {"goal": valid},
        {"goal": valid, "constraint": valid, "extra": valid},
        {"goal": valid.upper(), "constraint": valid},
        {"goal": "g" * 64, "constraint": valid},
        {"goal": valid[:-1], "constraint": valid},
        {"goal": 1, "constraint": valid},
        DictSubclass(goal=valid, constraint=valid),
    ]
    for previous in malformed:
        with pytest.raises(ValueError) as denied:
            handover34_session.compare_handoff(session, previous=previous, total=100000, reserved=0, count=len)
        assert denied.value.args == ("HANDOVER_UNAVAILABLE",)


def test_handover34_previous_mutation_during_metering_is_unavailable(args, release):
    _, _, publish = release
    session = run(*args, *publish())["session"]
    previous = dict(goal="a" * 64, constraint="b" * 64)

    def meter(data):
        previous["goal"] = "c" * 64
        return len(data)

    with pytest.raises(ValueError) as denied:
        handover34_session.compare_handoff(session, previous=previous, total=100000, reserved=0, count=meter)
    assert denied.value.args == ("HANDOVER_UNAVAILABLE",)


@pytest.mark.parametrize("case", ["revoked", "disabled", "pin", "git", "release"])
def test_handover34_changes_during_metering_are_unavailable(args, release, case):
    _, path, publish = release
    session = run(*args, *publish())["session"]
    calls = []

    def meter(data):
        calls.append(data)
        if len(calls) == 1:
            if case == "revoked":
                assert run("close", "--session", session)["state"] == "revoked"
            elif case in ("disabled", "pin"):
                target = Path(session)
                if case == "disabled":
                    config = json.loads(target.read_bytes())
                    config["enabled"] = False
                    target.write_bytes(json.dumps(config).encode())
                else:
                    target.write_bytes(target.read_bytes() + b"\n")
                target.chmod(0o600)
            elif case == "git":
                target = Path(args[2]) / "spec.md"
                target.write_bytes(target.read_bytes() + b"unapproved change\n")
            else:
                path.unlink()
        return len(data)

    with pytest.raises(ValueError) as denied:
        handover34_session.compare_handoff(session, previous=None, total=100000, reserved=0, count=meter)
    assert denied.value.args == ("HANDOVER_UNAVAILABLE",)


def test_handover34_budget_and_missing_evidence_are_unavailable(args, release):
    obj, _, publish = release
    session = run(*args, *publish())["session"]
    with pytest.raises(ValueError) as denied:
        handover34_session.compare_handoff(session, previous=None, total=1, reserved=0, count=len)
    assert denied.value.args == ("HANDOVER_UNAVAILABLE",)
    run("close", "--session", session)

    # A separate synthetic grant without a current constraint cannot borrow the
    # first release's payload or a caller-supplied historical fingerprint.
    args[4] = str(Path(args[4]).parent / "two")
    obj["facts"] = obj["facts"][:1]
    session = run(*args, *publish())["session"]
    with pytest.raises(ValueError) as denied:
        handover34_session.compare_handoff(session, previous=None, total=100000, reserved=0, count=len)
    assert denied.value.args == ("HANDOVER_UNAVAILABLE",)


def test_trace44_unchanged_current_is_read_twice(trace_pin):
    from strata_memory.application.host_release import verify_trace

    root, path, scope, _, publish, _, _ = trace_pin
    live = publish()
    pin = live()
    calls = []

    def current():
        calls.append(None)
        return pin

    result = verify_trace(root=root, path=path, scope=scope, current=current)
    assert result["epoch"] == 7
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["replaced", "removed", "expired"])
def test_trace44_changes_during_final_pin_are_unavailable(trace_pin, case, monkeypatch):
    from datetime import datetime

    from strata_memory.application import host_release

    root, path, scope, _, publish, _, _ = trace_pin
    live = publish()
    pin = live()
    calls = []

    def current():
        calls.append(None)
        if len(calls) == 2:
            if case == "replaced":
                data = path.read_bytes()
                path.rename(path.with_suffix(".old"))
                path.write_bytes(data)
                path.chmod(0o600)
            elif case == "removed":
                path.unlink()
            else:
                monkeypatch.setattr(host_release, "_now", lambda: datetime(2099, 1, 1))
        return pin

    with pytest.raises(ValueError) as denied:
        host_release.verify_trace(root=root, path=path, scope=scope, current=current)
    assert denied.value.args == ("TRACE_UNAVAILABLE",)
    assert len(calls) == 2


def test_trace44_stale_epoch_is_unavailable(trace_pin):
    from strata_memory.application.host_release import verify_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    obj["epoch"] = 6
    with pytest.raises(ValueError) as denied:
        verify_trace(root=root, path=path, scope=scope, current=publish())
    assert denied.value.args == ("TRACE_UNAVAILABLE",)


def test_trace44_self_review_is_unavailable(trace_pin):
    from strata_memory.application.host_release import verify_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    obj["entries"]["req"]["reviewer"] = "owner"
    live = publish()
    pin = live()

    def current():
        return (pin[0], pin[1], ("owner", "peer"))

    with pytest.raises(ValueError) as denied:
        verify_trace(root=root, path=path, scope=scope, current=current)
    assert denied.value.args == ("TRACE_UNAVAILABLE",)


# CORE-POLICY-53: an independent live policy can only deny or supersede a trace.


def test_trace53_policy_valid_equality_and_reopen(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace, verify_trace

    root, path, scope, _, publish, _, _ = trace_pin
    current = publish()
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=7,
        revoked=False,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    digest = sha(data)
    calls = []

    def policy_digest():
        calls.append(None)
        return digest

    keywords = dict(
        root=root,
        path=path,
        scope=scope,
        current=current,
        policy_path=policy_path,
        policy_digest=policy_digest,
    )
    expected = verify_trace(root=root, path=path, scope=scope, current=current)
    first = verify_current_trace(**keywords)
    second = verify_current_trace(**keywords)
    assert first == second == expected and first is not second
    assert first["epoch"] == policy["minimum_epoch"] == 7
    assert len(calls) == 4
    assert str(root) not in json.dumps(first) and "private-review" not in json.dumps(first)


def test_trace53_restored_trace_is_superseded_by_bumped_policy(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    old_data = json.dumps(obj).encode()
    old_pin = (7, sha(old_data), ("peer",))
    assert publish()() == old_pin
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=7,
        revoked=False,
        retired=[],
    )

    def seal_policy():
        data = json.dumps(policy).encode()
        policy_path.write_bytes(data)
        policy_path.chmod(0o600)
        return sha(data)

    digest = seal_policy()
    assert (
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=lambda: old_pin,
            policy_path=policy_path,
            policy_digest=lambda: digest,
        )["epoch"]
        == 7
    )

    obj["epoch"] = 8
    new_data = json.dumps(obj).encode()
    path.write_bytes(new_data)
    path.chmod(0o600)
    new_pin = (8, sha(new_data), ("peer",))
    policy["minimum_epoch"] = 8
    digest = seal_policy()
    assert (
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=lambda: new_pin,
            policy_path=policy_path,
            policy_digest=lambda: digest,
        )["epoch"]
        == 8
    )

    # A restart can restore both the old trace and its old controller snapshot;
    # the independently bumped policy still refuses that otherwise valid pair.
    path.write_bytes(old_data)
    path.chmod(0o600)
    with pytest.raises(ValueError) as changed:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=lambda: old_pin,
            policy_path=policy_path,
            policy_digest=lambda: digest,
        )
    assert changed.value.args == ("TRACE_CHANGED",)


def test_trace53_retired_approval_denies_but_unrelated_reference_does_not(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    current = publish()
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=["unrelated review"],
    )

    def invoke():
        data = json.dumps(policy).encode()
        policy_path.write_bytes(data)
        policy_path.chmod(0o600)
        return verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )

    assert invoke()["epoch"] == 7
    policy["retired"] = ["private-review"]
    with pytest.raises(ValueError) as denied:
        invoke()
    assert denied.value.args == ("TRACE_DENIED",)


def test_trace53_policy_never_grants_self_review(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, obj, publish, _, _ = trace_pin
    obj["entries"]["req"]["reviewer"] = "owner"
    live = publish()
    pin = live()

    def current():
        return (pin[0], pin[1], ("owner", "peer"))

    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    with pytest.raises(ValueError) as denied:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )
    assert denied.value.args == ("TRACE_DENIED",)


def test_trace53_revoked_policy_denies_entire_chain(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=True,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    with pytest.raises(ValueError) as denied:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=publish(),
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )
    assert denied.value.args == ("TRACE_DENIED",)


@pytest.mark.parametrize("case", ["pin", "identity", "content", "callback"])
def test_trace53_policy_pin_and_file_drift_during_final_callback(trace_pin, case):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=7,
        revoked=False,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    digest = sha(data)
    calls = []

    def policy_digest():
        calls.append(None)
        if len(calls) == 2:
            if case == "pin":
                return "0" * 64
            if case == "identity":
                policy_path.rename(policy_path.with_suffix(".old"))
                policy_path.write_bytes(data)
                policy_path.chmod(0o600)
            if case == "content":
                policy_path.write_bytes(data + b"\n")
                policy_path.chmod(0o600)
            if case == "callback":
                raise RuntimeError("private callback failure")
        return digest

    with pytest.raises(ValueError) as refused:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=publish(),
            policy_path=policy_path,
            policy_digest=policy_digest,
        )
    assert refused.value.args == (("TRACE_DENIED",) if case == "callback" else ("TRACE_CHANGED",))
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["scope", "repository", "root_alias"])
def test_trace53_policy_scope_repository_and_root_must_match(trace_pin, case):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=[],
    )
    if case == "scope":
        policy["scope"]["project_id"] = "other"
    if case == "repository":
        policy["repository_id"] = "other"
    if case == "root_alias":
        policy["root"] = str(root) + "/."
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    with pytest.raises(ValueError) as denied:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=publish(),
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )
    assert denied.value.args == ("TRACE_DENIED",)


def test_trace53_malformed_policy_and_digest_callbacks_are_denied(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    current = publish()
    policy_path = path.with_name("policy.json")
    valid = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=7,
        revoked=False,
        retired=[],
    )
    cases = []
    for key, value in (
        ("version", True),
        ("version", 2),
        ("root", "relative"),
        ("repository_id", "Repo"),
        ("minimum_epoch", True),
        ("minimum_epoch", 0),
        ("minimum_epoch", 2**63),
        ("revoked", 0),
        ("retired", {}),
        ("retired", ["same", "same"]),
        ("retired", [""]),
        ("retired", ["line\nbreak"]),
        ("retired", [f"ref-{i}" for i in range(65)]),
    ):
        row = json.loads(json.dumps(valid))
        row[key] = value
        cases.append((None, json.dumps(row).encode()))
    row = json.loads(json.dumps(valid))
    del row["retired"]
    cases.append((None, json.dumps(row).encode()))
    row = json.loads(json.dumps(valid))
    row["extra"] = "private"
    cases.append((None, json.dumps(row).encode()))
    encoded = json.dumps(valid).encode()
    cases.append((None, encoded.replace(b'"version": 1', b'"version": 1, "version": 1')))
    cases.append((None, encoded.replace(b'"minimum_epoch": 7', b'"minimum_epoch": NaN')))
    cases.append((Path(str(policy_path.parent / ".." / policy_path.parent.name / policy_path.name)), encoded))

    for supplied_path, data in cases:
        policy_path.write_bytes(data)
        policy_path.chmod(0o600)
        with pytest.raises(ValueError) as denied:
            verify_current_trace(
                root=root,
                path=path,
                scope=scope,
                current=current,
                policy_path=supplied_path or policy_path,
                policy_digest=lambda: sha(data),
            )
        assert denied.value.args == ("TRACE_DENIED",)

    policy_path.write_bytes(encoded)
    policy_path.chmod(0o600)
    for callback in (None, lambda: None, lambda: sha(encoded).upper(), lambda: "a" * 63):
        with pytest.raises(ValueError) as denied:
            verify_current_trace(
                root=root,
                path=path,
                scope=scope,
                current=current,
                policy_path=policy_path,
                policy_digest=callback,
            )
        assert denied.value.args == ("TRACE_DENIED",)


def test_trace53_missing_policy_or_trace_is_missing(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    current = publish()
    policy_path = path.with_name("policy.json")
    with pytest.raises(ValueError) as missing:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            policy_path=policy_path,
            policy_digest=lambda: "0" * 64,
        )
    assert missing.value.args == ("TRACE_MISSING",)

    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    path.unlink()
    with pytest.raises(ValueError) as missing:
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )
    assert missing.value.args == ("TRACE_MISSING",)


def test_trace53_cleanup_failure_is_preserved(trace_pin, monkeypatch):
    from dataclasses import asdict

    from strata_memory.algorithms import evidence
    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=[],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    monkeypatch.setattr(evidence, "_load_fixture_git", lambda *_: (_ for _ in ()).throw(evidence._CleanupFailure()))
    with pytest.raises(evidence._CleanupFailure):
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=publish(),
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )


def test_trace53_retired_spaces_and_escaped_unicode_separators(trace_pin):
    from dataclasses import asdict

    from strata_memory.application.host_release import verify_current_trace

    root, path, scope, _, publish, _, _ = trace_pin
    current = publish()
    policy_path = path.with_name("policy.json")
    policy = dict(
        version=1,
        root=str(root),
        scope=asdict(scope),
        repository_id="repo",
        minimum_epoch=1,
        revoked=False,
        retired=["unrelated review with ordinary spaces"],
    )
    data = json.dumps(policy).encode()
    policy_path.write_bytes(data)
    policy_path.chmod(0o600)
    assert (
        verify_current_trace(
            root=root,
            path=path,
            scope=scope,
            current=current,
            policy_path=policy_path,
            policy_digest=lambda: sha(data),
        )["epoch"]
        == 7
    )

    for separator in ("\u0085", " ", " "):
        policy["retired"] = [f"unrelated{separator}review"]
        data = json.dumps(policy).encode()
        assert f"\\u{ord(separator):04x}".encode() in data
        policy_path.write_bytes(data)
        policy_path.chmod(0o600)
        with pytest.raises(ValueError) as denied:
            verify_current_trace(
                root=root,
                path=path,
                scope=scope,
                current=current,
                policy_path=policy_path,
                policy_digest=lambda: sha(data),
            )
        assert denied.value.args == ("TRACE_DENIED",)
