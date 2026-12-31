import json
from pathlib import Path

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_changes import update
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_exit import interrupted as interrupted


def test_offline(args, capsys):
    opts, file = update(args)
    review = run("changes", *opts)
    handoff.main(["changes", *opts, "--brief", "zh"])
    text = capsys.readouterr().out
    assert '"api"' in text and "间隔未知" in text and "未暂存" in text
    assert "new_input" not in text and review["review_sha256"] not in text
    assert run("changes", *opts) == review and "new_input" in file.read_text()


@pytest.mark.parametrize("code,saved", [(0, True), (1, True), (-9, False), (None, False)])
def test_review(interrupted, args, code, saved, capsys):
    opts, file = interrupted(code, saved)
    if code is None:
        with pytest.raises(SystemExit):
            handoff.main(["recover", *opts, "--brief", "en"])
        assert "api" not in capsys.readouterr().out
        return
    action = "review-save" if code == 0 else "recover"
    result = run(action, *opts)
    handoff.main([action, *opts, "--brief", "en"])
    text = capsys.readouterr().out
    assert '"api"' in text and result["review_sha256"] not in text
    assert "def fix" not in text and str(file) not in text
    if code == 0:
        handoff.main(
            [
                "resume",
                "--states",
                str(Path(args[4]).parent),
                "--repo",
                args[2],
                "--project",
                "demo",
                "--task",
                "repair",
                "--review-saved",
                "--brief",
                "en",
            ]
        )
        assert text == capsys.readouterr().out and "Reported" in text
    else:
        assert ("Unknown interval" in text) == (not saved)
        assert "Exit " + str(code) in text
    assert run(action, *opts) == result


# TASK-EXITCLI-13 solo tests. The upstream resume backend (TASK-EXIT-13) is not merged here, so every
# dispatch below goes to a monkeypatched stand-in that only records the call. No client, model or
# real session is touched, and no test depends on how the backend will implement the review.
_RESUME = ["resume", "--states", "/private-states", "--repo", "/repos/demo", "--project", "demo"]
_SESSION = "/private-states/0123456789abcdef0123456789abcdef.json"


def _exit_review():
    """Fields of the private recover preview plus what the backend attaches for an exit review."""
    return dict(
        state="exit_review",
        project="demo",
        task="repair",
        session=_SESSION,
        session_id=Path(_SESSION).stem,
        last_sequence=1,
        exit_code=-9,
        interval="saved",
        changed=["api"],
        sha256={"api": "b" * 64},
        review_sha256="c" * 64,
        next_action="review_then_next_or_close",
    )


@pytest.fixture
def exit_backend(monkeypatch):
    from strata_memory.ops import handoff_resume

    calls = []

    def resume(args):
        calls.append(args)
        return _exit_review()

    monkeypatch.setattr(handoff_resume, "resume", resume)
    return calls


def test_review_exit_parser(exit_backend):
    import argparse

    parser = handoff._parser()
    plain = parser.parse_args(_RESUME)
    assert plain.review_exit is False and plain.review_saved is False
    assert plain.task is None and plain.host is None and plain.guided_stdin is False
    flagged = parser.parse_args([*_RESUME, "--task", "repair", "--review-exit"])
    assert flagged.review_exit is True and flagged.review_saved is False and flagged.task == "repair"
    saved = parser.parse_args([*_RESUME, "--task", "repair", "--review-saved"])
    assert saved.review_saved is True and saved.review_exit is False
    # --brief stays allowed next to --review-exit in both languages.
    for lang in ("zh", "en"):
        brief = parser.parse_args([*_RESUME, "--task", "repair", "--review-exit", "--brief", lang])
        assert brief.review_exit is True and brief.brief == lang
    # Mutually exclusive with --review-saved in either order.
    for pair in (["--review-exit", "--review-saved"], ["--review-saved", "--review-exit"]):
        with pytest.raises(SystemExit):
            parser.parse_args([*_RESUME, "--task", "repair", *pair])
    # Offered for resume only.
    for action in ("continue", "recover", "status", "changes", "inspect"):
        with pytest.raises(SystemExit):
            parser.parse_args([action, "--review-exit"])
    sub = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)][0]
    resume_parser = sub.choices["resume"]
    (brief,) = [a for a in resume_parser._actions if "--brief" in a.option_strings]
    assert "--review-exit" in brief.help and "--review-saved" in brief.help
    (flag,) = [a for a in resume_parser._actions if "--review-exit" in a.option_strings]
    assert isinstance(flag, argparse._StoreTrueAction) and flag.default is False and flag.required is False
    assert exit_backend == []


def test_review_exit_dispatch(exit_backend):
    view = _exit_review()
    # Explicit task, no host, no guided input: exactly one dispatch, result returned untouched.
    assert run(*_RESUME, "--task", "repair", "--review-exit") == view
    assert len(exit_backend) == 1
    sent = exit_backend[0]
    assert sent.review_exit is True and sent.review_saved is False and sent.task == "repair"
    assert sent.host is None and sent.guided_stdin is False and sent.action == "resume"
    # Refused before the backend. No fallback and no second handler.
    for extra in (
        [],
        ["--host", "codex", "--o200k-file", _SESSION],
        ["--guided-stdin"],
        ["--host", "codex", "--o200k-file", _SESSION, "--guided-stdin"],
        ["--session-id", Path(_SESSION).stem],
    ):
        with pytest.raises(ValueError):
            run(*_RESUME, "--review-exit", *extra)
    with pytest.raises(ValueError):
        run(*_RESUME, "--task", "repair", "--review-exit", "--host", "codex", "--o200k-file", _SESSION)
    with pytest.raises(ValueError):
        run(*_RESUME, "--task", "repair", "--review-exit", "--guided-stdin")
    assert len(exit_backend) == 1
    # Other resume paths still reach the backend unchanged.
    assert run(*_RESUME) == view and run(*_RESUME, "--task", "repair", "--session-id", Path(_SESSION).stem) == view
    assert run(*_RESUME, "--task", "repair", "--review-saved", "--host", "codex", "--o200k-file", _SESSION) == view
    guided = ["--task", "repair", "--host", "codex", "--guided-stdin", "--plan-executable", "/bin/codex"]
    assert run(*_RESUME, *guided) == view
    assert [a.review_exit for a in exit_backend[1:]] == [False, False, False, False]
    assert exit_backend[-1].guided_stdin is True and exit_backend[-1].host == "codex"
    assert exit_backend[-2].review_saved is True and exit_backend[-2].host == "codex"


@pytest.mark.parametrize(
    "lang,exit_word,interval_word", [("zh", "退出码 -9", "有已保存断点"), ("en", "Exit -9", "Checkpoint saved")]
)
def test_review_exit_brief(exit_backend, capsys, lang, exit_word, interval_word):
    view = _exit_review()
    handoff.main([*_RESUME, "--task", "repair", "--review-exit", "--brief", lang])
    text = capsys.readouterr().out
    assert exit_word in text and interval_word in text and '"api"' in text and '"repair"' in text
    # Secret: the approval digest, source digests and the private session path never reach the brief.
    assert view["review_sha256"] not in text and view["sha256"]["api"] not in text
    assert _SESSION not in text and Path(_SESSION).stem not in text
    assert "def fix" not in text and "unavailable" not in text and "review_then_next_or_close" not in text
    assert not text.lstrip().startswith("{")
    assert len(exit_backend) == 1
    # Without --brief the same dispatch keeps its JSON output, including the digest for a later approval.
    handoff.main([*_RESUME, "--task", "repair", "--review-exit"])
    assert json.loads(capsys.readouterr().out) == view and len(exit_backend) == 2


# TASK-DRIFTCLI-14 solo tests. The upstream resume backend (TASK-DRIFT-14) is not merged here, so every
# dispatch below goes to a monkeypatched stand-in that only records the call. No client, model or real
# session is touched, and no test depends on how the backend will implement the review.
_STALE = "/private-states/abcdef0123456789abcdef0123456789.json"
_HEAD = "d" * 40
_PREVIOUS = "e" * 40


def _drift_review():
    """Fields of the private changes preview plus what the backend attaches for a stale drift review."""
    return dict(
        state="workspace_review",
        project="demo",
        task="repair",
        session=_STALE,
        session_id=Path(_STALE).stem,
        checkpoint_state="stale",
        interval="unknown",
        last_sequence=1,
        previous_head=_PREVIOUS,
        head=_HEAD,
        worktree={"api": {"index": "differs_from_head", "worktree": "differs_from_index"}},
        changes=dict(state="compared", direct=["api"], recheck=[]),
        sha256={"api": "b" * 64},
        checks="revalidate",
        review_sha256="c" * 64,
        next_action="review_before_transfer",
    )


@pytest.fixture
def drift_backend(monkeypatch):
    from strata_memory.ops import handoff_resume

    calls = []

    def resume(args):
        calls.append(args)
        return _drift_review()

    monkeypatch.setattr(handoff_resume, "resume", resume)
    return calls


def test_review_changes_parser(drift_backend):
    import argparse

    parser = handoff._parser()
    plain = parser.parse_args(_RESUME)
    assert plain.review_changes is False and plain.review_saved is False and plain.review_exit is False
    assert plain.task is None and plain.host is None and plain.guided_stdin is False
    flagged = parser.parse_args([*_RESUME, "--task", "repair", "--review-changes"])
    assert flagged.review_changes is True and flagged.review_saved is False and flagged.review_exit is False
    assert flagged.task == "repair" and flagged.host is None and flagged.guided_stdin is False
    # Linear history only: resume never offers --include-merges, so a drift review cannot request it.
    assert not hasattr(flagged, "include_merges")
    # --brief stays allowed next to --review-changes in both languages.
    for lang in ("zh", "en"):
        brief = parser.parse_args([*_RESUME, "--task", "repair", "--review-changes", "--brief", lang])
        assert brief.review_changes is True and brief.brief == lang
    # Mutually exclusive with both existing review flags, in either order.
    for other in ("--review-saved", "--review-exit"):
        for pair in (["--review-changes", other], [other, "--review-changes"]):
            with pytest.raises(SystemExit):
                parser.parse_args([*_RESUME, "--task", "repair", *pair])
    # Offered for resume only.
    for action in ("continue", "recover", "status", "changes", "inspect"):
        with pytest.raises(SystemExit):
            parser.parse_args([action, "--review-changes"])
    sub = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)][0]
    resume_parser = sub.choices["resume"]
    (brief,) = [a for a in resume_parser._actions if "--brief" in a.option_strings]
    assert "--review-changes" in brief.help and "--review-saved" in brief.help and "--review-exit" in brief.help
    (flag,) = [a for a in resume_parser._actions if "--review-changes" in a.option_strings]
    assert isinstance(flag, argparse._StoreTrueAction) and flag.default is False and flag.required is False
    # All six review and measurement flags share one mutually exclusive group.
    (group,) = [g for g in resume_parser._mutually_exclusive_groups if flag in g._group_actions]
    names = {opt for a in group._group_actions for opt in a.option_strings}
    assert names == {
        "--review-saved",
        "--review-exit",
        "--review-changes",
        "--review-outcome",
        "--plan-budget",
        "--check-delivery",
    }
    assert drift_backend == []


def test_review_changes_dispatch(drift_backend):
    view = _drift_review()
    # Explicit task, no host, no guided input: exactly one dispatch, result returned untouched.
    assert run(*_RESUME, "--task", "repair", "--review-changes") == view
    assert len(drift_backend) == 1
    sent = drift_backend[0]
    assert sent.review_changes is True and sent.review_saved is False and sent.review_exit is False
    assert sent.task == "repair" and sent.host is None and sent.guided_stdin is False
    assert sent.action == "resume" and sent.session_id is None and sent.workspace is None
    # Selectors and the exact session id are passed through for the backend to resolve or refuse.
    assert run(*_RESUME, "--task", "repair", "--session-id", Path(_STALE).stem, "--review-changes") == view
    assert run(*_RESUME, "--task", "repair", "--module", "demo", "--review-changes") == view
    assert [a.session_id for a in drift_backend[1:]] == [Path(_STALE).stem, None]
    assert drift_backend[2].module == "demo"
    # Refused before the backend. No fallback and no second handler.
    for extra in (
        [],
        ["--host", "codex", "--o200k-file", _STALE],
        ["--guided-stdin"],
        ["--host", "codex", "--o200k-file", _STALE, "--guided-stdin"],
        ["--session-id", Path(_STALE).stem],
    ):
        with pytest.raises(ValueError):
            run(*_RESUME, "--review-changes", *extra)
    with pytest.raises(ValueError):
        run(*_RESUME, "--task", "repair", "--review-changes", "--host", "codex", "--o200k-file", _STALE)
    with pytest.raises(ValueError):
        run(*_RESUME, "--task", "repair", "--review-changes", "--guided-stdin")
    assert len(drift_backend) == 3
    # Plain resume and the other review paths still reach the backend unchanged.
    assert run(*_RESUME) == view and run(*_RESUME, "--task", "repair", "--review-exit") == view
    assert run(*_RESUME, "--task", "repair", "--review-saved", "--host", "codex", "--o200k-file", _STALE) == view
    guided = ["--task", "repair", "--host", "codex", "--guided-stdin", "--plan-executable", "/bin/codex"]
    assert run(*_RESUME, *guided) == view
    assert [a.review_changes for a in drift_backend[3:]] == [False, False, False, False]
    assert drift_backend[-2].review_saved is True and drift_backend[-2].host == "codex"
    assert drift_backend[-3].review_exit is True and drift_backend[-3].host is None
    assert drift_backend[-1].guided_stdin is True and drift_backend[-1].host == "codex"


@pytest.mark.parametrize(
    "lang,interval_word,direct_word",
    [("zh", "间隔未知，需重新核验", "直接变化"), ("en", "Unknown interval. Revalidate.", "Direct changes")],
)
def test_review_changes_brief(drift_backend, capsys, lang, interval_word, direct_word):
    view = _drift_review()
    handoff.main([*_RESUME, "--task", "repair", "--review-changes", "--brief", lang])
    text = capsys.readouterr().out
    assert interval_word in text and direct_word in text and '"api"' in text and '"repair"' in text
    # Stale drift is shown as head movement, both ends truncated like the changes preview.
    assert _HEAD[:12] in text and _PREVIOUS[:12] in text and _HEAD not in text and _PREVIOUS not in text
    # Secret: the approval digest, source digests and the private session path never reach the brief.
    assert view["review_sha256"] not in text and view["sha256"]["api"] not in text
    assert _STALE not in text and Path(_STALE).stem not in text
    assert "review_before_transfer" not in text and "checkpoint_state" not in text
    assert "unavailable" not in text and "def fix" not in text and not text.lstrip().startswith("{")
    assert len(drift_backend) == 1
    # Without --brief the same dispatch keeps its JSON output, including the digest for a later approval.
    handoff.main([*_RESUME, "--task", "repair", "--review-changes"])
    assert json.loads(capsys.readouterr().out) == view and len(drift_backend) == 2


# JOIN-13: the real parser/dispatch (TASK-EXITCLI-13) on top of the real resume backend (TASK-EXIT-13), against a
# real Git repository with a confirmed nonzero exit and no save. CLI only; no backend stand-in, no probing of internals.
def test_join13_exit(interrupted, args, capsys):
    from pathlib import Path

    from strata_memory.ops import handoff
    from tests.test_handoff_cli import run

    opts, file = interrupted(-9, False)
    session = Path(opts[1])
    states, repo = str(session.parent.parent), args[2]
    # The operator only knows the states directory, the checkout, the project and the task: no session file.
    selectors = ["resume", "--states", states, "--repo", repo, "--project", "demo", "--task", "repair"]
    private = run("recover", *opts)
    status = run("status", *opts)
    assert private["state"] == "exit_review" and private["interval"] == "unknown"
    assert status["state"] == "review_required" and status["review_options"] == ["recover", "changes"]

    # No --brief first: the reviewed interruption must be an exit review, not a pending status.
    result = run(*selectors, "--review-exit")
    assert result["state"] == "exit_review"
    # Every field of the private recover preview, including its exact digest, plus the session metadata.
    assert result == dict(
        private, session=str(session), session_id=session.stem, next_action="review_then_next_or_close"
    )
    assert result["exit_code"] == -9 and result["changed"] == ["api"] and "def fix" not in str(result)
    # Control without --review-exit: the same selection only reports the pending exit, never a review or digest.
    control = run(*selectors)
    assert control["state"] == "review_required" and "review_sha256" not in control
    assert control["next_action"] == "review_exit_or_workspace_or_close" and control["session"] == str(session)
    # The exact session selector repeats the identical review.
    assert run(*selectors, "--session-id", session.stem, "--review-exit") == result

    # Bilingual brief: exit, unknown interval and changed alias only. No path, digest or content.
    for lang, exit_word, interval_word in (("zh", "退出码 -9", "间隔未知"), ("en", "Exit -9", "Unknown interval")):
        handoff.main([*selectors, "--review-exit", "--brief", lang])
        text = capsys.readouterr().out
        assert exit_word in text and interval_word in text and '"api"' in text and '"repair"' in text
        assert "review_then_next_or_close" not in text and not text.lstrip().startswith("{")
        for secret in (result["review_sha256"], result["sha256"]["api"], str(session), session.stem, states, repo):
            assert secret not in text
        assert "def fix" not in text
    # Reviews never write: same worktree file, same status, same recover preview with the same digest.
    assert file.read_text() == "def fix(): pass"
    assert run("status", *opts) == status and run("recover", *opts) == private

    # Separately, an explicit local approval moves the reviewed exit to a synthetic Codex successor. No real host.
    successor = run("next", *opts, "--approve-transfer", "--recover-sha256", private["review_sha256"])["session"]
    assert successor != str(session) and file.read_text() == "def fix(): pass"
    view = run("inspect", "--session", successor, "--host", "codex", "--o200k-file", str(file), "--total", "32000")
    point = view["packet"]["blocks"]["checkpoint"]
    assert view["host"] == "codex" and point["sequence"] == 2 and point["completed"] == "interrupted"
    assert point["recovery"]["interval"] == "unknown"
    with pytest.raises(ValueError):
        run("next", *opts, "--approve-transfer", "--recover-sha256", private["review_sha256"])
    assert run("close", "--session", successor) == {"state": "revoked"}


# JOIN-14: the real parser/dispatch (TASK-DRIFTCLI-14) on top of the real resume backend (TASK-DRIFT-14), against a
# real Git repository whose unstarted checkpoint went stale through offline edits. CLI only: no backend stand-in, no
# probing of internals, no client and no real launch.
def test_join14_drift(args, monkeypatch, capsys):
    opts, file = update(args)
    session = Path(opts[1])
    states, repo = str(session.parent.parent), args[2]
    content = file.read_text()
    # The operator only knows the states directory, the checkout, the project and the task: no session file.
    selectors = ["resume", "--states", states, "--repo", repo, "--project", "demo", "--task", "repair"]
    status = run("status", *opts)
    assert status["state"] == "not_started"
    direct = run("changes", *opts)
    assert direct["state"] == "workspace_review" and direct["interval"] == "unknown"
    assert direct["changes"]["direct"] == ["api"] and direct["worktree"]["api"]["worktree"] == "differs_from_index"
    assert "new_input" not in str(direct)

    # No --brief first: the stale unstarted checkpoint must be a workspace review, not a pending status.
    result = run(*selectors, "--review-changes")
    assert result["state"] == "workspace_review"
    # Every field of the private changes preview, including its exact digest, plus the session metadata.
    assert result == dict(direct, session=str(session), session_id=session.stem, checkpoint_state="stale")
    assert result["review_sha256"] == direct["review_sha256"]
    assert result["next_action"] == "review_before_transfer"
    assert "after_save" not in result and "cold_sha256" not in result and "new_input" not in str(result)
    # Control without --review-changes: the same selection only reports the pending start, never a review or digest.
    control = run(*selectors)
    assert control["state"] == "not_started"
    assert control == dict(
        status,
        project="demo",
        task="repair",
        session=str(session),
        checkpoint_state="stale",
        next_action="review_workspace",
    )
    assert "review_sha256" not in control
    # The exact session selector repeats the identical review.
    assert run(*selectors, "--session-id", session.stem, "--review-changes") == result

    # Bilingual brief: unknown interval, head movement and the changed alias only. No source, path or digest.
    for lang, interval_word, direct_word in (
        ("zh", "间隔未知，需重新核验", "直接变化"),
        ("en", "Unknown interval. Revalidate.", "Direct changes"),
    ):
        handoff.main([*selectors, "--review-changes", "--brief", lang])
        text = capsys.readouterr().out
        assert interval_word in text and direct_word in text and '"api"' in text and '"repair"' in text
        assert direct["head"][:12] in text and direct["previous_head"][:12] in text
        assert "review_before_transfer" not in text and "checkpoint_state" not in text
        assert not text.lstrip().startswith("{")
        for secret in (
            result["review_sha256"],
            result["sha256"]["api"],
            str(session),
            session.stem,
            states,
            repo,
            "new_input",
            "def sample",
        ):
            assert secret not in text
    # Reviews never write: same worktree file, same status, same direct changes preview with the same digest.
    assert file.read_text() == content and run("status", *opts) == status and run("changes", *opts) == direct

    # Offline edits after the review: the reviewed approval is stale and must be rejected, nothing overwritten.
    file.write_text("def sample(new_input, extra): return new_input + extra")
    current = file.read_bytes()
    stale = ["next", *opts, "--approve-transfer", "--refresh-sha256", result["review_sha256"], "--edit", "api"]
    with pytest.raises(ValueError):
        run(*stale)
    assert file.read_bytes() == current and run("status", *opts) == status

    # Separately, a fresh review of the new drift and an explicit local approval move the stale checkpoint to a
    # synthetic Codex successor. No real host, no launch and no file overwrite.
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", lambda *a, **k: pytest.fail("launch"))
    fresh = run(*selectors, "--review-changes")
    assert fresh["state"] == "workspace_review" and fresh["checkpoint_state"] == "stale"
    assert fresh["review_sha256"] != result["review_sha256"] and fresh["sha256"]["api"] != result["sha256"]["api"]
    assert fresh == dict(run("changes", *opts), session=str(session), session_id=session.stem, checkpoint_state="stale")
    approval = ["next", *opts, "--approve-transfer", "--refresh-sha256", fresh["review_sha256"], "--edit", "api"]
    new = run(*approval)
    assert new["sequence"] == 2 and new["session"] != str(session) and file.read_bytes() == current
    view = run("inspect", "--session", new["session"], "--host", "codex", "--o200k-file", str(file), "--total", "32000")
    point = view["packet"]["blocks"]["checkpoint"]
    assert view["host"] == "codex" and point["sequence"] == 2 and point["completed"] == "workspace_changed"
    assert point["recovery"]["interval"] == "unknown"
    # Each approval is single use: neither the fresh nor the stale digest transfers twice.
    with pytest.raises(ValueError):
        run(*approval)
    with pytest.raises(ValueError):
        run(*stale)
    assert file.read_bytes() == current
    assert run("close", "--session", new["session"]) == {"state": "revoked"}
