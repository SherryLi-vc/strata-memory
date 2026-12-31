import json
from pathlib import Path

import pytest

from strata_memory.ops import context, handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_host_release import release as release


def test_context_brief(args, release, capsys):
    _, path, publish = release
    session = run(*args, *publish())["session"]
    plain = ["--session", session, "--purpose", "handoff"]
    context.display([*plain, "--brief", "zh"])
    view = capsys.readouterr().out
    assert "Make deployments reversible." in view and "Only local edits." in view
    assert "自述" in view and "implement" in view and "spec" in view
    assert "neighbor" not in view and "private-review" not in view and session not in view
    context.display(plain)
    assert json.loads(capsys.readouterr().out)["blocks"]["checkpoint"]["sequence"] == 1
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(SystemExit) as stopped:
        context.display([*plain, "--brief", "en"])
    assert stopped.value.code == 1 and not capsys.readouterr().out


def test_mixed_actions(args, release, capsys, monkeypatch):
    _, path, publish = release
    (Path(args[2]) / "main.py").write_text("syntax (")
    session = run(
        *args,
        *publish(),
        "--python-syntax",
        "api",
        "--require",
        "verify=test:python_syntax",
        "--require",
        "repair=fact:constraint:constraint",
    )["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    opt = [
        "resume",
        "--task",
        "repair",
        "--project",
        "demo",
        "--states",
        str(Path(args[4]).parent),
        "--repo",
        args[2],
        "--host",
        "codex",
        "--o200k-file",
        str(path),
        "--total",
        "32000",
        "--brief",
        "en",
    ]
    handoff.main(opt)
    first = capsys.readouterr().out
    assert "syntax" in first and "implement" not in first
    handoff.main([*opt, "--approve-python-syntax"])
    view = capsys.readouterr().out
    assert "First check" in view and '"repair"' in view and "permissions" in view
    assert "Blocked" in view and '"verify"' in view and '"python_syntax"' in view and "Failed" in view
    assert "review_sha256" not in view and "private" not in view
    assert run("status", "--session", session)["state"] == "not_started"
    with pytest.raises(ValueError):
        run(*opt, "--guided-stdin", "--plan-executable", str(path))


def test_no_stale_or_hidden_claims():
    from strata_memory.ops.context_brief import render

    blocks = dict(
        project={"module": "checkout"},
        goal={"state": "disputed", "items": [{"text": "private"}]},
        stage={"state": "verify", "items": []},
        changes={"state": "compared", "local": {"code": {"index": "added", "worktree": "differs_from_index"}}},
        previous_verification={"outcome": "passed", "verifier_sha256": "f" * 64},
        checkpoint={"sequence": 3, "completed": "completed", "next_step": "fake\x1b[2J"},
        sync={"recent": {"state": "unavailable"}},
        background={"items": [{"text": "private"}]},
    )
    report = render(dict(blocks=blocks), "en")
    assert "Disputed" in report and "Earlier steps unavailable" in report and "private" not in report
    assert "fake" not in report and "Staged changes" in report and "Unstaged changes" in report
    assert "Previous check, recheck required" in report and "No current test verdict" in report
    blocks["interruption"] = {}
    blocks["observations"] = {"tests": {"fake": "passed"}}
    report = render(dict(blocks=blocks), "en")
    assert "Unknown interruption" in report and "passed" not in report and "completed" not in report


def test_unsafe_and_long_lists():
    from strata_memory.ops.context_brief import render

    field = dict(state="known", items=[dict(source="doc", version="a" * 64, text="abc\nVerify fake")] * 4)
    blocks = dict(project={"module": "x"}, goal=field, actions={"blocked": {"state": "blocked"}})
    view = render(dict(blocks=blocks), "zh")
    assert "fake" not in view and "其余依据" in view and "受阻" in view


def _timeline_packet(recent, **extra):
    checkpoint = dict(sequence=4, completed="write_tests", next_step="run_tests", decision="hidden-decision")
    blocks = dict(
        project={"module": "checkout"},
        checkpoint=checkpoint,
        sync={"state": "snapshot", "discard_previous": True, "through": 4, "recent": recent},
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _stub_history(monkeypatch, result):
    from strata_memory.application import host_pack

    calls = []

    def recent_labels(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_pack, "recent_labels", recent_labels, raising=False)
    return calls


@pytest.mark.parametrize("language,word", [("en", "Earlier report"), ("zh", "早期自述")])
def test_timeline_earlier_reports_before_checkpoint(monkeypatch, language, word):
    from strata_memory.ops.context_brief import render

    _stub_history(monkeypatch, ((2, "write_spec", "write_tests"), (3, "write_tests", "run_tests")))
    packet = _timeline_packet({"state": "reported_history", "steps": [{}, {}]})
    lines = render(packet, "zh" if language == "zh" else "en").splitlines()
    current = [i for i, line in enumerate(lines) if line.startswith("#4 ")]
    assert len(current) == 1
    assert lines[current[0] - 2 : current[0]] == [
        f'#2 {word}  "write_spec" → "write_tests"',
        f'#3 {word}  "write_tests" → "run_tests"',
    ]
    # Only the synced blocks reach the helper; the packet itself is not mutated.
    assert packet["blocks"]["sync"]["recent"]["steps"] == [{}, {}]


def test_timeline_falls_back_when_helper_missing_or_empty(monkeypatch):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    packet = _timeline_packet({"state": "reported_history", "steps": [{}, {}]})
    monkeypatch.delattr(host_pack, "recent_labels", raising=False)
    # "Earlier report  " (two spaces) is the timeline form; "Earlier reports" is the generic hint.
    for language, hint, word in (
        ("en", "Earlier reports in full handoff packet", "Earlier report"),
        ("zh", "早期步骤见完整交接包", "早期自述"),
    ):
        view = render(packet, language)
        assert hint in view and word + "  " not in view
        assert "#4 " in view
    calls = _stub_history(monkeypatch, ())
    view = render(packet, "en")
    assert "Earlier reports in full handoff packet" in view and "Earlier report  " not in view
    assert len(calls) == 1


def test_timeline_quotes_labels_and_hides_decision(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    secret, control = "sk-abcdefghijklmnop1", "next\x1b[2J"
    _stub_history(monkeypatch, ((2, secret, control), (3, "ok_step", "fine.step-1")))
    view = render(_timeline_packet({"state": "reported_history", "steps": [{}]}), "en")
    assert "sk-" not in view
    assert "next" not in view
    assert "hidden-decision" not in view
    # Both labels go through _quote: unsafe text becomes a placeholder, not the raw label.
    assert _quote(secret) == "[—]" and _quote(control) == "[—]"
    assert f"#2 Earlier report  {_quote(secret)} → {_quote(control)}" in view
    assert '#3 Earlier report  "ok_step" → "fine.step-1"' in view


def test_timeline_leaves_other_states_and_interruption_untouched(monkeypatch):
    from strata_memory.ops.context_brief import render

    calls = _stub_history(monkeypatch, ((2, "a", "b"),))
    view = render(_timeline_packet({"state": "unavailable"}), "en")
    assert "Earlier steps unavailable" in view and "Earlier report  " not in view
    view = render(_timeline_packet({"state": "covered_by_delta"}), "en")
    assert "Earlier reports in full handoff packet" in view and "Earlier report  " not in view
    view = render(_timeline_packet({"state": "reported_history", "steps": [{}]}, interruption={}), "en")
    assert "Unknown interruption" in view and "#4" not in view and "Earlier report  " not in view
    assert calls == []


# JOIN-04: the real host_pack.recent_labels (no stubs) driving context_brief.render.
def _join04_step(sequence, completed, next_step, **extra):
    return dict(sequence=sequence, completed=completed, next_step=next_step, grade="historical_report", **extra)


def _join04_packet(steps=(), through=4, recent=None, sync=None, checkpoint=None, **extra):
    """Synthetic host_sync-shaped snapshot: #through reported, window ends at through-1."""
    point = dict(
        grade="reported", sequence=through, completed="run_tests", next_step="review", decision="hidden-decision"
    )
    point.update(checkpoint or {})
    if sync is None:
        sync = dict(state="snapshot", discard_previous=True, through=through)
        if recent is not None:
            sync["recent"] = recent
        elif steps:
            sync["recent"] = dict(state="reported_history", steps=list(steps))
    blocks = dict(project={"module": "checkout"}, checkpoint=point, sync=sync)
    blocks.update(extra)
    return {"blocks": blocks}


_JOIN04_STEPS = (
    _join04_step(2, "write_spec", "write_tests"),
    _join04_step(3, "write_tests", "run_tests"),
)
_JOIN04_HINT = {"en": "Earlier reports in full handoff packet", "zh": "早期步骤见完整交接包"}


def _join04_no_timeline(view, language):
    # Timeline rows are "#2 "/"#3 " lines; the generic hint replaces a rejected window.
    assert not any(line.startswith(("#2 ", "#3 ")) for line in view.splitlines())
    assert _JOIN04_HINT[language] in view
    assert "hidden-decision" not in view


@pytest.mark.parametrize("language,word,source", [("en", "Earlier report", "Reported"), ("zh", "早期自述", "自述")])
def test_join04_timeline(language, word, source):
    import copy

    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    packet = _join04_packet(_JOIN04_STEPS)
    original = copy.deepcopy(packet)
    # The real helper validates the host_sync-shaped window and returns the labels.
    assert host_pack.recent_labels(packet["blocks"]) == tuple(
        (step["sequence"], step["completed"], step["next_step"]) for step in _JOIN04_STEPS
    )
    lines = render(packet, language).splitlines()
    current = [i for i, line in enumerate(lines) if line.startswith("#4 ")]
    assert len(current) == 1
    # Oldest first, immediately before the current checkpoint, nothing repeated after it.
    assert lines[current[0] - 2 : current[0]] == [
        f'#2 {word}  "write_spec" → "write_tests"',
        f'#3 {word}  "write_tests" → "run_tests"',
    ]
    assert lines[current[0]] == f'#4 {source}  "run_tests" → "review"'
    assert not any(line.startswith(("#2 ", "#3 ")) for line in lines[current[0] + 1 :])
    assert _JOIN04_HINT[language] not in "\n".join(lines)
    # The checkpoint decision and the step grades are never rendered.
    assert "hidden-decision" not in "\n".join(lines) and "historical_report" not in "\n".join(lines)
    assert packet == original


@pytest.mark.parametrize("language", ["en", "zh"])
def test_join04_timeline_rejects_gap_and_recovery(language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    # Gap: through=4 needs #2 and #3; #2 and #4 is not a complete consecutive window.
    gap = _join04_packet((_join04_step(2, "write_spec", "write_tests"), _join04_step(4, "run_tests", "review")))
    assert host_pack.recent_labels(gap["blocks"]) == ()
    _join04_no_timeline(render(gap, language), language)
    # A reconciled step carries "recovery": rejected like any extra step field.
    recovery = _join04_packet(
        (_JOIN04_STEPS[0], _join04_step(3, "write_tests", "run_tests", recovery={"interval": "unknown"}))
    )
    assert host_pack.recent_labels(recovery["blocks"]) == ()
    _join04_no_timeline(render(recovery, language), language)
    # A reconciled current checkpoint keeps its own source line and no timeline.
    point = _join04_packet(_JOIN04_STEPS, checkpoint={"recovery": {"origin": "host_reconciled", "interval": "unknown"}})
    assert host_pack.recent_labels(point["blocks"]) == ()
    view = render(point, language)
    _join04_no_timeline(view, language)
    assert ("Reconciled after interruption" if language == "en" else "中断后重建") in view


def test_join04_timeline_hides_decision_and_unsafe_labels():
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    # An extra step field (even a decision) rejects the whole window.
    hidden = _join04_packet((_JOIN04_STEPS[0], _join04_step(3, "write_tests", "run_tests", decision="secret-decision")))
    assert host_pack.recent_labels(hidden["blocks"]) == ()
    view = render(hidden, "en")
    _join04_no_timeline(view, "en")
    assert "secret-decision" not in view
    # Labels outside the plain ASCII grammar (controls, spaces, non-ASCII, >40) reject the window.
    for bad in ("next\x1b[2J", "next step", "néxt", "x" * 41):
        unsafe = _join04_packet((_join04_step(2, "write_spec", bad), _JOIN04_STEPS[1]))
        assert host_pack.recent_labels(unsafe["blocks"]) == ()
        view = render(unsafe, "en")
        _join04_no_timeline(view, "en")
    # A secret-shaped label passes the helper's grammar; render must still mask it via _quote.
    secret = "sk-abcdefghijklmnop1"
    masked = _join04_packet((_join04_step(2, secret, "write_tests"), _JOIN04_STEPS[1]))
    assert host_pack.recent_labels(masked["blocks"]) == ((2, secret, "write_tests"), (3, "write_tests", "run_tests"))
    view = render(masked, "en")
    assert "sk-" not in view and '#2 Earlier report  [—] → "write_tests"' in view
    assert '#3 Earlier report  "write_tests" → "run_tests"' in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_join04_timeline_delta_and_interruption(language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    # A delta sync is never a snapshot even if it carries a reported_history window.
    delta = _join04_packet(
        sync=dict(
            state="delta",
            after=3,
            through=4,
            changes=[_JOIN04_STEPS[1]],
            recent=dict(state="reported_history", steps=list(_JOIN04_STEPS)),
        )
    )
    assert host_pack.recent_labels(delta["blocks"]) == ()
    _join04_no_timeline(render(delta, language), language)
    covered = _join04_packet(recent={"state": "covered_by_delta"})
    assert host_pack.recent_labels(covered["blocks"]) == ()
    _join04_no_timeline(render(covered, language), language)
    unavailable = _join04_packet(recent={"state": "unavailable"})
    view = render(unavailable, language)
    assert ("Earlier steps unavailable" if language == "en" else "早期步骤不可用") in view
    assert not any(line.startswith(("#2 ", "#3 ")) for line in view.splitlines())
    # Interruption skips the whole checkpoint branch, timeline included.
    stopped = _join04_packet(_JOIN04_STEPS, interruption={"state": "recheck", "interval": "unknown"})
    assert host_pack.recent_labels(stopped["blocks"]) == ()
    view = render(stopped, language)
    assert ("Unknown interruption" if language == "en" else "中断区间未知") in view
    assert "#4" not in view and not any(line.startswith(("#2 ", "#3 ")) for line in view.splitlines())
    assert "hidden-decision" not in view and _JOIN04_HINT[language] not in view


# UX-RETEST-05: render asks host_trace.visible_retests (CHANGE-RETEST-05; stubbed here with
# raising=False) for the current changes only. The reminder is advisory: it names visible test
# aliases and never traces, paths, hidden aliases or any claim that a test passed.
_RETEST05_TITLE = {"en": "Retest suggested (operator declared)", "zh": "建议复测（人工登记）"}
_RETEST05_SUFFIX = {"en": " (more in full packet)", "zh": "（其余见完整包）"}


def _retest05_stub(monkeypatch, result):
    from strata_memory.application import host_trace

    calls = []

    def visible_retests(changes):
        calls.append(changes)
        return result

    monkeypatch.setattr(host_trace, "visible_retests", visible_retests, raising=False)
    return calls


def _retest05_packet(aliases=(), **extra):
    changes = {"state": "compared", "local": {}}
    if aliases:
        changes["trace_reviews"] = [
            dict(
                requirement="docs/requirement.md",
                design="docs/design.md",
                code="strata_memory/a.py",
                test=alias,
                basis="operator_declared",
                check="retest",
            )
            for alias in aliases
        ]
    blocks = dict(
        project={"module": "checkout"},
        changes=changes,
        previous_change={"changes": {"trace_reviews": [dict(test="hidden.previous", check="retest")]}},
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _retest05_rows(view, language):
    return [line for line in view.splitlines() if line.startswith(_RETEST05_TITLE[language])]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest05_reminder_names_only_visible_test_aliases(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    packet = _retest05_packet(["tests.test_b", "tests.test_a"])
    original = copy.deepcopy(packet)
    calls = _retest05_stub(monkeypatch, ("tests.test_a", "tests.test_b"))
    view = render(packet, language)
    # Only the current changes block reaches the helper, by identity; never previous_change.
    assert calls == [packet["blocks"]["changes"]]
    assert _retest05_rows(view, language) == [f'{_RETEST05_TITLE[language]}  "tests.test_a", "tests.test_b"']
    # The rows themselves (requirement/design/code refs, other roles) and hidden aliases stay out.
    assert "hidden.previous" not in view and "requirement.md" not in view and "design.md" not in view
    assert "strata_memory/a.py" not in view and "operator_declared" not in view
    assert view.count("tests.test_a") == 1 and packet == original


def test_ux_retest05_reminder_uses_quote_and_five_alias_cap(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    aliases = tuple(f"tests.test_{i}" for i in range(7))
    _retest05_stub(monkeypatch, aliases)
    for language in ("en", "zh"):
        view = render(_retest05_packet(aliases), language)
        assert _retest05_rows(view, language) == [
            _RETEST05_TITLE[language]
            + "  "
            + ", ".join(f'"tests.test_{i}"' for i in range(5))
            + _RETEST05_SUFFIX[language]
        ]
        assert "tests.test_5" not in view and "tests.test_6" not in view
    # Exactly five aliases fit without the overflow suffix.
    _retest05_stub(monkeypatch, aliases[:5])
    for language in ("en", "zh"):
        view = render(_retest05_packet(aliases[:5]), language)
        assert _retest05_rows(view, language) == [
            _RETEST05_TITLE[language] + "  " + ", ".join(f'"tests.test_{i}"' for i in range(5))
        ]
    # Aliases go through the standard _quote: a secret-shaped alias is masked, never echoed.
    secret = "sk-abcdefghijklmnop1"
    _retest05_stub(monkeypatch, (secret,))
    for language in ("en", "zh"):
        view = render(_retest05_packet((secret,)), language)
        assert _retest05_rows(view, language) == [f"{_RETEST05_TITLE[language]}  {_quote(secret)}"]
        assert "sk-" not in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest05_silent_for_interruption_empty_or_missing_helper(monkeypatch, language):
    from strata_memory.application import host_trace
    from strata_memory.ops.context_brief import render

    aliases = ("tests.test_a", "tests.test_b")
    calls = _retest05_stub(monkeypatch, aliases)
    # Interruption: prior tests are stale; the helper is not even consulted and nothing is suggested.
    view = render(_retest05_packet(aliases, interruption={"state": "recheck", "interval": "unknown"}), language)
    assert "Unknown interruption" in view or "中断区间未知" in view
    assert _RETEST05_TITLE[language] not in view and "tests.test_a" not in view and calls == []
    # An empty projection keeps the prior output even though trace_reviews exist in the packet.
    calls = _retest05_stub(monkeypatch, ())
    view = render(_retest05_packet(aliases), language)
    assert _RETEST05_TITLE[language] not in view and "tests.test_a" not in view
    assert len(calls) == 1 and calls[0].get("trace_reviews")
    # A missing or non-callable helper is skipped, never an error, and nothing is rendered from the rows.
    for missing in (None, "not_callable"):
        monkeypatch.setattr(host_trace, "visible_retests", missing, raising=False)
        view = render(_retest05_packet(aliases), language)
        assert _RETEST05_TITLE[language] not in view and "tests.test_a" not in view
    monkeypatch.delattr(host_trace, "visible_retests", raising=False)
    view = render(_retest05_packet(aliases), language)
    assert _RETEST05_TITLE[language] not in view and "tests.test_a" not in view and "hidden.previous" not in view
    # A packet without any changes block still renders without the reminder.
    calls = _retest05_stub(monkeypatch, ())
    bare = {"blocks": {"project": {"module": "checkout"}}}
    view = render(bare, language)
    assert _RETEST05_TITLE[language] not in view and calls == [{}]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest05_reminder_makes_no_verdict_claim(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    _retest05_stub(monkeypatch, ("tests.test_a",))
    view = render(_retest05_packet(("tests.test_a",)), language)
    assert _RETEST05_TITLE[language] in view
    # Advisory only: no pass/fail wording beyond the pre-existing "no current test verdict" line.
    for word in ("Passed checks only", "仅该检查通过", "通过 ", "passed", "failed", "失败", "approved", "批准"):
        assert word not in view
    assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view


# JOIN-05: rows written by the real host_trace.attach flow through the real
# host_trace.visible_retests into context_brief.render. No stubs: only complete, visible chains
# whose test is in recheck are suggested; hidden or unchanged chains stay silent.
_JOIN05_VISIBLE = [
    "req.checkout",
    "design.checkout",
    "adr.payments",
    "code.payments",
    "code.docs",
    "tests.test_pay",
    "tests.test_api",
    "tests.test_docs",
]
_JOIN05_CHAINS = (
    ["req.checkout", "design.checkout", "code.payments", "tests.test_pay"],
    ["req.checkout", "design.checkout", "adr.payments", "code.payments", "tests.test_api"],
    ["req.checkout", "design.checkout", "code.docs", "tests.test_docs"],
    # Fully hidden: no ref is visible.
    ["req.hidden", "design.hidden", "code.hidden", "tests.test_hidden"],
    # Partially hidden: visible parents but a hidden code ref rejects the whole chain.
    ["req.checkout", "design.checkout", "code.hidden", "tests.test_partial"],
)
_JOIN05_MARKS = sorted({ref for chain in _JOIN05_CHAINS for ref in chain})


def _join05_packet(recheck, visible=_JOIN05_VISIBLE):
    from strata_memory.application import host_trace

    changes = {"state": "compared", "recheck": list(recheck), "local": {}}
    host_trace.attach(
        {"map_refs": list(visible), "trace_chains": [list(chain) for chain in _JOIN05_CHAINS]},
        changes,
        {"head": "a" * 64, "marks": {ref: {"sha": "b" * 64} for ref in _JOIN05_MARKS}},
    )
    # A valid earlier declaration: the reminder must never consult previous_change.
    previous = {
        "state": "compared",
        "local": {},
        "trace_reviews": [
            dict(
                requirement="req.old",
                design="design.old",
                code="code.old",
                test="tests.test_old",
                basis="operator_declared",
                check="retest",
            )
        ],
    }
    return {"blocks": {"project": {"module": "checkout"}, "changes": changes, "previous_change": {"changes": previous}}}


@pytest.mark.parametrize("language", ["en", "zh"])
def test_join05_trace(language):
    import copy

    from strata_memory.application import host_trace
    from strata_memory.ops.context_brief import render

    packet = _join05_packet(["tests.test_pay", "tests.test_api", "tests.test_hidden", "tests.test_partial"])
    original = copy.deepcopy(packet)
    changes = packet["blocks"]["changes"]
    # attach projects complete visible chains only; the unchanged one is recorded, not suggested.
    assert [row["test"] for row in changes["trace_reviews"]] == ["tests.test_pay", "tests.test_api", "tests.test_docs"]
    assert [row["check"] for row in changes["trace_reviews"]] == ["retest", "retest", "no_registered_change"]
    assert changes["trace_snapshot"]["validation"] == "unknown"
    assert host_trace.visible_retests(changes) == ("tests.test_api", "tests.test_pay")
    view = render(packet, language)
    # Both titles name exactly the real projection: sorted visible retest aliases, nothing else.
    reminder = _retest05_rows(view, language)
    assert reminder == [f'{_RETEST05_TITLE[language]}  "tests.test_api", "tests.test_pay"']
    assert "tests.test_pay" in view and "tests.test_api" in view
    # Hidden chains (fully or partially outside map_refs) and the earlier declaration stay out of
    # the reminder. The changed refs themselves are only carried by the pre-existing recheck group.
    for alias in ("tests.test_hidden", "tests.test_partial", "tests.test_old", "tests.test_docs"):
        assert alias not in "\n".join(reminder)
    recheck_title = "Current recheck" if language == "en" else "当前待复核"
    for alias in ("tests.test_hidden", "tests.test_partial"):
        carriers = [line for line in view.splitlines() if alias in line]
        assert len(carriers) == 1 and carriers[0].startswith(recheck_title)
    assert "tests.test_old" not in view and "tests.test_docs" not in view
    # Roles, basis, check labels and snapshot marks are never rendered.
    for text in (
        "req.checkout",
        "design.checkout",
        "adr.payments",
        "code.payments",
        "code.docs",
        "req.old",
        "operator_declared",
        "no_registered_change",
        "a" * 64,
        "b" * 64,
    ):
        assert text not in view
    assert packet == original
    visible_aliases = ("tests.test_pay", "tests.test_api", "tests.test_docs")
    # No registered change: visible rows exist but nothing is suggested.
    unchanged = _join05_packet([])
    assert len(unchanged["blocks"]["changes"]["trace_reviews"]) == 3
    assert host_trace.visible_retests(unchanged["blocks"]["changes"]) == ()
    view = render(unchanged, language)
    assert _RETEST05_TITLE[language] not in view and "tests.test" not in view
    # Only hidden chains changed: their tests never surface as a visible retest.
    hidden = _join05_packet(["tests.test_hidden", "tests.test_partial"])
    assert host_trace.visible_retests(hidden["blocks"]["changes"]) == ()
    view = render(hidden, language)
    assert _RETEST05_TITLE[language] not in view
    assert all(alias not in view for alias in visible_aliases)
    # No visible chain at all: attach writes no rows and render keeps the prior output.
    bare = _join05_packet([], visible=())
    assert "trace_reviews" not in bare["blocks"]["changes"]
    view = render(bare, language)
    assert _RETEST05_TITLE[language] not in view and "tests.test" not in view


# UX-GAPS-06: render asks host_pack.checkpoint_gaps (CHANGE-GAPS-06; stubbed here with raising=False)
# for the already scoped previous_change.check_mapping only. The groups are advisory: failed, pending
# and unmapped aliases of the previous change, never a pass, a coverage claim or a decision.
_GAPS06_LABELS = {
    "mapped_failure": {"en": "Previous change · failed checks", "zh": "上次变更·关联检查失败"},
    "mapped_pending": {"en": "Previous change · pending checks", "zh": "上次变更·关联检查待核实"},
    "unmapped": {"en": "Previous change · no mapped checks", "zh": "上次变更·未关联检查"},
}
_GAPS06_ORDER = ("mapped_failure", "mapped_pending", "unmapped")


def _gaps06_stub(monkeypatch, result):
    from strata_memory.application import host_pack

    calls = []

    def checkpoint_gaps(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_pack, "checkpoint_gaps", checkpoint_gaps, raising=False)
    return calls


def _gaps06_packet(**extra):
    blocks = dict(
        project={"module": "checkout"},
        checkpoint=dict(sequence=4, completed="write_tests", next_step="run_tests"),
        previous_change={
            "from_sequence": 3,
            "to_sequence": 4,
            "advisory_only": True,
            "changes": {"direct": [], "recheck": ["tests.test_a", "tests.test_b", "tests.test_c"]},
        },
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _gaps06_rows(view):
    return [line for line in view.splitlines() if line.startswith("上次变更·") or line.startswith("Previous change · ")]


def _gaps06_expected(language, status, aliases, suffix=False):
    from strata_memory.ops.context_brief import _quote

    # Rendered rows carry the aliases exactly as the standard _quote emits them.
    return (
        _GAPS06_LABELS[status][language]
        + "  "
        + ", ".join(_quote(alias) for alias in aliases)
        + (_RETEST05_SUFFIX[language] if suffix else "")
    )


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_gaps06_groups_in_status_order_with_labels(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    # Supplied out of order and with the helper's own ordering (status, then ascending alias) trusted.
    result = (
        ("unmapped", "tests.test_c"),
        ("mapped_pending", "tests.test_b"),
        ("mapped_failure", "tests.test_z"),
        ("mapped_failure", "tests.test_a"),
    )
    packet = _gaps06_packet()
    original = copy.deepcopy(packet)
    calls = _gaps06_stub(monkeypatch, result)
    view = render(packet, language)
    assert calls == [packet["blocks"]]
    assert _gaps06_rows(view) == [
        _gaps06_expected(language, "mapped_failure", ["tests.test_z", "tests.test_a"]),
        _gaps06_expected(language, "mapped_pending", ["tests.test_b"]),
        _gaps06_expected(language, "unmapped", ["tests.test_c"]),
    ]
    # Only nonempty groups are rendered, in the fixed status order.
    calls = _gaps06_stub(monkeypatch, (("unmapped", "tests.test_c"), ("mapped_failure", "tests.test_a")))
    view = render(packet, language)
    assert _gaps06_rows(view) == [
        _gaps06_expected(language, "mapped_failure", ["tests.test_a"]),
        _gaps06_expected(language, "unmapped", ["tests.test_c"]),
    ]
    assert calls == [packet["blocks"]] and packet == original
    # The groups sit after the checkpoint line and the previous-change summary groups.
    lines = view.splitlines()
    assert any(line.startswith("#4 ") for line in lines)
    assert max(i for i, line in enumerate(lines) if line.startswith("#4 ")) < min(
        i for i, line in enumerate(lines) if line in _gaps06_rows(view)
    )


def test_ux_gaps06_quote_and_five_alias_cap(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    aliases = tuple(f"tests.test_{i}" for i in range(7))
    _gaps06_stub(monkeypatch, tuple(("mapped_failure", alias) for alias in aliases))
    for language in ("en", "zh"):
        view = render(_gaps06_packet(), language)
        assert _gaps06_rows(view) == [_gaps06_expected(language, "mapped_failure", aliases[:5], suffix=True)]
        assert "tests.test_5" not in view and "tests.test_6" not in view
    # Exactly five aliases fit without the overflow suffix, per status independently.
    _gaps06_stub(
        monkeypatch,
        tuple(("mapped_failure", f"tests.f_{i}") for i in range(5))
        + tuple(("mapped_pending", f"tests.p_{i}") for i in range(6)),
    )
    for language in ("en", "zh"):
        view = render(_gaps06_packet(), language)
        assert _gaps06_rows(view) == [
            _gaps06_expected(language, "mapped_failure", [f"tests.f_{i}" for i in range(5)]),
            _gaps06_expected(language, "mapped_pending", [f"tests.p_{i}" for i in range(5)], suffix=True),
        ]
        assert "tests.p_5" not in view
    # Aliases go through the standard _quote: secret-shaped or control text is masked, never echoed.
    secret, control = "sk-abcdefghijklmnop1", "next\x1b[2J"
    _gaps06_stub(monkeypatch, (("mapped_failure", secret), ("unmapped", control)))
    for language in ("en", "zh"):
        view = render(_gaps06_packet(), language)
        assert _gaps06_rows(view) == [
            _gaps06_expected(language, "mapped_failure", [secret]),
            _gaps06_expected(language, "unmapped", [control]),
        ]
        assert "sk-" not in view and "\x1b" not in view
    assert _quote(secret) == "[—]" and _quote(control) == "[—]"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_gaps06_silent_for_interruption_missing_blocks_or_helper(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    result = (("mapped_failure", "tests.test_a"), ("unmapped", "tests.test_c"))
    labels = [_GAPS06_LABELS[status][language] for status in _GAPS06_ORDER]
    # Interruption: the previous comparison is stale; the helper is not even consulted.
    calls = _gaps06_stub(monkeypatch, result)
    view = render(_gaps06_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert "Unknown interruption" in view or "中断区间未知" in view
    assert _gaps06_rows(view) == [] and "上次变更·" not in view and calls == []
    # No checkpoint or no previous_change: nothing to compare against, helper not consulted.
    for blocks in (
        {k: v for k, v in _gaps06_packet()["blocks"].items() if k != "checkpoint"},
        {k: v for k, v in _gaps06_packet()["blocks"].items() if k != "previous_change"},
    ):
        view = render({"blocks": blocks}, language)
        assert _gaps06_rows(view) == [] and calls == []
    # An empty projection leaves the prior output unchanged.
    calls = _gaps06_stub(monkeypatch, ())
    baseline = render(_gaps06_packet(), language)
    view = render(_gaps06_packet(), language)
    assert _gaps06_rows(view) == [] and view == baseline and len(calls) == 2
    # A missing or non-callable helper is skipped, never an error.
    for missing in (None, "not_callable"):
        monkeypatch.setattr(host_pack, "checkpoint_gaps", missing, raising=False)
        view = render(_gaps06_packet(), language)
        assert _gaps06_rows(view) == [] and view == baseline
    monkeypatch.delattr(host_pack, "checkpoint_gaps", raising=False)
    view = render(_gaps06_packet(), language)
    assert _gaps06_rows(view) == [] and view == baseline
    assert all(label not in view for label in labels)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_gaps06_makes_no_pass_or_coverage_claim(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    # A stray pass or unknown status from the helper is ignored rather than rendered.
    _gaps06_stub(
        monkeypatch,
        (
            ("mapped_failure", "tests.test_a"),
            ("mapped_pass", "tests.test_pass"),
            ("mapped_future", "tests.test_future"),
        ),
    )
    view = render(_gaps06_packet(), language)
    assert _gaps06_rows(view) == [_gaps06_expected(language, "mapped_failure", ["tests.test_a"])]
    for alias in ("tests.test_pass", "tests.test_future"):
        assert alias not in "\n".join(_gaps06_rows(view))
    gap_text = "\n".join(_gaps06_rows(view))
    for word in (
        "Passed checks only",
        "仅该检查通过",
        "passed",
        "approved",
        "批准",
        "通过",
        "coverage",
        "覆盖",
        "all checks",
        "全部检查",
        "authoriz",
        "授权",
    ):
        assert word not in gap_text
    # The existing "no current test verdict" line still stands: the groups are not a test result.
    assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view


# UX-ACTION-07: render asks host_actions.selected_verification (TASK-VERIFY-07; stubbed here with
# raising=False) for the single action named by next_check, immediately after the first check line.
# The group is advisory: only the authorized test aliases the helper returns, never requirements,
# unlisted evidence or any verdict. A review flag adds a human-review reminder without names or counts.
_ACTION07_TITLE = {"en": "Checks to verify for this action", "zh": "该操作待核实检查"}
_ACTION07_REVIEW = {"en": "Evidence still requires human review", "zh": "仍需人工复核依据"}
_ACTION07_CHECK = {
    "verify": "recheck_evidence",
    "blocked": "request_review",
    "ready_for_host_check": "check_live_permissions",
}
_ACTION07_HINT = {
    "verify": {"en": "Recheck evidence", "zh": "重新核验证据"},
    "blocked": {"en": "Request review", "zh": "请申请复核"},
}
_ACTION07_FIRST = {"en": "First check ", "zh": "先检查 "}


def _action07_stub(monkeypatch, result):
    from strata_memory.application import host_actions

    calls = []

    def selected_verification(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_actions, "selected_verification", selected_verification, raising=False)
    return calls


def _action07_packet(state="verify", first=True, **extra):
    """Non-interrupted packet: next_check selects "repair" among two actions."""
    actions = {
        "repair": {"state": state, "next_check": _ACTION07_CHECK[state]},
        "audit": {"state": "verify", "next_check": _ACTION07_CHECK["verify"]},
    }
    blocks = dict(project={"module": "checkout"}, actions=actions)
    if first:
        blocks["next_check"] = {"action": "repair", "state": state, "check": _ACTION07_CHECK[state]}
    blocks.update(extra)
    return {"blocks": blocks}


def _action07_rows(view, language):
    return [
        line
        for line in view.splitlines()
        if line.startswith(_ACTION07_TITLE[language] + "  ") or line == _ACTION07_REVIEW[language]
    ]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_action07_lists_only_authorized_aliases_after_first_check(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    # The packet record carries its own unlisted alias: render must consult only the helper.
    calls = _action07_stub(monkeypatch, (False, ("tests.test_b", "tests.test_a")))
    for state in ("verify", "blocked"):
        packet = _action07_packet(state, verification={"review": True, "tests": ["tests.hidden"]})
        original = copy.deepcopy(packet)
        view = render(packet, language)
        lines = view.splitlines()
        # Only the synced blocks reach the helper, by identity; the packet is not mutated.
        assert calls[-1] is packet["blocks"] and packet == original
        assert _action07_rows(view, language) == [f'{_ACTION07_TITLE[language]}  "tests.test_b", "tests.test_a"']
        # The group sits immediately after the first check line and before the status groups.
        first = [i for i, line in enumerate(lines) if line.startswith(_ACTION07_FIRST[language])]
        assert len(first) == 1
        assert lines[first[0] + 1] == _action07_rows(view, language)[0]
        assert "tests.hidden" not in view and "tests.test_a" not in lines[first[0]]
        # Existing status and permission messages stay intact.
        assert lines[first[0]] == f'{_ACTION07_FIRST[language]}"repair"  {_ACTION07_HINT[state][language]}'
        status = {"verify": ("Verify", "需复核"), "blocked": ("Blocked", "受阻")}[state][language == "zh"]
        assert any(line.startswith(status + "  ") and '"repair"' in line for line in lines)
        verify = ("Verify", "需复核")[language == "zh"]
        assert any(line.startswith(verify + "  ") and '"audit"' in line for line in lines)
        assert ("Omit --brief" if language == "en" else "去掉 --brief") in view
        assert _ACTION07_REVIEW[language] not in view
    assert len(calls) == 2


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_action07_review_flag_adds_reminder_without_names_or_counts(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    packet = _action07_packet(verification={"review": True, "tests": ["tests.hidden", "tests.other"]})
    _action07_stub(monkeypatch, (True, ("tests.test_a",)))
    view = render(packet, language)
    assert _action07_rows(view, language) == [
        f'{_ACTION07_TITLE[language]}  "tests.test_a"',
        _ACTION07_REVIEW[language],
    ]
    # Review with no listed alias: only the reminder, never a name or count of unlisted evidence.
    _action07_stub(monkeypatch, (True, ()))
    view = render(packet, language)
    assert _action07_rows(view, language) == [_ACTION07_REVIEW[language]]
    assert "tests.hidden" not in view and "tests.other" not in view
    assert not any(ch.isdigit() for line in _action07_rows(view, language) for ch in line)
    # No review: aliases only, no reminder.
    _action07_stub(monkeypatch, (False, ("tests.test_a",)))
    view = render(packet, language)
    assert _action07_rows(view, language) == [f'{_ACTION07_TITLE[language]}  "tests.test_a"']
    assert _ACTION07_REVIEW[language] not in view
    # No aliases and no review: nothing at all.
    _action07_stub(monkeypatch, (False, ()))
    baseline = render(packet, language)
    assert _action07_rows(baseline, language) == []


def test_ux_action07_quote_and_five_alias_cap(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    packet = _action07_packet()
    aliases = tuple(f"tests.test_{i}" for i in range(7))
    _action07_stub(monkeypatch, (False, aliases))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _action07_rows(view, language) == [
            _ACTION07_TITLE[language]
            + "  "
            + ", ".join(f'"tests.test_{i}"' for i in range(5))
            + _RETEST05_SUFFIX[language]
        ]
        assert "tests.test_5" not in view and "tests.test_6" not in view
    # Exactly five aliases fit without the overflow suffix.
    _action07_stub(monkeypatch, (False, aliases[:5]))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _action07_rows(view, language) == [
            _ACTION07_TITLE[language] + "  " + ", ".join(f'"tests.test_{i}"' for i in range(5))
        ]
    # Aliases go through the standard _quote: secret-shaped or control text is masked, never echoed.
    secret, control = "sk-abcdefghijklmnop1", "next\x1b[2J"
    _action07_stub(monkeypatch, (True, (secret, control)))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _action07_rows(view, language) == [
            f"{_ACTION07_TITLE[language]}  {_quote(secret)}, {_quote(control)}",
            _ACTION07_REVIEW[language],
        ]
        assert "sk-" not in view and "\x1b" not in view and "next" not in view
    assert _quote(secret) == "[—]" and _quote(control) == "[—]"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_action07_silent_for_interruption_no_first_check_none_or_missing_helper(monkeypatch, language):
    from strata_memory.application import host_actions
    from strata_memory.ops.context_brief import render

    labels = (_ACTION07_TITLE[language], _ACTION07_REVIEW[language])
    calls = _action07_stub(monkeypatch, (True, ("tests.test_a",)))
    # Interruption: prior tests are stale; the helper is not even consulted and nothing is listed.
    view = render(_action07_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert "Unknown interruption" in view or "中断区间未知" in view
    assert _action07_rows(view, language) == [] and "tests.test_a" not in view and calls == []
    # No next_check: there is no selected action and no first check line to follow.
    view = render(_action07_packet(first=False), language)
    assert ("Review scope and permissions first" if language == "en" else "先核对任务范围与权限") in view
    assert _action07_rows(view, language) == [] and "tests.test_a" not in view and calls == []
    # A None result leaves the prior output unchanged.
    calls = _action07_stub(monkeypatch, None)
    view = render(_action07_packet(), language)
    assert _action07_rows(view, language) == [] and len(calls) == 1
    # A missing or non-callable helper is skipped, never an error.
    for missing in (None, "not_callable"):
        monkeypatch.setattr(host_actions, "selected_verification", missing, raising=False)
        view = render(_action07_packet(), language)
        assert _action07_rows(view, language) == []
    monkeypatch.delattr(host_actions, "selected_verification", raising=False)
    baseline = render(_action07_packet(), language)
    assert _action07_rows(baseline, language) == []
    assert all(label not in baseline for label in labels) and "tests.test_a" not in baseline
    assert 'First check "repair"  Recheck evidence' in baseline or '先检查 "repair"  重新核验证据' in baseline


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_action07_rows_make_no_verdict_or_authority_claim(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    _action07_stub(monkeypatch, (True, ("tests.test_a", "tests.test_b")))
    view = render(_action07_packet(), language)
    text = "\n".join(_action07_rows(view, language))
    assert text
    for word in (
        "passed",
        "failed",
        "approved",
        "通过",
        "失败",
        "批准",
        "authoriz",
        "授权",
        "permit",
        "grant",
        "execute",
        "执行",
        "coverage",
        "覆盖",
    ):
        assert word not in text
    # The read-only header and the "no current test verdict" line still stand.
    assert ("Read-only handoff" if language == "en" else "只读交接摘要") in view
    assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view


# UX-INTERFACE-08: render asks project_view.interface_review (CHANGE-INTERFACE-08; stubbed here with
# raising=False) for the current changes only, and only without an interruption. The groups are
# advisory: scoped aliases per category in a fixed order, never a symbol, a compatibility claim or
# a test verdict.
_INTERFACE08_LABELS = {
    "removed_file": {"en": "Removed files", "zh": "文件已移除"},
    "signature_review": {"en": "Review signature changes", "zh": "签名变更待复核"},
    "file_only": {"en": "File-level evidence only", "zh": "仅文件级信息"},
    "additions": {"en": "Added signatures", "zh": "新增签名"},
}
_INTERFACE08_ORDER = ("removed_file", "signature_review", "file_only", "additions")


def _interface08_stub(monkeypatch, result):
    from strata_memory.application import project_view

    calls = []

    def interface_review(changes):
        calls.append(changes)
        return result

    monkeypatch.setattr(project_view, "interface_review", interface_review, raising=False)
    return calls


def _interface08_packet(**extra):
    # previous_change carries its own interface record: render must never consult it.
    blocks = dict(
        project={"module": "checkout"},
        changes={"state": "compared", "direct": ["code.payments"], "recheck": ["tests.test_pay"], "local": {}},
        previous_change={"changes": {"direct": [], "recheck": [], "interfaces": {"hidden.previous": {}}}},
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _interface08_rows(view, language):
    labels = tuple(_INTERFACE08_LABELS[category][language] + "  " for category in _INTERFACE08_ORDER)
    return [line for line in view.splitlines() if line.startswith(labels)]


def _interface08_expected(language, category, aliases, suffix=False):
    from strata_memory.ops.context_brief import _quote

    return (
        _INTERFACE08_LABELS[category][language]
        + "  "
        + ", ".join(_quote(alias) for alias in aliases)
        + (_RETEST05_SUFFIX[language] if suffix else "")
    )


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_interface08_groups_in_category_order_after_current_changes(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    # Supplied out of order; the helper's own alias order within a category is trusted.
    result = (
        ("additions", "code.new"),
        ("file_only", "docs.design"),
        ("signature_review", "code.payments"),
        ("removed_file", "code.gone"),
        ("signature_review", "tests.test_pay"),
    )
    packet = _interface08_packet()
    original = copy.deepcopy(packet)
    calls = _interface08_stub(monkeypatch, result)
    view = render(packet, language)
    # Only the current changes block reaches the helper, by identity; never previous_change or blocks.
    assert calls == [packet["blocks"]["changes"]] and packet == original
    assert _interface08_rows(view, language) == [
        _interface08_expected(language, "removed_file", ["code.gone"]),
        _interface08_expected(language, "signature_review", ["code.payments", "tests.test_pay"]),
        _interface08_expected(language, "file_only", ["docs.design"]),
        _interface08_expected(language, "additions", ["code.new"]),
    ]
    # The groups follow the current-change summary groups and precede the closing advice.
    lines = view.splitlines()
    current = ("Current recheck", "当前待复核")[language == "zh"]
    assert max(i for i, line in enumerate(lines) if line.startswith(current)) < min(
        i for i, line in enumerate(lines) if line in _interface08_rows(view, language)
    )
    assert min(i for i, line in enumerate(lines) if line in _interface08_rows(view, language)) < max(
        i for i, line in enumerate(lines) if "--brief" in line
    )
    # Only nonempty categories render, still in the fixed order.
    calls = _interface08_stub(monkeypatch, (("additions", "code.new"), ("removed_file", "code.gone")))
    view = render(packet, language)
    assert _interface08_rows(view, language) == [
        _interface08_expected(language, "removed_file", ["code.gone"]),
        _interface08_expected(language, "additions", ["code.new"]),
    ]
    assert calls == [packet["blocks"]["changes"]]


def test_ux_interface08_quote_and_five_alias_cap(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    packet = _interface08_packet()
    aliases = tuple(f"code.module_{i}" for i in range(7))
    _interface08_stub(monkeypatch, tuple(("signature_review", alias) for alias in aliases))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _interface08_rows(view, language) == [
            _interface08_expected(language, "signature_review", aliases[:5], suffix=True)
        ]
        assert "code.module_5" not in view and "code.module_6" not in view
    # Exactly five fit without the overflow suffix, per category independently.
    _interface08_stub(
        monkeypatch,
        tuple(("removed_file", f"code.r_{i}") for i in range(5))
        + tuple(("file_only", f"docs.f_{i}") for i in range(6)),
    )
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _interface08_rows(view, language) == [
            _interface08_expected(language, "removed_file", [f"code.r_{i}" for i in range(5)]),
            _interface08_expected(language, "file_only", [f"docs.f_{i}" for i in range(5)], suffix=True),
        ]
        assert "docs.f_5" not in view
    # Aliases go through the standard _quote: secret-shaped or control text is masked, never echoed.
    secret, control = "sk-abcdefghijklmnop1", "next\x1b[2J"
    _interface08_stub(monkeypatch, (("additions", secret), ("removed_file", control)))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _interface08_rows(view, language) == [
            _interface08_expected(language, "removed_file", [control]),
            _interface08_expected(language, "additions", [secret]),
        ]
        assert "sk-" not in view and "\x1b" not in view
    assert _quote(secret) == "[—]" and _quote(control) == "[—]"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_interface08_silent_for_interruption_empty_or_missing_helper(monkeypatch, language):
    from strata_memory.application import project_view
    from strata_memory.ops.context_brief import render

    result = (("removed_file", "code.gone"), ("signature_review", "code.payments"))
    # Interruption: the comparison is stale; the helper is not even consulted and nothing is listed.
    calls = _interface08_stub(monkeypatch, result)
    view = render(_interface08_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert "Unknown interruption" in view or "中断区间未知" in view
    assert _interface08_rows(view, language) == [] and "code.gone" not in view and calls == []
    # An empty projection leaves the prior output unchanged.
    calls = _interface08_stub(monkeypatch, ())
    baseline = render(_interface08_packet(), language)
    view = render(_interface08_packet(), language)
    assert _interface08_rows(view, language) == [] and view == baseline and len(calls) == 2
    # A None projection is treated like an empty one.
    _interface08_stub(monkeypatch, None)
    assert render(_interface08_packet(), language) == baseline
    # A missing or non-callable helper is skipped, never an error.
    for missing in (None, "not_callable"):
        monkeypatch.setattr(project_view, "interface_review", missing, raising=False)
        view = render(_interface08_packet(), language)
        assert _interface08_rows(view, language) == [] and view == baseline
    monkeypatch.delattr(project_view, "interface_review", raising=False)
    view = render(_interface08_packet(), language)
    assert _interface08_rows(view, language) == [] and view == baseline
    assert all(_INTERFACE08_LABELS[category][language] not in view for category in _INTERFACE08_ORDER)
    # A packet without any changes block still renders; the helper receives an empty mapping.
    calls = _interface08_stub(monkeypatch, ())
    view = render({"blocks": {"project": {"module": "checkout"}}}, language)
    assert _interface08_rows(view, language) == [] and calls == [{}]
    # previous_change never reaches the helper on its own.
    calls = _interface08_stub(monkeypatch, ())
    previous_only = {
        "blocks": {"project": {"module": "checkout"}, "previous_change": {"changes": {"direct": ["code.old"]}}}
    }
    view = render(previous_only, language)
    assert _interface08_rows(view, language) == [] and calls == [{}]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_interface08_makes_no_compatibility_or_verdict_claim(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    # A stray category from the helper is ignored rather than rendered.
    _interface08_stub(
        monkeypatch,
        (("signature_review", "code.payments"), ("compatible", "code.ok"), ("tests_passed", "tests.test_ok")),
    )
    view = render(_interface08_packet(), language)
    assert _interface08_rows(view, language) == [_interface08_expected(language, "signature_review", ["code.payments"])]
    assert "code.ok" not in "\n".join(_interface08_rows(view, language)) and "tests.test_ok" not in view
    text = "\n".join(_interface08_rows(view, language))
    for word in (
        "compat",
        "兼容",
        "passed",
        "failed",
        "verdict",
        "通过",
        "失败",
        "批准",
        "approved",
        "authoriz",
        "授权",
        "safe",
        "安全",
        "coverage",
        "覆盖",
    ):
        assert word not in text
    # The interface record of previous_change and the raw state are never rendered by these rows.
    assert "hidden.previous" not in view
    assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view
    assert ("Read-only handoff" if language == "en" else "只读交接摘要") in view


# UX-ROUTES-09: render asks project_view.visible_impact_steps (CHANGE-ROUTES-09; stubbed here with
# raising=False) for the current changes only, and only without an interruption. The rows are
# advisory: which visible dependency to inspect next per non-root route node, as ordered by the
# helper. Never a distance, a count, a hidden node or a claim that the listed paths are exhaustive.
_ROUTES09_LABEL = {"en": "Dependency recheck", "zh": "依赖复核"}
# The existing localized overflow text (same as group()), on its own line with no alias.
_ROUTES09_OVERFLOW = _RETEST05_SUFFIX


def _routes09_stub(monkeypatch, result):
    from strata_memory.application import project_view

    calls = []

    def visible_impact_steps(changes):
        calls.append(changes)
        return result

    monkeypatch.setattr(project_view, "visible_impact_steps", visible_impact_steps, raising=False)
    return calls


def _routes09_packet(**extra):
    # previous_change carries its own route record: render must never consult it.
    blocks = dict(
        project={"module": "checkout"},
        changes={"state": "compared", "direct": ["code.payments"], "recheck": ["tests.test_pay"], "local": {}},
        previous_change={"changes": {"direct": [], "recheck": [], "routes": {"code.old": {"distance": 1}}}},
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _routes09_rows(view, language):
    # Pair rows plus the standalone overflow line, which carries no alias.
    prefix = _ROUTES09_LABEL[language] + " "
    return [line for line in view.splitlines() if line.startswith(prefix) or line == _ROUTES09_OVERFLOW[language]]


def _routes09_expected(language, pairs):
    from strata_memory.ops.context_brief import _quote

    lines = [_ROUTES09_LABEL[language] + " " + _quote(alias) + " -> " + _quote(nxt) for alias, nxt in pairs[:5]]
    if len(pairs) > 5:
        lines.append(_ROUTES09_OVERFLOW[language])
    return lines


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_routes09_pairs_in_helper_order_after_interface_review(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    # Ordered by the helper (distance then alias); render must not sort, reverse or regroup.
    pairs = (("tests.test_pay", "code.payments"), ("code.payments", "code.core"), ("docs.design", "code.core"))
    packet = _routes09_packet()
    original = copy.deepcopy(packet)
    calls = _routes09_stub(monkeypatch, pairs)
    _interface08_stub(monkeypatch, (("removed_file", "code.gone"), ("signature_review", "code.payments")))
    view = render(packet, language)
    # Only the current changes block reaches the helper, by identity; never previous_change or blocks.
    assert calls == [packet["blocks"]["changes"]] and packet == original
    assert _routes09_rows(view, language) == _routes09_expected(language, pairs)
    lines = view.splitlines()
    # The rows follow the interface review groups and precede the closing advice.
    interface = _interface08_rows(view, language)
    routes = _routes09_rows(view, language)
    assert interface and routes
    assert max(i for i, line in enumerate(lines) if line in interface) < min(
        i for i, line in enumerate(lines) if line in routes
    )
    assert max(i for i, line in enumerate(lines) if line in routes) < max(
        i for i, line in enumerate(lines) if "--brief" in line
    )
    # An empty interface projection still lets the route rows render right after the current changes.
    _interface08_stub(monkeypatch, ())
    view = render(packet, language)
    lines = view.splitlines()
    current = ("Current recheck", "当前待复核")[language == "zh"]
    routes = _routes09_rows(view, language)
    assert routes == _routes09_expected(language, pairs)
    assert max(i for i, line in enumerate(lines) if line.startswith(current)) < min(
        i for i, line in enumerate(lines) if line in routes
    )
    assert calls == [packet["blocks"]["changes"]] * 2


def test_ux_routes09_quote_and_five_pair_cap(monkeypatch):
    from strata_memory.ops.context_brief import _quote, render

    packet = _routes09_packet()
    pairs = tuple((f"code.module_{i}", "code.root") for i in range(7))
    _routes09_stub(monkeypatch, pairs)
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _routes09_rows(view, language) == _routes09_expected(language, pairs)
        assert _ROUTES09_OVERFLOW[language] in view
        assert "code.module_5" not in view and "code.module_6" not in view and "code.module_7" not in view
    # Exactly five fit without the overflow line.
    _routes09_stub(monkeypatch, pairs[:5])
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _routes09_rows(view, language) == _routes09_expected(language, pairs[:5])
        assert _ROUTES09_OVERFLOW[language] not in view
    # Six pairs: one overflow line, carrying no alias.
    _routes09_stub(monkeypatch, pairs[:6])
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _routes09_rows(view, language) == _routes09_expected(language, pairs[:6])
        assert view.count(_ROUTES09_OVERFLOW[language]) == 1
        assert "code.module_5" not in view
    # Aliases and hops go through the standard _quote: secret-shaped or control text is masked.
    secret, control = "sk-abcdefghijklmnop1", "next\x1b[2J"
    _routes09_stub(monkeypatch, ((secret, "code.ok"), ("code.ok", control)))
    for language in ("en", "zh"):
        view = render(packet, language)
        assert _routes09_rows(view, language) == [
            _ROUTES09_LABEL[language] + " " + _quote(secret) + " -> " + _quote("code.ok"),
            _ROUTES09_LABEL[language] + " " + _quote("code.ok") + " -> " + _quote(control),
        ]
        assert "sk-" not in view and "\x1b" not in view
    assert _quote(secret) == "[—]" and _quote(control) == "[—]"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_routes09_silent_for_interruption_empty_or_missing_helper(monkeypatch, language):
    from strata_memory.application import project_view
    from strata_memory.ops.context_brief import render

    pairs = (("tests.test_pay", "code.payments"),)
    # Interruption: the routes are stale; the helper is not even consulted and nothing is listed.
    calls = _routes09_stub(monkeypatch, pairs)
    view = render(_routes09_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert "Unknown interruption" in view or "中断区间未知" in view
    # The generic change groups still list the scoped aliases; no route row or label may appear.
    assert _routes09_rows(view, language) == [] and _ROUTES09_LABEL[language] not in view and calls == []
    # An empty projection leaves the prior output unchanged.
    calls = _routes09_stub(monkeypatch, ())
    baseline = render(_routes09_packet(), language)
    view = render(_routes09_packet(), language)
    assert _routes09_rows(view, language) == [] and view == baseline and len(calls) == 2
    # A None projection is treated like an empty one.
    _routes09_stub(monkeypatch, None)
    assert render(_routes09_packet(), language) == baseline
    # A missing or non-callable helper is skipped, never an error.
    for missing in (None, "not_callable"):
        monkeypatch.setattr(project_view, "visible_impact_steps", missing, raising=False)
        view = render(_routes09_packet(), language)
        assert _routes09_rows(view, language) == [] and view == baseline
    monkeypatch.delattr(project_view, "visible_impact_steps", raising=False)
    view = render(_routes09_packet(), language)
    assert _routes09_rows(view, language) == [] and view == baseline
    assert _ROUTES09_LABEL[language] not in view
    # A packet without any changes block still renders; the helper receives an empty mapping.
    calls = _routes09_stub(monkeypatch, ())
    view = render({"blocks": {"project": {"module": "checkout"}}}, language)
    assert _routes09_rows(view, language) == [] and calls == [{}]
    # previous_change never reaches the helper on its own.
    calls = _routes09_stub(monkeypatch, ())
    previous_only = {
        "blocks": {"project": {"module": "checkout"}, "previous_change": {"changes": {"direct": ["code.old"]}}}
    }
    view = render(previous_only, language)
    assert _routes09_rows(view, language) == [] and calls == [{}]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_routes09_makes_no_distance_count_hidden_or_exhaustive_claim(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    # A stray item from the helper is ignored rather than rendered.
    pairs = (("tests.test_pay", "code.payments"), ("docs.design", "code.core"))
    _routes09_stub(monkeypatch, (*pairs, ("code.stray", "code.other", "extra"), "not_a_pair"))
    view = render(_routes09_packet(), language)
    assert _routes09_rows(view, language) == _routes09_expected(language, pairs)
    assert "code.stray" not in view and "code.other" not in view and "not_a_pair" not in view
    text = "\n".join(_routes09_rows(view, language))
    for word in (
        "distance",
        "距离",
        "hop",
        "exhaust",
        "穷尽",
        "全部路径",
        "complete",
        "完整",
        "count",
        "数量",
        "hidden",
        "隐藏",
        "passed",
        "failed",
        "verdict",
        "通过",
        "失败",
        "approved",
        "authoriz",
        "授权",
    ):
        assert word not in text
    # No digit is rendered by these rows: no distance, count or index.
    assert not any(ch.isdigit() for ch in text)
    # The route record of previous_change is never rendered by these rows.
    assert "code.old" not in view
    assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view
    assert ("Read-only handoff" if language == "en" else "只读交接摘要") in view


# JOIN-06: previous_change.check_mapping written by the real recovery_inputs.check_mapping flows through
# the real host_pack.checkpoint_gaps (CHANGE-GAPS-06) into the public context_brief.render. No stubs and
# no direct helper call: only the rendered brief is inspected.
def test_join06_gaps():
    import copy

    from strata_memory.algorithms.recovery_inputs import check_mapping
    from strata_memory.ops.context_brief import render

    labels = {
        "mapped_failure": ("上次变更·关联检查失败", "Previous change · failed checks"),
        "mapped_pending": ("上次变更·关联检查待核实", "Previous change · pending checks"),
        "unmapped": ("上次变更·未关联检查", "Previous change · no mapped checks"),
    }
    suffix = {"zh": "（其余见完整包）", "en": " (more in full packet)"}

    def packet(recheck, checks, **extra):
        previous_change = dict(
            from_sequence=3,
            to_sequence=4,
            advisory_only=True,
            changes={"direct": [], "recheck": list(recheck)},
        )
        if checks is not None:
            previous_change["check_mapping"] = dict(check_mapping(tuple(recheck), tuple(checks)))
        previous_change.update(extra.pop("previous_change", {}))
        blocks = dict(
            project={"module": "checkout"},
            checkpoint=dict(sequence=4, completed="write_tests", next_step="run_tests"),
            previous_change=previous_change,
        )
        blocks.update(extra)
        return {"blocks": blocks}

    def rows(view):
        return [
            line for line in view.splitlines() if line.startswith("上次变更·") or line.startswith("Previous change · ")
        ]

    def expected(language, status, aliases, more=False):
        index = 0 if language == "zh" else 1
        return (
            labels[status][index]
            + "  "
            + ", ".join(f'"{alias}"' for alias in aliases)
            + (suffix[language] if more else "")
        )

    # Affected aliases: one passed, two failed, one pending, one without any mapped check.
    recheck = ("unit_a", "unit_pass", "unit_none", "unit_c", "unit_b")
    checks = (("passed", ("unit_pass",)), ("failed", ("unit_a", "unit_c")), ("unknown", ("unit_b",)))
    mixed = packet(recheck, checks)
    original = copy.deepcopy(mixed)
    # Public render shows the gap groups for both languages, in status order then ascending alias.
    for language in ("en", "zh"):
        view = render(mixed, language)
        assert rows(view) == [
            expected(language, "mapped_failure", ["unit_a", "unit_c"]),
            expected(language, "mapped_pending", ["unit_b"]),
            expected(language, "unmapped", ["unit_none"]),
        ]
        assert "unit_pass" not in "\n".join(rows(view))
    assert mixed == original
    # The rendered groups are exactly the real check_mapping projection, with passes excluded.
    assert mixed["blocks"]["previous_change"]["check_mapping"] == {
        "unit_a": "mapped_failure",
        "unit_b": "mapped_pending",
        "unit_c": "mapped_failure",
        "unit_none": "unmapped",
        "unit_pass": "mapped_pass",
    }
    # All passed: no gap group at all.
    passed = packet(("unit_a", "unit_b"), (("passed", ("unit_a", "unit_b")),))
    assert set(passed["blocks"]["previous_change"]["check_mapping"].values()) == {"mapped_pass"}
    # Interrupted: prior comparison is stale, so nothing is projected even with a real mapping.
    interrupted = packet(recheck, checks, interruption={"state": "recheck", "interval": "unknown"})
    # Mapping carries an alias outside recheck: the whole projection is rejected.
    extra = packet(
        recheck,
        checks,
        previous_change={
            "check_mapping": dict(mixed["blocks"]["previous_change"]["check_mapping"], unit_extra="mapped_failure")
        },
    )
    # Checkpoint does not match the compared window: rejected.
    mismatch = packet(recheck, checks, checkpoint=dict(sequence=5, completed="write_tests", next_step="run_tests"))
    for blocks in (passed, interrupted, extra, mismatch):
        for language in ("en", "zh"):
            view = render(blocks, language)
            assert rows(view) == []
            assert all(labels[status][0] not in view and labels[status][1] not in view for status in labels)
    # The interrupted brief still says why, and the extra alias never leaks into the view.
    view = render(interrupted, "en")
    assert "Unknown interruption" in view
    for language in ("en", "zh"):
        assert "unit_extra" not in render(extra, language)


# JOIN-07: verification hints written by the real host_actions.attach(suggest=True) from a synthetic
# catalog (hint_tests, test:allowed, test:restricted) flow through the real context_brief.render.
# No stubs, fixtures or direct helper calls: only the rendered brief is inspected.
def test_join07_verify():
    import copy

    from strata_memory.application import host_actions
    from strata_memory.ops.context_brief import render

    title = {"en": "Checks to verify for this action", "zh": "该操作待核实检查"}
    review_line = {"en": "Evidence still requires human review", "zh": "仍需人工复核依据"}
    first = {"en": "First check ", "zh": "先检查 "}
    hint = {
        "verify": {"en": "Recheck evidence", "zh": "重新核验证据"},
        "blocked": {"en": "Request review", "zh": "请申请复核"},
    }
    header = ("Read-only handoff", "只读交接摘要")
    catalog = {
        "action_requirements": {"run": ["test:allowed", "test:restricted"]},
        "action_order": ["run"],
        "hint_tests": ["allowed"],
    }

    def brief(rules, tests, state="compared", **extra):
        view = {"changes": {"state": state, "local": {}}}
        host_actions.attach(rules, view, tests, suggest=True)
        blocks = dict(project={"module": "checkout"}, **view)
        blocks.update(extra)
        return {"blocks": blocks}

    def rows(view, language):
        return [
            line
            for line in view.splitlines()
            if line.startswith(title[language] + "  ") or line == review_line[language]
        ]

    def first_lines(view, language):
        return [line for line in view.splitlines() if line.startswith(first[language])]

    # Stale authorized evidence: attach emits the visible alias and a generic review flag.
    # The restricted evidence is unavailable, so the action is blocked and asks for review.
    stale = brief(catalog, {"allowed": "unknown"})
    original = copy.deepcopy(stale)
    assert stale["blocks"]["actions"]["run"] == {
        "state": "blocked",
        "next_check": "request_review",
        "verification": {"review": True, "tests": ["allowed"]},
    }
    assert stale["blocks"]["next_check"] == {"action": "run", "state": "blocked", "check": "request_review"}
    for language in ("en", "zh"):
        view = render(stale, language)
        lines = view.splitlines()
        # The hint group and the review line sit directly after the first check line.
        assert rows(view, language) == [f'{title[language]}  "allowed"', review_line[language]]
        index = lines.index(first_lines(view, language)[0])
        assert len(first_lines(view, language)) == 1
        assert lines[index] == f'{first[language]}"run"  {hint["blocked"][language]}'
        assert lines[index + 1 : index + 3] == rows(view, language)
        # The restricted requirement is never named, counted or reconstructed; only the generic
        # review line says that evidence is missing.
        assert "restricted" not in view and "test:" not in view
        assert not any(ch.isdigit() for ch in review_line[language])
        assert header[language == "zh"] in view
        # Existing status and permission messages stay intact.
        status = ("Blocked", "受阻")[language == "zh"]
        assert any(line.startswith(status + "  ") and '"run"' in line for line in lines)
        assert ("Omit --brief" if language == "en" else "去掉 --brief") in view
    assert stale == original

    # A current authorized pass leaves the generic review only: no alias, no name for the gap.
    passed = brief(catalog, {"allowed": "passed"})
    assert passed["blocks"]["actions"]["run"]["verification"] == {"review": True, "tests": []}
    assert passed["blocks"]["next_check"]["state"] == "blocked"
    for language in ("en", "zh"):
        view = render(passed, language)
        assert rows(view, language) == [review_line[language]]
        assert first_lines(view, language) == [f'{first[language]}"run"  {hint["blocked"][language]}']
        assert "allowed" not in view and "restricted" not in view
    # Everything current: no review and no alias, so no hint at all beyond the first check line.
    empty = brief(catalog, {"allowed": "passed", "restricted": "passed"})
    assert empty["blocks"]["actions"]["run"]["verification"] == {"review": False, "tests": []}
    for language in ("en", "zh"):
        view = render(empty, language)
        assert rows(view, language) == []
        assert title[language] not in view and review_line[language] not in view
        assert "allowed" not in view and "restricted" not in view
        assert len(first_lines(view, language)) == 1

    # Another action: the hint follows the selected action only, chosen by the host order.
    two = dict(
        catalog,
        action_requirements={
            "run": ["test:allowed", "test:restricted"],
            "audit": ["test:audit_only", "test:audit_hidden"],
        },
        hint_tests=["allowed", "audit_only"],
    )
    evidence = {"allowed": "unknown", "audit_only": "unknown"}
    # Both actions are blocked, so the host order alone decides which one is named first.
    for order, alias, unselected in (("audit", "audit_only", "run"), ("run", "allowed", "audit")):
        other = brief(dict(two, action_order=[order, unselected]), evidence)
        assert other["blocks"]["next_check"] == {"action": order, "state": "blocked", "check": "request_review"}
        assert other["blocks"]["actions"][order]["verification"] == {"review": True, "tests": [alias]}
        assert other["blocks"]["actions"][unselected]["verification"]["tests"] == [
            "allowed" if unselected == "run" else "audit_only"
        ]
        for language in ("en", "zh"):
            view = render(other, language)
            assert rows(view, language) == [f'{title[language]}  "{alias}"', review_line[language]]
            assert first_lines(view, language) == [f'{first[language]}"{order}"  {hint["blocked"][language]}']
            # Only the selected action's authorized alias is listed; the other action's is not.
            for other_alias in ("allowed", "audit_only", "audit_hidden", "restricted"):
                if other_alias != alias:
                    assert other_alias not in view

    # Interruption: prior tests are stale; the first check and its hints are suppressed.
    stopped = brief(catalog, {"allowed": "unknown"}, interruption={"state": "recheck", "interval": "unknown"})
    for language in ("en", "zh"):
        view = render(stopped, language)
        assert ("Unknown interruption" if language == "en" else "中断区间未知") in view
        assert rows(view, language) == [] and first_lines(view, language) == []
        assert title[language] not in view and review_line[language] not in view
        assert "allowed" not in view and "restricted" not in view
    # No suggested first check (changes not comparable): the generic scope hint, nothing else.
    unsuggested = brief(catalog, {"allowed": "unknown"}, state="unavailable")
    assert "next_check" not in unsuggested["blocks"]
    assert unsuggested["blocks"]["actions"]["run"]["verification"] == {"review": True, "tests": ["allowed"]}
    for language in ("en", "zh"):
        view = render(unsuggested, language)
        assert ("Review scope and permissions first" if language == "en" else "先核对任务范围与权限") in view
        assert rows(view, language) == [] and first_lines(view, language) == []
        assert "allowed" not in view and "restricted" not in view


# JOIN-08: the real project_view.interface_review (CHANGE-INTERFACE-08) over a blocks.changes block shaped
# exactly like project_view._differences output flows through the real context_brief.render. No stubs,
# no monkeypatch and no direct helper call: only the rendered brief is inspected.
def test_join08_interface():
    import copy

    from strata_memory.ops.context_brief import render

    # (en, zh): indexed by language == "zh".
    labels = {
        "removed_file": ("Removed files", "文件已移除"),
        "signature_review": ("Review signature changes", "签名变更待复核"),
        "file_only": ("File-level evidence only", "仅文件级信息"),
        "additions": ("Added signatures", "新增签名"),
    }
    order = ("removed_file", "signature_review", "file_only", "additions")
    suffix = {"zh": "（其余见完整包）", "en": " (more in full packet)"}
    current = {"en": "Current changes", "zh": "当前变动"}

    def packet(changes, **extra):
        blocks = dict(project={"module": "checkout"}, changes=changes)
        blocks.update(extra)
        return {"blocks": blocks}

    def rows(view, language):
        prefixes = tuple(labels[category][language == "zh"] + "  " for category in order)
        return [line for line in view.splitlines() if line.startswith(prefixes)]

    def expected(language, category, aliases, more=False):
        return (
            labels[category][language == "zh"]
            + "  "
            + ", ".join(f'"{alias}"' for alias in aliases)
            + (suffix[language] if more else "")
        )

    # Producer-shaped current changes: sorted direct, recheck, one record per direct alias. One
    # signature change, one removal, one file-only, one pure addition and one all-zero record.
    mixed = packet(
        {
            "state": "compared",
            "direct": ["api.core", "api.extra", "api.gone", "api.zero", "docs.readme", "tests.test_api"],
            "recheck": ["api.extra", "tests.test_api"],
            "interfaces": {
                "api.core": {"level": "python_signatures", "added": 1, "removed": 0, "changed": 2},
                "api.extra": {"level": "python_signatures", "added": 3, "removed": 0, "changed": 0},
                "api.gone": {"level": "removed"},
                "api.zero": {"level": "python_signatures", "added": 0, "removed": 0, "changed": 0},
                "docs.readme": {"level": "file"},
                "tests.test_api": {"level": "python_signatures", "added": 0, "removed": 1, "changed": 0},
            },
            "local": {},
        },
        # The previous change carries its own producer-shaped interfaces: never consulted or shown.
        previous_change={
            "changes": {
                "state": "compared",
                "direct": ["old.gone"],
                "recheck": [],
                "interfaces": {"old.gone": {"level": "removed"}},
            }
        },
    )
    original = copy.deepcopy(mixed)
    wanted = {
        "en": [
            expected("en", "removed_file", ["api.gone"]),
            expected("en", "signature_review", ["api.core", "tests.test_api"]),
            expected("en", "file_only", ["docs.readme"]),
            expected("en", "additions", ["api.extra"]),
        ],
        "zh": [
            expected("zh", "removed_file", ["api.gone"]),
            expected("zh", "signature_review", ["api.core", "tests.test_api"]),
            expected("zh", "file_only", ["docs.readme"]),
            expected("zh", "additions", ["api.extra"]),
        ],
    }
    # First assertion: real rendered text, both languages, category order then ascending alias.
    assert rows(render(mixed, "en"), "en") == wanted["en"]
    assert rows(render(mixed, "zh"), "zh") == wanted["zh"]
    assert mixed == original
    for language in ("en", "zh"):
        view = render(mixed, language)
        lines = view.splitlines()
        shown = rows(view, language)
        # The groups follow the current-change summary and precede the closing advice.
        assert max(i for i, line in enumerate(lines) if line.startswith(current[language])) < min(
            i for i, line in enumerate(lines) if line in shown
        )
        assert max(i for i, line in enumerate(lines) if line in shown) < max(
            i for i, line in enumerate(lines) if "--brief" in line
        )
        # The all-zero record is omitted, never listed under any category; it is only carried by the
        # pre-existing current-changes group, like every other direct alias.
        assert "api.zero" not in "\n".join(shown)
        # Each reviewed alias appears in the current-changes group and once in its review row; the
        # two recheck aliases have one more carrier in the current-recheck group. The sixth direct
        # alias is beyond the existing five-alias cap of the current-changes group.
        carriers = {"api.core": 2, "api.extra": 3, "api.gone": 2, "docs.readme": 2, "tests.test_api": 2}
        for alias, count in carriers.items():
            assert sum(line.count(alias) for line in lines) == count
        assert sum(line.count("api.zero") for line in lines) == 1
        # Record structure, counts and level names are never rendered; only scoped aliases are.
        assert "python_signatures" not in view and '"level"' not in view
        assert not any(ch.isdigit() for line in shown for ch in line)
        # The previous-only alias never reaches these rows; it has exactly one carrier, the previous group.
        assert "old.gone" not in "\n".join(shown)
        assert sum(line.count("old.gone") for line in lines) == 1
        previous = ("Previous changes", "上轮变动")[language == "zh"]
        assert [line for line in lines if "old.gone" in line][0].startswith(previous)
        # Existing framing lines stay intact; no compatibility or verdict wording in the new rows.
        assert ("Read-only handoff" if language == "en" else "只读交接摘要") in view
        assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view
        for word in ("compat", "兼容", "verdict", "passed", "通过", "safe", "安全"):
            assert word not in "\n".join(shown)

    # Five aliases fit per category; a sixth triggers the existing overflow suffix, the rest are omitted.
    many = tuple(f"code.r_{i}" for i in range(7))
    overflow = packet(
        {
            "state": "compared",
            "direct": list(many) + ["docs.f_0", "docs.f_1"],
            "recheck": [],
            "interfaces": {
                **{alias: {"level": "removed"} for alias in many},
                "docs.f_0": {"level": "file"},
                "docs.f_1": {"level": "file"},
            },
            "local": {},
        }
    )
    for language in ("en", "zh"):
        view = render(overflow, language)
        assert rows(view, language) == [
            expected(language, "removed_file", many[:5], more=True),
            expected(language, "file_only", ["docs.f_0", "docs.f_1"]),
        ]
        hidden = "\n".join(rows(view, language))
        assert "code.r_5" not in hidden and "code.r_6" not in hidden

    # Only all-zero records: no group at all, and no label claims anything.
    zero = packet(
        {
            "state": "compared",
            "direct": ["api.zero"],
            "recheck": [],
            "interfaces": {"api.zero": {"level": "python_signatures", "added": 0, "removed": 0, "changed": 0}},
            "local": {},
        }
    )
    # An interfaces record outside direct: the whole projection is rejected, nothing is listed.
    extra = copy.deepcopy(mixed)
    extra["blocks"]["changes"]["interfaces"]["api.sneaky"] = {"level": "removed"}
    # A changed base is stale evidence: the comparison is not a review result.
    stale = copy.deepcopy(mixed)
    stale["blocks"]["changes"]["state"] = "base_changed"
    # Interruption: the comparison is stale and nothing is projected.
    stopped = copy.deepcopy(mixed)
    stopped["blocks"]["interruption"] = {"state": "recheck", "interval": "unknown"}
    for candidate, hidden in ((zero, ()), (extra, ("api.sneaky",)), (stale, ()), (stopped, ())):
        for language in ("en", "zh"):
            view = render(candidate, language)
            assert rows(view, language) == []
            assert all(labels[category][0] not in view and labels[category][1] not in view for category in order)
            assert all(alias not in view for alias in hidden)
    for language in ("en", "zh"):
        assert ("Base changed" if language == "en" else "基线已有变化") in render(stale, language)
        assert ("Unknown interruption" if language == "en" else "中断区间未知") in render(stopped, language)


# JOIN-09: routes written by the real project_view._routes (CHANGE-ROUTES-09) over a synthetic dependency
# graph, scoped by catalog map_refs that omit a private prerequisite, flow through the real
# project_view.visible_impact_steps into the real context_brief.render (UX-ROUTES-09). No stubs, no
# monkeypatch and no direct render-side helper call before the first assertion: the brief is inspected.
def test_join09_routes():
    import copy

    from strata_memory.application import host_python, project_view
    from strata_memory.ops.context_brief import render

    # (en, zh), indexed by language == "zh".
    title = ("Dependency recheck ", "依赖复核 ")
    more = (" (more in full packet)", "（其余见完整包）")
    current = ("Current recheck", "当前待复核")
    previous_title = ("Previous recheck", "上轮待复核")

    # A key depends on its values, so a change in a value impacts the key. api and secret are private
    # prerequisites outside map_refs: no route through them may be disclosed, not even via a distance.
    graph = {
        "doc": (),
        "api": ("doc",),
        "secret": ("check",),
        "policy": ("doc",),
        "ledger": ("api", "policy"),
        "guide": ("policy",),
        "check": ("api",),
        "tests.test_guide": ("secret", "guide"),
    }
    catalog = {"map_refs": ["doc", "policy", "ledger", "guide", "check", "tests.test_guide"]}

    def produced(direct, links, allowed):
        # Producer-shaped current changes: full-graph recheck like _differences, then the real _routes.
        scope = {"map_refs": list(allowed)}
        changes = {
            "state": "compared",
            "direct": list(direct),
            "recheck": list(host_python.affected(scope, links, frozenset(direct))),
            "interfaces": {alias: {"level": "file"} for alias in direct},
            "local": {},
        }
        project_view._routes(scope, links, changes, None)
        return changes

    def rows(view, language):
        index = language == "zh"
        # Pair rows plus the standalone overflow line, which carries no alias.
        return [line for line in view.splitlines() if line.startswith(title[index]) or line == more[index]]

    def row(language, alias, hop):
        return title[language == "zh"] + f'"{alias}" -> "{hop}"'

    previous = {
        "changes": {
            "state": "compared",
            "direct": ["old.root"],
            "recheck": ["old.leaf"],
            "interfaces": {"old.root": {"level": "file"}},
            "routes": {
                "old.root": {"distance": 0, "next_hop": "old.root"},
                "old.leaf": {"distance": 1, "next_hop": "old.root"},
            },
        }
    }
    mixed = {"blocks": {"project": {"module": "core"}, "changes": produced(("doc",), graph, catalog["map_refs"])}}
    mixed["blocks"]["previous_change"] = copy.deepcopy(previous)
    original = copy.deepcopy(mixed)
    # Visible routes only, nearest first then alias: the root is omitted, policy is one step from doc,
    # guide and ledger two, the test three through guide. Nothing through api, secret or check.
    pairs = (("policy", "doc"), ("guide", "policy"), ("ledger", "policy"), ("tests.test_guide", "guide"))
    wanted = {language: [row(language, alias, hop) for alias, hop in pairs] for language in ("en", "zh")}
    # First assertion: the new line through the real render, both languages.
    assert rows(render(mixed, "en"), "en") == wanted["en"]
    assert rows(render(mixed, "zh"), "zh") == wanted["zh"]
    changes = mixed["blocks"]["changes"]
    assert changes["routes"] == {
        "doc": {"distance": 0, "next_hop": "doc"},
        "policy": {"distance": 1, "next_hop": "doc"},
        "guide": {"distance": 2, "next_hop": "policy"},
        "ledger": {"distance": 2, "next_hop": "policy"},
        "tests.test_guide": {"distance": 3, "next_hop": "guide"},
    }
    assert [changes["routes"][alias]["distance"] for alias, _ in pairs] == [1, 2, 2, 3]
    assert {"api", "secret", "check"} <= set(changes["recheck"])
    assert project_view.visible_impact_steps(changes) == pairs
    for language in ("en", "zh"):
        view = render(mixed, language)
        lines = view.splitlines()
        shown = rows(view, language)
        text = "\n".join(shown)
        # No private route line: the omitted prerequisite is neither a row nor a hop, and the visible
        # node reachable only through it has no row. Previous-only aliases never reach these rows.
        for alias in ("api", "secret", "check", "old.root", "old.leaf"):
            assert f'"{alias}"' not in text
        # No distance, count, record key or verdict wording: aliases and the arrow only.
        assert not any(ch.isdigit() for ch in text)
        for word in (
            "distance",
            "next_hop",
            "exhaust",
            "complete",
            "hidden",
            "verdict",
            "距离",
            "穷尽",
            "隐藏",
            "通过",
        ):
            assert word not in text
        # The rows follow the current-change groups and precede the closing advice.
        assert max(i for i, line in enumerate(lines) if line.startswith(current[language == "zh"])) < min(
            i for i, line in enumerate(lines) if line in shown
        )
        assert max(i for i, line in enumerate(lines) if line in shown) < max(
            i for i, line in enumerate(lines) if "--brief" in line
        )
        # The previous-only leaf has exactly one carrier, the previous recheck group.
        carriers = [line for line in lines if "old.leaf" in line]
        assert len(carriers) == 1 and carriers[0].startswith(previous_title[language == "zh"])
        # Existing framing stays intact; the inline suffix of the five-alias recheck group is not a
        # route overflow, so no standalone overflow line appears without a cut.
        assert ("Read-only handoff" if language == "en" else "只读交接摘要") in view
        assert ("No current test verdict in this packet" if language == "en" else "本包无当前测试结论") in view
        assert more[language == "zh"] not in lines
    assert mixed == original

    # Invalid hop through the real projection: a hop to the private prerequisite, a hop whose distance is
    # not one less, a self hop, a root hopping elsewhere and an omitted intermediate route each reject
    # the whole projection; nothing is reconstructed and no row is rendered.
    broken = []
    for alias, hop in (("guide", "api"), ("tests.test_guide", "policy"), ("policy", "policy"), ("doc", "policy")):
        candidate = copy.deepcopy(mixed)
        candidate["blocks"]["changes"]["routes"][alias]["next_hop"] = hop
        broken.append(candidate)
    candidate = copy.deepcopy(mixed)
    del candidate["blocks"]["changes"]["routes"]["policy"]
    broken.append(candidate)
    # A changed base is stale evidence; the comparison is not a review result.
    stale = copy.deepcopy(mixed)
    stale["blocks"]["changes"]["state"] = "base_changed"
    # Previous-only routes: the current changes carry none, so the earlier ones are never consulted.
    previous_only = {
        "blocks": {
            "project": {"module": "core"},
            "changes": {"state": "compared", "direct": [], "recheck": [], "interfaces": {}, "local": {}},
            "previous_change": copy.deepcopy(previous),
        }
    }
    # Interruption: the comparison is stale and nothing is projected.
    stopped = copy.deepcopy(mixed)
    stopped["blocks"]["interruption"] = {"state": "recheck", "interval": "unknown"}
    for candidate in (*broken, stale, previous_only, stopped):
        for language in ("en", "zh"):
            view = render(candidate, language)
            lines = view.splitlines()
            assert rows(view, language) == []
            assert all(not line.startswith(title[language == "zh"]) for line in lines)
            assert " -> " not in view
            assert more[language == "zh"] not in lines
    for language in ("en", "zh"):
        # The rejected projection still lists the scoped aliases in the generic current-recheck group
        # only: the private prerequisite never gets a route row and the visible ones lose theirs. The
        # recheck list also carries the root, so the generic five-alias cap cuts the last three.
        rejected = render(broken[0], language)
        assert rows(rejected, language) == []
        assert changes["recheck"] == ["api", "check", "doc", "guide", "ledger", "policy", "secret", "tests.test_guide"]
        for alias in ("api", "check", "guide"):
            carriers = [line for line in rejected.splitlines() if f'"{alias}"' in line]
            assert carriers and all(line.startswith(current[language == "zh"]) for line in carriers)
        assert '"policy"' not in rejected and '"tests.test_guide"' not in rejected
        assert ("Base changed" if language == "en" else "基线已有变化") in render(stale, language)
        # Previous-only: the earlier routes are never consulted; the current change names nothing.
        earlier = render(previous_only, language)
        assert "tests.test_guide" not in earlier and "old.root" not in "\n".join(rows(earlier, language))
        assert [line for line in earlier.splitlines() if "old.leaf" in line][0].startswith(
            previous_title[language == "zh"]
        )
        assert ("Unknown interruption" if language == "en" else "中断区间未知") in render(stopped, language)

    # A longer visible chain: the real producer writes seven non-root routes; render keeps the five
    # nearest, adds the existing overflow line once and names neither of the two cut nodes.
    names = ["doc"] + [f"code.step_{i}" for i in range(7)]
    chain = {"doc": (), **{names[i]: (names[i - 1],) for i in range(1, len(names))}}
    long_packet = {"blocks": {"project": {"module": "core"}, "changes": produced(("doc",), chain, names)}}
    assert len(long_packet["blocks"]["changes"]["routes"]) == 8
    for language in ("en", "zh"):
        view = render(long_packet, language)
        shown = rows(view, language)
        assert shown == [row(language, names[i], names[i - 1]) for i in range(1, 6)] + [more[language == "zh"]]
        # Exactly one standalone overflow line; the recheck group's inline suffix is not one.
        assert view.splitlines().count(more[language == "zh"]) == 1
        assert "code.step_5" not in "\n".join(shown) and "code.step_6" not in "\n".join(shown)


# TASK-RETURNUI-11: for a delta sync with a reported_history window, render asks
# host_pack.returning_labels (TASK-RETURN-11, upstream absent here; stubbed with raising=False) for the
# joined window. The upstream helper owns every validation; render only reuses the earlier report lines,
# never repeats the current checkpoint and keeps the generic hint when the helper is missing or empty.
_RETURNUI11_WORD = {"en": "Earlier report", "zh": "早期自述"}
_RETURNUI11_SOURCE = {"en": "Reported", "zh": "自述"}
_RETURNUI11_HINT = {"en": "Earlier reports in full handoff packet", "zh": "早期步骤见完整交接包"}
# The enabled window split by host_sync.attach: recent.steps carries #2 and #3 (ending at after=3),
# the delta changes carry #4 (after+1..through), the current checkpoint is #5 and is never repeated.
_RETURNUI11_STEPS = (
    dict(sequence=2, completed="write_spec", next_step="write_tests", grade="historical_report"),
    dict(sequence=3, completed="write_tests", next_step="run_tests", grade="historical_report"),
)
_RETURNUI11_CHANGES = (dict(sequence=4, completed="run_tests", next_step="review", grade="reported"),)
_RETURNUI11_LABELS = (
    (2, "write_spec", "write_tests"),
    (3, "write_tests", "run_tests"),
    (4, "run_tests", "review"),
)


def _returnui11_delta(recent, steps=_RETURNUI11_STEPS, changes=_RETURNUI11_CHANGES):
    if recent is None:
        recent = dict(state="reported_history", steps=list(steps))
    return dict(state="delta", after=3, through=5, changes=list(changes), recent=recent)


def _returnui11_packet(steps=_RETURNUI11_STEPS, changes=_RETURNUI11_CHANGES, sync=None, **extra):
    point = dict(grade="reported", sequence=5, completed="review", next_step="merge", decision="hidden-decision")
    if sync is None:
        sync = _returnui11_delta(None, steps, changes)
    blocks = dict(project={"module": "checkout"}, checkpoint=point, sync=sync)
    blocks.update(extra)
    return {"blocks": blocks}


def _returnui11_stub(monkeypatch, result, name="returning_labels"):
    from strata_memory.application import host_pack

    calls = []

    def helper(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_pack, name, helper, raising=False)
    return calls


def _returnui11_rows(view):
    return [line for line in view.splitlines() if line.startswith(("#2 ", "#3 ", "#4 "))]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_returnui11_delta_timeline_joins_window_before_current(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    packet = _returnui11_packet()
    original = copy.deepcopy(packet)
    calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS)
    snapshot_calls = _returnui11_stub(monkeypatch, (), "recent_labels")
    lines = render(packet, language).splitlines()
    word = _RETURNUI11_WORD[language]
    # Oldest first: the snapshot segment then the delta segment, each exactly once.
    assert _returnui11_rows("\n".join(lines)) == [
        f'#2 {word}  "write_spec" → "write_tests"',
        f'#3 {word}  "write_tests" → "run_tests"',
        f'#4 {word}  "run_tests" → "review"',
    ]
    # The current checkpoint follows the window and appears exactly once, nothing after it.
    current = [i for i, line in enumerate(lines) if line.startswith("#5 ")]
    assert len(current) == 1
    assert lines[current[0] - 3 : current[0]] == _returnui11_rows("\n".join(lines))
    assert lines[current[0]] == f'#5 {_RETURNUI11_SOURCE[language]}  "review" → "merge"'
    assert not _returnui11_rows("\n".join(lines[current[0] + 1 :]))
    # Joined rows replace the generic hint; grades and decisions are never rendered.
    assert _RETURNUI11_HINT[language] not in "\n".join(lines)
    assert "hidden-decision" not in "\n".join(lines) and "historical_report" not in "\n".join(lines)
    # Only the synced blocks reach the returning helper; the snapshot helper is not consulted.
    assert calls == [packet["blocks"]] and snapshot_calls == []
    assert packet == original


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_returnui11_delta_falls_back_when_helper_missing_or_empty(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    packet = _returnui11_packet()
    # An empty join (any upstream anomaly) keeps the generic hint for the invalid delta.
    calls = _returnui11_stub(monkeypatch, ())
    view = render(packet, language)
    assert _returnui11_rows(view) == [] and _RETURNUI11_HINT[language] in view
    assert f"{_RETURNUI11_WORD[language]}  " not in view and view.count("#5 ") == 1
    assert calls == [packet["blocks"]]
    # A missing or non-callable helper is skipped exactly like an empty one.
    baseline = render(packet, language)
    for missing in (None, "not_callable"):
        monkeypatch.setattr(host_pack, "returning_labels", missing, raising=False)
        view = render(packet, language)
        assert _returnui11_rows(view) == [] and view == baseline
    monkeypatch.delattr(host_pack, "returning_labels", raising=False)
    view = render(packet, language)
    assert _returnui11_rows(view) == [] and view == baseline and _RETURNUI11_HINT[language] in view
    # A snapshot-only helper with labels never fills a delta window: no reads, no substitution.
    snapshot_calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS, "recent_labels")
    view = render(packet, language)
    assert _returnui11_rows(view) == [] and view == baseline and snapshot_calls == []
    assert "write_spec" not in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_returnui11_snapshot_branch_keeps_recent_labels(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    snapshot = dict(
        state="snapshot",
        discard_previous=True,
        through=4,
        recent=dict(state="reported_history", steps=list(_RETURNUI11_STEPS)),
    )
    packet = _returnui11_packet(sync=snapshot)
    packet["blocks"]["checkpoint"].update(sequence=4, completed="run_tests", next_step="review")
    calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS)
    snapshot_calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS[:2], "recent_labels")
    lines = render(packet, language).splitlines()
    word = _RETURNUI11_WORD[language]
    current = [i for i, line in enumerate(lines) if line.startswith("#4 ")]
    assert len(current) == 1
    assert lines[current[0] - 2 : current[0]] == [
        f'#2 {word}  "write_spec" → "write_tests"',
        f'#3 {word}  "write_tests" → "run_tests"',
    ]
    assert calls == [] and len(snapshot_calls) == 1
    assert _RETURNUI11_HINT[language] not in "\n".join(lines)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_returnui11_silent_for_interruption_and_other_states(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS)
    snapshot_calls = _returnui11_stub(monkeypatch, _RETURNUI11_LABELS, "recent_labels")
    # Interruption skips the whole checkpoint branch: no helper, no timeline, no generic hint.
    view = render(_returnui11_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert ("Unknown interruption" if language == "en" else "中断区间未知") in view
    assert "#5" not in view and _returnui11_rows(view) == [] and _RETURNUI11_HINT[language] not in view
    # Only reported_history asks for a join; covered_by_delta and unavailable keep their own lines.
    covered = _returnui11_packet(sync=_returnui11_delta({"state": "covered_by_delta"}))
    view = render(covered, language)
    assert _returnui11_rows(view) == [] and _RETURNUI11_HINT[language] in view and view.count("#5 ") == 1
    unavailable = _returnui11_packet(sync=_returnui11_delta({"state": "unavailable"}))
    view = render(unavailable, language)
    assert ("Earlier steps unavailable" if language == "en" else "早期步骤不可用") in view
    assert _returnui11_rows(view) == [] and _RETURNUI11_HINT[language] not in view
    assert "hidden-decision" not in view
    assert calls == [] and snapshot_calls == []


# JOIN-11: a returning host (host A after B continued) has its explicitly enabled window split by
# host_sync.attach between recent.steps (ending at after) and the delta changes (after+1..through).
# Journal rows in the _Journal.record body format flow through the real host_delta._labels into a
# sync-shaped delta, then through the real host_pack.returning_labels (TASK-RETURN-11) into the real
# context_brief.render. No stubs, no monkeypatch and no direct helper call: the brief alone is inspected.
def test_join11_return():
    import copy
    import json

    from strata_memory.application import host_delta
    from strata_memory.application.host_checkpoint import _hash
    from strata_memory.ops.context_brief import render

    word = {"en": "Earlier report", "zh": "早期自述"}
    source = {"en": "Reported", "zh": "自述"}
    hint = {"en": "Earlier reports in full handoff packet", "zh": "早期步骤见完整交接包"}
    reconciled = {"en": "Reconciled after interruption, interval unknown", "zh": "中断后重建，区间未知"}
    interrupted = {"en": "Unknown interruption", "zh": "中断区间未知"}
    header = ("Read-only handoff", "只读交接摘要")
    no_verdict = ("No current test verdict in this packet", "本包无当前测试结论")
    # (completed, next_step) per sequence 1..5. Every row also carries a decision that is never rendered.
    steps = {
        1: ("bootstrap", "write_spec"),
        2: ("write_spec", "write_tests"),
        3: ("write_tests", "run_tests"),
        4: ("run_tests", "review"),
        5: ("review", "merge"),
    }
    recovery = {"origin": "host_reconciled", "interval": "unknown"}

    def journal(reconciled_seqs=()):
        # _Journal.record rows: (seq, event, digest, body).
        # body = [snapshot, "completed:next_step:decision", outcome].
        out = []
        for seq, (completed, next_step) in steps.items():
            body = json.dumps(
                [
                    {"head": "a" * 64},
                    f"{completed}:{next_step}:secret-decision-{seq}",
                    "reconciled" if seq in reconciled_seqs else "reported",
                ],
                separators=(",", ":"),
            )
            event = _hash(f"event-{seq}")
            out.append((seq, event, _hash(["scope", event, seq, body]), body))
        return out

    def delta(step_rows, change_rows, after=3):
        # host_sync.attach: changes = _labels(rows[after:], through); the earlier part of the enabled
        # window is _labels(rows[start:stop], through) with stop = min(after, len(rows) - 1).
        through = len(steps)
        return dict(
            state="delta",
            after=after,
            through=through,
            changes=host_delta._labels(change_rows, through),
            recent=dict(state="reported_history", steps=host_delta._labels(step_rows, through)),
        )

    def packet(sync, point=None, **extra):
        # _parts: checkpoint = grade, sequence, completed, next_step, decision [, recovery].
        checkpoint = dict(
            grade="reported", sequence=5, completed="review", next_step="merge", decision="hidden-decision"
        )
        checkpoint.update(point or {})
        blocks = dict(project={"module": "checkout"}, checkpoint=checkpoint, sync=sync)
        blocks.update(extra)
        return {"blocks": blocks}

    def timeline(view):
        # Every sequence line of the brief: earlier reports and the current checkpoint.
        return [line for line in view.splitlines() if line.startswith("#")]

    def expected(language):
        return [
            f'#2 {word[language]}  "write_spec" → "write_tests"',
            f'#3 {word[language]}  "write_tests" → "run_tests"',
            f'#4 {word[language]}  "run_tests" → "review"',
            f'#5 {source[language]}  "review" → "merge"',
        ]

    rows = journal()
    after = 3
    # recent_steps=3 on the five-row prefix: start = len(rows) - 1 - 3 = 1, stop = min(after, len(rows) - 1) = 3,
    # so the snapshot segment carries #2 and #3 and the delta segment carries #4 and #5.
    start = len(rows) - 1 - 3
    stop = min(after, len(rows) - 1)
    returning = packet(delta(rows[start:stop], rows[after:], after))
    original = copy.deepcopy(returning)
    # Producer shapes: the delta row #5 is the reported current, every window row is historical, and the
    # checkpoint repeats exactly that current row's labels.
    assert [row["sequence"] for row in returning["blocks"]["sync"]["recent"]["steps"]] == [2, 3]
    assert [row["sequence"] for row in returning["blocks"]["sync"]["changes"]] == [4, 5]
    assert [row["grade"] for row in returning["blocks"]["sync"]["changes"]] == ["historical_report", "reported"]
    # First decisive assertion: the joined window, oldest first, through the real render in both languages.
    assert timeline(render(returning, "en")) == expected("en")
    assert timeline(render(returning, "zh")) == expected("zh")
    for language in ("en", "zh"):
        view = render(returning, language)
        lines = view.splitlines()
        current = [i for i, line in enumerate(lines) if line.startswith("#5 ")]
        # The three earlier rows sit directly before the current checkpoint, which appears exactly once
        # with its own source and is never repeated as an earlier report; nothing follows it.
        assert len(current) == 1 and lines[current[0] - 3 : current[0]] == expected(language)[:3]
        assert lines[current[0]] == expected(language)[3] and timeline("\n".join(lines[current[0] + 1 :])) == []
        assert not any(line.startswith(f"#5 {word[language]}") for line in lines)
        # The joined rows replace the generic hint; the out-of-window #1 never surfaces.
        assert hint[language] not in view and "bootstrap" not in view
        # Decisions (per row and checkpoint), grades and recovery records are never disclosed.
        assert "secret-decision" not in view and "hidden-decision" not in view
        assert "historical_report" not in view and "recovery" not in view and "host_reconciled" not in view
        assert header[language == "zh"] in view and no_verdict[language == "zh"] in view
    assert returning == original

    # Any anomaly rejects the whole join through the real render: no partial window from one segment, the
    # generic hint stays and the current checkpoint is still shown exactly once with its own labels.
    mismatched = packet(delta(rows[start:stop], rows[after:], after), point={"completed": "other_work"})
    missing_recent = packet(delta([rows[1]], rows[after:], after))  # #3 missing: #2 then #4 is a gap.
    missing_delta = packet(delta(rows[start:stop], rows[after + 1 :], after))  # #4 missing: not after+1..through.
    reconciled_step = packet(delta(journal({3})[start:stop], rows[after:], after))  # #3 carries recovery.
    duplicates = packet(delta([rows[1], rows[2], rows[2]], rows[after:], after))  # #3 twice: not contiguous.
    for candidate in (mismatched, missing_recent, missing_delta, reconciled_step, duplicates):
        for language in ("en", "zh"):
            view = render(candidate, language)
            lines = view.splitlines()
            shown = timeline(view)
            # No partial display: only the current checkpoint line remains, never an earlier report.
            assert len(shown) == 1 and shown[0].startswith(f"#5 {source[language]}  ")
            assert not any(line.startswith(("#2 ", "#3 ", "#4 ")) for line in lines)
            assert word[language] + "  " not in view and hint[language] in view
            assert view.count("#5 ") == 1
            # The mismatched current keeps its own labels; the hidden delta labels are not reconstructed.
            current_labels = "other_work" if candidate is mismatched else "review"
            assert shown == [f'#5 {source[language]}  "{current_labels}" → "merge"']
            assert "write_spec" not in view and "write_tests" not in view and "secret-decision" not in view
            assert "recovery" not in view and header[language == "zh"] in view
    assert "run_tests" not in render(missing_delta, "en")

    # A reconciled current checkpoint: the join is rejected, the source says so and no earlier row appears.
    reconciled_current = packet(
        delta(journal({5})[start:stop], journal({5})[after:], after), point={"recovery": dict(recovery)}
    )
    for language in ("en", "zh"):
        view = render(reconciled_current, language)
        lines = view.splitlines()
        assert timeline(view) == [f'#5 {reconciled[language]}  "review" → "merge"']
        assert lines.count(timeline(view)[0]) == 1 and hint[language] in view
        assert "recovery" not in view and "host_reconciled" not in view and "secret-decision" not in view
        assert not any(line.startswith(("#2 ", "#3 ", "#4 ")) for line in lines)

    # Interruption skips the whole checkpoint branch: no join, no timeline, no hint and no current line.
    stopped = packet(
        delta(rows[start:stop], rows[after:], after), interruption={"state": "recheck", "interval": "unknown"}
    )
    for language in ("en", "zh"):
        view = render(stopped, language)
        assert interrupted[language] in view
        assert timeline(view) == [] and "#5" not in view and hint[language] not in view
        assert "write_spec" not in view and "merge" not in view and "secret-decision" not in view
        assert "hidden-decision" not in view
    assert original == packet(delta(rows[start:stop], rows[after:], after))


# UX-VERDICT-16: the previous_verification line must not collapse a carried verifier that timed out or
# crashed into a coarse failure. render asks host_pack.historical_check_kind (TASK-VERDICT-16, upstream
# absent here; stubbed with raising=False) for one fixed kind and maps it to fixed bilingual wording under
# the unchanged recheck prefix. The upstream helper owns every packet check; render keeps the neutral
# unknown when the helper is missing, non-callable or returns anything but a known plain str, never
# shows raw status, timestamps or identifiers, and stays silent under an interruption.
_VERDICT16_SHA = "0123456789abcdef" * 4
_VERDICT16_SHORT = _VERDICT16_SHA[:12]
_VERDICT16_STAMP = "2026-12-29T00:00:00.000000+00:00"
_VERDICT16_PREFIX = {"en": "Previous check, recheck required", "zh": "历史验证，须复查"}
_VERDICT16_TEXT = {
    "unknown": {"en": "historical result unknown", "zh": "历史结果未知"},
    "passed": {"en": "historical pass", "zh": "历史检查通过"},
    "check_false": {"en": "historical check returned false", "zh": "历史检查返回 false"},
    "timed_out": {"en": "verifier timed out, result inconclusive", "zh": "验证器超时，结果不确定"},
    "execution_error": {"en": "verifier execution error, result inconclusive", "zh": "验证器执行出错，结果不确定"},
}
_VERDICT16_INTERRUPTED = {"en": "Unknown interruption interval", "zh": "中断区间未知"}
_VERDICT16_NO_VERDICT = {"en": "No current test verdict in this packet", "zh": "本包无当前测试结论"}


def _verdict16_carried(sha=_VERDICT16_SHA, **extra):
    # Shape of host_observations.carried: display fields plus the outcome receipt. outcome,
    # verification_status and verdict only mean something through the upstream helper.
    carried = dict(
        sequence=5,
        verifier_sha256=sha,
        environment_sha256="c" * 64,
        sources=["api"],
        observed_at=_VERDICT16_STAMP,
        recheck_required=True,
        outcome="failed",
        verification_status="inconclusive",
        verdict="timed_out",
    )
    carried.update(extra)
    return carried


def _verdict16_packet(previous="carried", **extra):
    blocks = dict(project={"module": "checkout"})
    if previous == "carried":
        blocks["previous_verification"] = _verdict16_carried()
    elif previous is not None:
        blocks["previous_verification"] = previous
    blocks.update(extra)
    return {"blocks": blocks}


def _verdict16_stub(monkeypatch, result):
    from strata_memory.application import host_pack

    calls = []

    def helper(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_pack, "historical_check_kind", helper, raising=False)
    return calls


def _verdict16_lines(view, language):
    return [line for line in view.splitlines() if line.startswith(_VERDICT16_PREFIX[language])]


def _verdict16_expected(language, kind, sha=_VERDICT16_SHA):
    line = f"{_VERDICT16_PREFIX[language]} {_VERDICT16_TEXT[kind][language]}"
    return line + f'  "{sha[:12]}"' if sha is not None else line


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("kind", ["passed", "check_false", "timed_out", "execution_error", "unknown"])
def test_ux_verdict16_names_each_kind_under_the_recheck_prefix(monkeypatch, language, kind):
    import copy

    from strata_memory.ops.context_brief import render

    packet = _verdict16_packet()
    original = copy.deepcopy(packet)
    calls = _verdict16_stub(monkeypatch, kind)
    view = render(packet, language)
    # Exactly one historical line: the kept prefix, the fixed wording, then the verifier prefix.
    assert _verdict16_lines(view, language) == [_verdict16_expected(language, kind)]
    assert view.count(_VERDICT16_SHORT) == 1
    # Only the scoped blocks reach the helper; the packet is not mutated.
    assert calls == [packet["blocks"]] and packet == original
    # Never the old coarse label, a raw kind or status word, a timestamp or another identifier.
    for raw in (
        "failed",
        "失败",
        "timed_out",
        "execution_error",
        "check_false",
        "verification_status",
        "recheck_required",
        "observed",
        _VERDICT16_STAMP,
        _VERDICT16_SHA,
        "c" * 64,
        "verifier_sha256",
        "environment_sha256",
        "sources",
    ):
        assert raw not in view
    for other in _VERDICT16_TEXT:
        if other != kind:
            assert _VERDICT16_TEXT[other][language] not in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_verdict16_neutral_unknown_when_helper_missing_or_odd(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    packet = _verdict16_packet()
    monkeypatch.delattr(host_pack, "historical_check_kind", raising=False)
    # Absent upstream helper: even a legacy passed-looking outcome is not interpreted here.
    baseline = render(packet, language)
    assert _verdict16_lines(baseline, language) == [_verdict16_expected(language, "unknown")]
    assert _VERDICT16_TEXT["passed"][language] not in baseline
    for odd in (None, "not_callable"):
        monkeypatch.setattr(host_pack, "historical_check_kind", odd, raising=False)
        assert render(packet, language) == baseline
    # Any value but a known plain str keeps the same neutral line: unhashable, subclass, unknown,
    # wrong case, padded, bool or non-str never raise and never become a kind.
    for odd in (
        None,
        (),
        ["passed"],
        {"passed"},
        ("passed",),
        "failed",
        "Passed",
        "passed ",
        " passed",
        "unknownx",
        type("Kind", (str,), {})("passed"),
        1,
        True,
    ):
        calls = _verdict16_stub(monkeypatch, odd)
        view = render(packet, language)
        assert view == baseline and calls == [packet["blocks"]]
    # An explicit unknown from the helper is the very same line.
    _verdict16_stub(monkeypatch, "unknown")
    assert render(packet, language) == baseline
    monkeypatch.delattr(host_pack, "historical_check_kind", raising=False)
    # A legacy block without verdict or receipt is still just the neutral line.
    legacy = _verdict16_packet({"outcome": "passed", "verifier_sha256": "f" * 64})
    assert _verdict16_lines(render(legacy, language), language) == [_verdict16_expected(language, "unknown", "f" * 64)]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_verdict16_verifier_prefix_only_for_plain_lowercase_hex_digest(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    _verdict16_stub(monkeypatch, "passed")
    # A plain lowercase 64 hex digest shows exactly its first twelve characters, once.
    for sha in (_VERDICT16_SHA, "f" * 64):
        view = render(_verdict16_packet(_verdict16_carried(sha)), language)
        assert _verdict16_lines(view, language) == [_verdict16_expected(language, "passed", sha)]
        assert view.count(sha[:12]) == 1 and sha[:13] not in view and sha not in view
    # Uppercase, wrong length, non-hex, padded, non-str or a str subclass: the digest part is omitted,
    # never partially shown or replaced by a placeholder; the historical line itself stays.
    for odd in (
        "0123456789ABCDEF" * 4,
        _VERDICT16_SHA[:63],
        _VERDICT16_SHA + "0",
        "g" * 64,
        " " + _VERDICT16_SHA[:63],
        _VERDICT16_SHA + "\n",
        5,
        None,
        ["0" * 64],
        type("Sha", (str,), {})(_VERDICT16_SHA),
    ):
        view = render(_verdict16_packet(_verdict16_carried(odd)), language)
        shown = _verdict16_lines(view, language)
        assert shown == [_verdict16_expected(language, "passed", None)]
        assert "[—]" not in shown[0] and shown[0] == shown[0].rstrip()
    # Missing key, a non-dict or a None block: no exception and no digest; the helper still owns the kind.
    for previous in ({"sequence": 5}, ["verifier_sha256"], None, 7):
        view = render({"blocks": {"project": {"module": "checkout"}, "previous_verification": previous}}, language)
        assert _verdict16_lines(view, language) == [_verdict16_expected(language, "passed", None)]
        assert "[—]" not in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_verdict16_silent_for_interruption_or_missing_block(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    calls = _verdict16_stub(monkeypatch, "passed")
    # Interruption: no historical line and no helper read; the suppression notice and the other
    # suppression rules are unchanged.
    stopped = render(_verdict16_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert _verdict16_lines(stopped, language) == [] and calls == []
    assert _VERDICT16_INTERRUPTED[language] in stopped
    assert _VERDICT16_NO_VERDICT[language] in stopped
    for hidden in (_VERDICT16_SHORT, _VERDICT16_TEXT["passed"][language], _VERDICT16_TEXT["unknown"][language]):
        assert hidden not in stopped
    # No carried block: nothing to say and no helper read.
    absent = render(_verdict16_packet(None), language)
    assert _verdict16_lines(absent, language) == [] and calls == []
    assert _VERDICT16_SHORT not in absent


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_verdict16_changes_only_the_historical_line(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    # A full packet: every other section renders identically whichever kind the helper names.
    packet = _verdict16_packet(
        checkpoint=dict(grade="reported", sequence=5, completed="review", next_step="merge", decision="hidden"),
        observations={"tests": {"code.step": "failed"}},
        actions={"repair": {"state": "verify"}},
        next_check={"action": "repair", "state": "verify"},
        changes={"state": "compared", "direct": ["code.step"], "local": {}},
        previous_change={"changes": {"recheck": ["code.step"]}},
    )
    monkeypatch.delattr(host_pack, "historical_check_kind", raising=False)
    before = render(packet, language).splitlines()
    neutral = _verdict16_expected(language, "unknown")
    assert before.count(neutral) == 1
    position = before.index(neutral)
    # The current test groups keep their own wording; only the historical line changes.
    failed = {"en": 'Failed  "code.step"', "zh": '失败  "code.step"'}[language]
    assert failed in before and before.index(failed) > position
    for kind in ("passed", "check_false", "timed_out", "execution_error", "unknown"):
        _verdict16_stub(monkeypatch, kind)
        after = render(packet, language).splitlines()
        assert len(after) == len(before)
        named = _verdict16_expected(language, kind)
        # An explicit unknown is the neutral line itself, so nothing differs at all.
        assert [(a, b) for a, b in zip(before, after) if a != b] == ([] if named == neutral else [(neutral, named)])
        assert after.count(named) == 1 and after.index(named) == position and failed in after


# JOIN-16: the real render through the real host_pack.historical_check_kind, neither stubbed nor probed.
# A carried receipt in the production shape (handoff_verify display fields plus the host_outcome receipt)
# that ended in a verifier execution error must be named as such under the recheck prefix, never as the
# old coarse failure and never as the neutral unknown an absent classifier would leave. A timeout and a
# false check keep their own wording in both languages, a contradictory triple stays unknown, nothing
# private is disclosed, the packet is not mutated, and an interruption still suppresses the line.
def test_join16_verdict():
    import copy

    from strata_memory.ops.context_brief import render

    prefix = {"en": "Previous check, recheck required ", "zh": "历史验证，须复查 "}
    text = {
        "unknown": {"en": "historical result unknown", "zh": "历史结果未知"},
        "passed": {"en": "historical pass", "zh": "历史检查通过"},
        "check_false": {"en": "historical check returned false", "zh": "历史检查返回 false"},
        "timed_out": {"en": "verifier timed out, result inconclusive", "zh": "验证器超时，结果不确定"},
        "execution_error": {
            "en": "verifier execution error, result inconclusive",
            "zh": "验证器执行出错，结果不确定",
        },
    }
    interrupted = {"en": "Unknown interruption interval", "zh": "中断区间未知"}
    no_verdict = {"en": "No current test verdict in this packet", "zh": "本包无当前测试结论"}
    sha = "0123456789abcdef" * 4
    environment = "c" * 64
    stamp = "2026-12-29T00:00:00.000000+00:00"

    def carried(outcome="failed", status="inconclusive", verdict="execution_error", **extra):
        # host_pack.carried: the handoff_verify prior_check display (outcome, sources, digests,
        # recheck_required, sequence) joined with the host_outcome receipt (observed_at,
        # verification_status and, for v2 records, verdict). A legacy record has no verdict.
        row = dict(
            outcome=outcome,
            sources=["api"],
            verifier_sha256=sha,
            environment_sha256=environment,
            recheck_required=True,
            sequence=5,
            observed_at=stamp,
            verification_status=status,
        )
        if verdict is not None:
            row["verdict"] = verdict
        row.update(extra)
        return row

    def packet(previous="carried", **extra):
        blocks = dict(
            project={"module": "checkout"},
            goal={"state": "disputed", "items": []},
            stage={"state": "verify", "items": []},
            changes={"state": "compared", "local": {}},
            checkpoint={"sequence": 5, "completed": "run_tests", "next_step": "merge"},
            sync={"recent": {"state": "unavailable"}},
        )
        if previous == "carried":
            blocks["previous_verification"] = carried()
        elif previous is not None:
            blocks["previous_verification"] = previous
        blocks.update(extra)
        return {"blocks": blocks}

    def historical(view, language):
        return [line for line in view.splitlines() if line.startswith(prefix[language])]

    def expected(language, kind):
        return prefix[language] + text[kind][language] + f'  "{sha[:12]}"'

    def other_wordings(view, language, kind):
        # The fixed wording of every kind but the named one, in both languages, stays out of the view.
        for named, words in text.items():
            if named != kind:
                for word in words.values():
                    assert word not in view

    crashed = packet()
    original = copy.deepcopy(crashed)
    # First decisive assertion: the production classifier names the crashed verifier in English. The old
    # control, which has no verdict to read, renders the neutral unknown instead (asserted below).
    english = render(crashed, "en")
    assert historical(english, "en") == [expected("en", "execution_error")]
    assert "verifier execution error" in english
    views = {"en": english, "zh": render(crashed, "zh")}
    for language, view in views.items():
        lines = historical(view, language)
        # One historical line: the kept recheck prefix, an explicitly inconclusive result, the digest prefix.
        assert lines == [expected(language, "execution_error")] and view.count(prefix[language]) == 1
        inconclusive = {"en": "result inconclusive", "zh": "结果不确定"}[language]
        assert inconclusive in lines[0]
        assert {"en": "recheck required", "zh": "须复查"}[language] in lines[0]
        # Never the old coarse failure, a raw kind or status word, or another kind's wording. The fixed
        # English wording itself says "result inconclusive", so that word is not a raw-status probe here.
        for raw in ("failed", "失败", "execution_error", "timed_out", "check_false", "observed"):
            assert raw not in view
        other_wordings(view, language, "execution_error")
        # No private details: full digests, timestamp, receipt fields, consent or identifiers.
        for private in (
            sha,
            sha[:13],
            environment,
            stamp,
            "2026",
            "verifier_sha256",
            "environment_sha256",
            "sources",
            "api",
            "observed_at",
            "verification_status",
            "recheck_required",
            "sequence",
            "episode",
            "consent",
            "private_handoff_only",
            "training",
        ):
            assert private not in view
        # History only: the brief still carries no current verdict and no permission to execute.
        assert no_verdict[language] in view
    assert crashed == original

    # A timeout and a false check are distinct from the crash and from each other in both languages;
    # only the historical line changes between them.
    variants = {
        "timed_out": packet(carried(verdict="timed_out")),
        "check_false": packet(carried(status="observed", verdict="check_false")),
        "passed": packet(carried(outcome="passed", status="observed", verdict="passed")),
    }
    for kind, candidate in variants.items():
        for language in ("en", "zh"):
            view = render(candidate, language)
            assert historical(view, language) == [expected(language, kind)]
            other_wordings(view, language, kind)
            assert len(view.splitlines()) == len(views[language].splitlines())
            changed = [(a, b) for a, b in zip(views[language].splitlines(), view.splitlines()) if a != b]
            assert changed == [(expected(language, "execution_error"), expected(language, kind))]
            # Only a timed-out or crashed verifier is inconclusive; a false check is a conclusive result.
            if kind in ("timed_out", "execution_error"):
                assert {"en": "result inconclusive", "zh": "结果不确定"}[language] in view
            else:
                assert {"en": "result inconclusive", "zh": "结果不确定"}[language] not in view
            if kind != "timed_out":
                assert {"en": "timed out", "zh": "超时"}[language] not in view
            if kind != "check_false":
                assert {"en": "returned false", "zh": "返回 false"}[language] not in view

    # Contradictions, a dropped recheck flag and the legacy record without a verdict stay unknown: no
    # timeout wording for an observed timeout, no inconclusive wording, no inferred pass or failure.
    unknowns = {
        "observed timeout": carried(status="observed", verdict="timed_out"),
        "observed crash": carried(status="observed", verdict="execution_error"),
        "passed with error": carried(outcome="passed", verdict="execution_error"),
        "recheck not required": carried(recheck_required=False),
        "legacy without verdict": carried(verdict=None),
        "legacy passed": carried(outcome="passed", status="observed", verdict=None),
    }
    for label, previous in unknowns.items():
        for language in ("en", "zh"):
            view = render(packet(previous), language)
            assert historical(view, language) == [expected(language, "unknown")], label
            other_wordings(view, language, "unknown")
            for raw in (
                "failed",
                "失败",
                "timed out",
                "超时",
                "result inconclusive",
                "结果不确定",
                "execution error",
                "执行出错",
            ):
                assert raw not in view, label

    # An interruption invalidates the earlier result: no historical line at all, the suppression notice
    # stays, and neither the crash wording nor the digest prefix leaks.
    stopped = packet(interruption={"state": "recheck", "interval": "unknown"})
    for language in ("en", "zh"):
        view = render(stopped, language)
        assert historical(view, language) == [] and prefix[language].strip() not in view
        assert interrupted[language] in view and no_verdict[language] in view
        assert sha[:12] not in view
        other_wordings(view, language, None)
    assert crashed == original


# UX-RETEST-17: a returning agent sees the previous source gaps but not which authorized check to
# review first. render asks host_pack.first_retest (TASK-RETEST-17, upstream absent here; stubbed with
# raising=False) for at most one (alias, reason) pair and prints one advisory line under a fixed
# bilingual prefix. The helper owns every authorization, order and consistency check; render never
# derives a candidate from check_priority, tests, mappings or any other block, prints the reason only
# as one of four fixed labels, quotes the alias and stays silent when the helper is missing, the
# result is not a plain pair, the reason is unknown, or the packet carries an interruption or a
# checkpoint recovery. The first action and every other section are untouched.
_RETEST17_PREFIX = {"en": "Previous change · review first (advisory)", "zh": "上次变更·建议优先复核"}
_RETEST17_TEXT = {
    "review_failure": {"en": "review current failure", "zh": "建议复核当前失败"},
    "prior_failure": {"en": "previous failure needs checking", "zh": "上次失败需要核查"},
    "affected": {"en": "affected by change", "zh": "受本次变更影响"},
    "unmapped": {"en": "impact unknown", "zh": "影响未知"},
}
_RETEST17_INTERRUPTED = {"en": "Unknown interruption interval", "zh": "中断区间未知"}
_RETEST17_FIRST = {"en": "First check ", "zh": "先检查 "}
_RETEST17_ALIAS = "tests.test_a"


def _retest17_stub(monkeypatch, result):
    from strata_memory.application import host_pack

    calls = []

    def first_retest(blocks):
        calls.append(blocks)
        return result

    monkeypatch.setattr(host_pack, "first_retest", first_retest, raising=False)
    return calls


def _retest17_packet(**extra):
    # The scoped blocks carry everything the upstream helper would inspect. render reads none of it:
    # only the helper's pair decides the line, and a missing helper or an empty pair prints nothing
    # even though check_priority names a candidate.
    blocks = dict(
        project={"module": "checkout"},
        checkpoint=dict(sequence=4, completed="write_tests", next_step="run_tests"),
        previous_change={
            "from_sequence": 3,
            "to_sequence": 4,
            "advisory_only": True,
            "changes": {"direct": ["api.py"], "recheck": [_RETEST17_ALIAS]},
            "check_priority": [
                {"action": _RETEST17_ALIAS, "reason": "affected"},
                {"action": "tests.test_b", "reason": "prior_failure"},
            ],
            "retest": [_RETEST17_ALIAS, "tests.test_b"],
            "previous_tests": {_RETEST17_ALIAS: "passed"},
        },
        observations={"tests": {_RETEST17_ALIAS: "failed", "tests.test_b": "failed"}},
    )
    blocks.update(extra)
    return {"blocks": blocks}


def _retest17_lines(view, language):
    return [line for line in view.splitlines() if line.startswith(_RETEST17_PREFIX[language])]


def _retest17_expected(language, reason, alias=_RETEST17_ALIAS):
    from strata_memory.ops.context_brief import _quote

    return _RETEST17_PREFIX[language] + "  " + _quote(alias) + "  " + _RETEST17_TEXT[reason][language]


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("reason", ["review_failure", "prior_failure", "affected", "unmapped"])
def test_ux_retest17_names_each_reason_under_the_fixed_prefix(monkeypatch, language, reason):
    import copy

    from strata_memory.ops.context_brief import render

    packet = _retest17_packet()
    original = copy.deepcopy(packet)
    calls = _retest17_stub(monkeypatch, (_RETEST17_ALIAS, reason))
    view = render(packet, language)
    # Exactly one advisory line: the fixed prefix, the quoted alias, then the fixed reason label.
    assert _retest17_lines(view, language) == [_retest17_expected(language, reason)]
    assert view.count(_RETEST17_PREFIX[language]) == 1
    # Only the scoped blocks reach the helper, once; the packet is not mutated.
    assert calls == [packet["blocks"]] and packet == original
    # Never a raw reason code, another reason label, a no_known_impact wording, a field name or an
    # instruction to run a command. The other check_priority candidate is not surfaced by this line.
    line = _retest17_lines(view, language)[0]
    for raw in (
        "review_failure",
        "prior_failure",
        "no_known_impact",
        "No known impact",
        "pytest",
        "python -m",
        "check_priority",
        "previous_tests",
        "advisory_only",
    ):
        assert raw not in view
    assert "tests.test_b" not in line and line.count('"') == 2
    for other in _RETEST17_TEXT:
        if other != reason:
            assert _RETEST17_TEXT[other][language] not in view


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest17_quotes_alias_safely(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    secret = "sk-" + "abcdefghijklmnopqrstuvwxyz0123456789"
    # A secret or a non-printable alias is masked by the standard quote, never shown raw or partially.
    for alias in (secret, _RETEST17_ALIAS + "\n", "\x1b[31mtests.test_a", _RETEST17_ALIAS + "\x00"):
        _retest17_stub(monkeypatch, (alias, "affected"))
        view = render(_retest17_packet(), language)
        assert _retest17_lines(view, language) == [_retest17_expected(language, "affected", alias)]
        # The standard quote masks the whole alias as one unquoted placeholder.
        assert _retest17_lines(view, language)[0].count("[—]") == 1
        assert '"[—]"' not in view
        for raw in (secret, secret[:8], "\x1b", "\x00", "\n"):
            assert raw not in _retest17_lines(view, language)[0]
        assert secret not in view
    # Quotes and backslashes in a printable alias are escaped by the standard JSON quote, and a
    # shell-looking alias stays one quoted alias: it is data, never an instruction.
    for alias in ('tests."a"', "tests\\a", "tests.a; rm -rf /"):
        _retest17_stub(monkeypatch, (alias, "unmapped"))
        view = render(_retest17_packet(), language)
        line = _retest17_lines(view, language)
        assert line == [_retest17_expected(language, "unmapped", alias)]
        assert json.dumps(alias, ensure_ascii=False) in line[0]
        assert line[0].endswith(_RETEST17_TEXT["unmapped"][language])


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest17_silent_for_missing_helper_or_invalid_result(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    packet = _retest17_packet()
    monkeypatch.delattr(host_pack, "first_retest", raising=False)
    # Absent upstream helper: nothing is derived from check_priority, observations or the mappings.
    baseline = render(packet, language)
    assert _retest17_lines(baseline, language) == [] and _RETEST17_PREFIX[language] not in baseline
    for odd in (None, "not_callable", ("tests.test_a", "affected")):
        monkeypatch.setattr(host_pack, "first_retest", odd, raising=False)
        assert render(packet, language) == baseline
    # Any result but a plain (non-empty alias, known reason) pair of exact str is dropped without
    # unpacking: empty, wrong length, extra items, unknown or malformed reason, subclass, non-str,
    # unhashable, a dict or any other object. Nothing raises and the view equals the helper-less baseline.
    for odd in (
        (),
        [],
        None,
        (_RETEST17_ALIAS,),
        (_RETEST17_ALIAS, "affected", "extra"),
        (_RETEST17_ALIAS, "no_known_impact"),
        (_RETEST17_ALIAS, "unknown"),
        (_RETEST17_ALIAS, "Affected"),
        (_RETEST17_ALIAS, "affected "),
        (_RETEST17_ALIAS, ""),
        ("", "affected"),
        (_RETEST17_ALIAS, ["affected"]),
        (_RETEST17_ALIAS, None),
        (_RETEST17_ALIAS, 1),
        (type("Alias", (str,), {})(_RETEST17_ALIAS), "affected"),
        (_RETEST17_ALIAS, type("Reason", (str,), {})("affected")),
        (b"tests.test_a", b"affected"),
        {"affected"},
        {"action": _RETEST17_ALIAS, "reason": "affected"},
        [{"action": _RETEST17_ALIAS, "reason": "affected"}],
        5,
        True,
    ):
        calls = _retest17_stub(monkeypatch, odd)
        view = render(packet, language)
        assert view == baseline and calls == [packet["blocks"]]
        assert _RETEST17_PREFIX[language] not in view
    # A list pair is accepted like the earlier optional projections; a plain tuple is the normal shape.
    for pair in ((_RETEST17_ALIAS, "prior_failure"), [_RETEST17_ALIAS, "prior_failure"]):
        _retest17_stub(monkeypatch, pair)
        assert _retest17_lines(render(packet, language), language) == [_retest17_expected(language, "prior_failure")]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest17_silent_for_interruption_recovery_or_missing_blocks(monkeypatch, language):
    from strata_memory.ops.context_brief import render

    calls = _retest17_stub(monkeypatch, (_RETEST17_ALIAS, "review_failure"))
    # Interruption: no advisory line, no helper read; the suppression notice stays.
    stopped = render(_retest17_packet(interruption={"state": "recheck", "interval": "unknown"}), language)
    assert _retest17_lines(stopped, language) == [] and calls == []
    assert _RETEST17_INTERRUPTED[language] in stopped
    # A checkpoint reconciled after an interruption is a recovery: the earlier comparison is invalid.
    recovered = _retest17_packet()
    recovered["blocks"]["checkpoint"]["recovery"] = {"state": "reconciled"}
    assert _retest17_lines(render(recovered, language), language) == [] and calls == []
    # Without a checkpoint or without previous_change there is nothing to review first; the
    # helper is not consulted and the rest of the brief renders as before.
    for blocks in (
        {k: v for k, v in _retest17_packet()["blocks"].items() if k != "checkpoint"},
        {k: v for k, v in _retest17_packet()["blocks"].items() if k != "previous_change"},
    ):
        view = render({"blocks": blocks}, language)
        assert _RETEST17_PREFIX[language] not in view
    assert calls == []
    # An ordinary reported checkpoint restores the single advisory line.
    assert _retest17_lines(render(_retest17_packet(), language), language) == [
        _retest17_expected(language, "review_failure")
    ]
    assert len(calls) == 1


@pytest.mark.parametrize("language", ["en", "zh"])
def test_ux_retest17_adds_only_one_line_and_keeps_first_action(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    # A full packet: the first action, the test groups, the gaps and every other section render
    # identically whichever pair the helper names; only one advisory line is inserted.
    packet = _retest17_packet(
        actions={"repair": {"state": "verify"}, "ship": {"state": "blocked"}},
        next_check={"action": "repair", "state": "verify"},
        changes={"state": "compared", "direct": ["api.py"], "local": {"api.py": {"index": "same", "worktree": "same"}}},
    )
    monkeypatch.delattr(host_pack, "first_retest", raising=False)
    before = render(packet, language).splitlines()
    assert not _retest17_lines("\n".join(before), language)
    first = [line for line in before if line.startswith(_RETEST17_FIRST[language])]
    assert len(first) == 1
    for reason in ("review_failure", "prior_failure", "affected", "unmapped"):
        for alias in (_RETEST17_ALIAS, "tests.test_b"):
            _retest17_stub(monkeypatch, (alias, reason))
            after = render(packet, language).splitlines()
            assert len(after) == len(before) + 1
            named = _retest17_expected(language, reason, alias)
            assert after.count(named) == 1
            # Every other line is identical and in order; the first action keeps its wording and
            # follows the advisory line, so the agent reads the review hint before the first check.
            assert [line for line in after if line != named] == before
            assert after.index(named) < after.index(first[0])
            assert [line for line in after if line.startswith(_RETEST17_FIRST[language])] == first
    # An empty pair keeps the exact helper-less view.
    _retest17_stub(monkeypatch, ())
    assert render(packet, language).splitlines() == before


# JOIN-17: the real host_pack.first_retest (TASK-RETEST-17) behind the real render line (UX-RETEST-17),
# with nothing stubbed. The packet is shaped like the host_bridge projection for adjacent snapshots
# 1 -> 2: previous_change.retest grants, observations.tests current results and the independent
# previous_tests history, with check_priority rebuilt by the real retest_order over exactly those
# rows. A returning agent must read the first authorized check under the fixed advisory line, in the
# helper's order, and read nothing when the supplied list no longer matches its own evidence.
def test_join17_retest():
    import copy

    from strata_memory.algorithms.recovery_inputs import retest_order
    from strata_memory.ops.context_brief import render

    prefix = {"en": "Previous change · review first (advisory)", "zh": "上次变更·建议优先复核"}
    text = {
        "review_failure": {"en": "review current failure", "zh": "建议复核当前失败"},
        "prior_failure": {"en": "previous failure needs checking", "zh": "上次失败需要核查"},
        "affected": {"en": "affected by change", "zh": "受本次变更影响"},
        "unmapped": {"en": "impact unknown", "zh": "影响未知"},
    }
    interrupted = {"en": "Unknown interruption interval", "zh": "中断区间未知"}
    first_action = {"en": "First check ", "zh": "先检查 "}
    gap = {"en": "Previous change · pending checks", "zh": "上次变更·关联检查待核实"}
    prior, affected, passed, unrelated = (
        "tests.test_prior",
        "tests.test_affected",
        "tests.test_passed",
        "tests.test_unrelated",
    )

    def blocks():
        # Checkpoint 2 reported from 1. Three granted checks cover the changed source: one affected
        # with no earlier failure, one that failed before and has not run since, and one whose pass
        # for this version supersedes its earlier failure. The unrelated failed observation holds
        # no retest grant and is never listed in the priority.
        return dict(
            project={"module": "checkout"},
            checkpoint={"sequence": 2, "completed": "write_tests", "next_step": "run_tests"},
            changes={"state": "compared", "local": {}},
            actions={"repair": {"state": "verify"}, "ship": {"state": "blocked"}},
            next_check={"action": "repair", "state": "verify"},
            previous_change={
                "from_sequence": 1,
                "to_sequence": 2,
                "advisory_only": True,
                "changes": {"direct": ["api.py"], "recheck": ["api.py"]},
                "check_mapping": {"api.py": "mapped_pending"},
                "retest": {prior: "recheck", affected: "recheck", passed: "recheck"},
                "previous_tests": {prior: "failed", affected: "passed", passed: "failed"},
            },
            observations={"tests": {prior: "unknown", affected: "unknown", passed: "passed", unrelated: "failed"}},
        )

    def rows(scoped):
        # The rows host_bridge builds for the configured retest_order catalog: current result,
        # independent history (absent means unknown) and the granted impact, per granted check.
        previous = scoped["previous_change"]
        return tuple(
            (
                alias,
                scoped["observations"]["tests"][alias],
                previous["previous_tests"].get(alias, "unknown"),
                previous["retest"][alias],
            )
            for alias in (affected, prior, passed)
        )

    def regenerate(scoped):
        scoped["previous_change"]["check_priority"] = [
            dict(action=alias, reason=reason) for alias, reason in retest_order(rows(scoped))
        ]
        return scoped

    def listed(scoped):
        return [(item["action"], item["reason"]) for item in scoped["previous_change"]["check_priority"]]

    def view(scoped, language):
        return render({"blocks": scoped}, language)

    def advisory(scoped, language):
        return [line for line in view(scoped, language).splitlines() if line.startswith(prefix[language])]

    def expected(language, alias, reason):
        return prefix[language] + "  " + json.dumps(alias) + "  " + text[reason][language]

    packet = regenerate(blocks())
    original = copy.deepcopy(packet)
    # The supplied list is exactly the helper's rebuild: the prior failure outranks the affected
    # check, and the passed check is superseded out of the list despite its earlier failure.
    assert listed(packet) == [(prior, "prior_failure"), (affected, "affected")]
    assert passed not in [alias for alias, _ in listed(packet)]
    # First decisive assertion: the English brief names the prior failure as the check to review
    # first. The old backend has no such line at all.
    english = view(packet, "en")
    assert advisory(packet, "en") == [expected("en", prior, "prior_failure")]
    views = {"en": english, "zh": view(packet, "zh")}
    for language, shown in views.items():
        lines = shown.splitlines()
        # One advisory line in each language, after the previous-change gaps and before the first
        # action, which keeps its own wording and position at the end of the hint sequence.
        assert shown.count(prefix[language]) == 1
        assert lines.count(expected(language, prior, "prior_failure")) == 1
        assert lines.index(expected(language, prior, "prior_failure")) > lines.index(gap[language] + '  "api.py"')
        first = [line for line in lines if line.startswith(first_action[language])]
        assert first == [
            first_action[language] + '"repair"  ' + {"en": "Recheck evidence", "zh": "重新核验证据"}[language]
        ]
        assert lines.index(expected(language, prior, "prior_failure")) < lines.index(first[0])
        # The line carries only the fixed prefix, one quoted alias and the fixed reason label: no raw
        # reason code, no other reason label, no field name, no impact wording, no command.
        line = advisory(packet, language)[0]
        assert line.count('"') == 2 and prior in line and affected not in line and unrelated not in line
        assert passed not in line
        for raw in (
            "review_failure",
            "prior_failure",
            "no_known_impact",
            "No known impact",
            "check_priority",
            "previous_tests",
            "advisory_only",
            "retest",
            "pytest",
            "python -m",
        ):
            assert raw not in shown
        for other in text:
            if other != "prior_failure":
                assert text[other][language] not in shown
    # The unrelated failed observation is still an ordinary current failure in its own section; it
    # is never promoted to the review-first line because it holds no grant.
    assert '"tests.test_unrelated"' in english and "Failed  " + '"tests.test_unrelated"' in english
    assert packet == original

    # Order is the helper's, not the packet's: a supplied list in another order, a stale reason, or
    # a result that changed without regenerating the list are all rejected whole; no subset survives.
    for label, broken in (
        ("reordered", lambda scoped: scoped["previous_change"]["check_priority"].reverse()),
        ("stale reason", lambda scoped: scoped["previous_change"]["check_priority"][0].update(reason="affected")),
        ("result changed", lambda scoped: scoped["observations"]["tests"].update({prior: "failed"})),
        ("history changed", lambda scoped: scoped["previous_change"]["previous_tests"].update({prior: "passed"})),
        (
            "ungranted listed",
            lambda scoped: scoped["previous_change"]["check_priority"].append(
                dict(action=unrelated, reason="review_failure")
            ),
        ),
        ("not advisory", lambda scoped: scoped["previous_change"].update(advisory_only=False)),
        ("non-adjacent", lambda scoped: scoped["previous_change"].update(from_sequence=0)),
        ("other checkpoint", lambda scoped: scoped["checkpoint"].update(sequence=3)),
    ):
        candidate = regenerate(blocks())
        broken(candidate)
        for language in ("en", "zh"):
            assert advisory(candidate, language) == [], label
            assert prefix[language] not in view(candidate, language), label
    # A revoked grant or observation removes the candidate instead of promoting the next one.
    for label, revoke in (
        ("observation revoked", lambda scoped: scoped["observations"]["tests"].pop(prior)),
        ("grant revoked", lambda scoped: scoped["previous_change"]["retest"].pop(prior)),
        ("history absent", lambda scoped: scoped["previous_change"]["previous_tests"].pop(prior)),
    ):
        candidate = regenerate(blocks())
        revoke(candidate)
        for language in ("en", "zh"):
            assert advisory(candidate, language) == [], label
    assert packet == original

    # Supersession: once the prior failure passes for this version and the list is regenerated from
    # the same three maps, it leaves the list and the affected check becomes the first review. A
    # kept stale list naming the passed check prints nothing.
    superseded = regenerate(blocks())
    superseded["observations"]["tests"][prior] = "passed"
    regenerate(superseded)
    assert listed(superseded) == [(affected, "affected")]
    for language in ("en", "zh"):
        assert advisory(superseded, language) == [expected(language, affected, "affected")]
        assert text["prior_failure"][language] not in view(superseded, language)
    stale = regenerate(blocks())
    stale["observations"]["tests"][prior] = "passed"
    for language in ("en", "zh"):
        assert advisory(stale, language) == []
    # The passed check only ever resurfaces as an ordinary passed observation.
    assert '"tests.test_passed"' in view(superseded, "en")
    assert passed not in [alias for alias, _ in listed(superseded)]

    # An interruption or a checkpoint reconciled after one invalidates the earlier comparison: no
    # line in either language, the suppression notice stays, and no candidate leaks.
    stopped = regenerate(blocks())
    stopped["interruption"] = {"state": "recheck", "interval": "unknown"}
    recovered = regenerate(blocks())
    recovered["checkpoint"]["recovery"] = {"state": "reconciled"}
    for candidate in (stopped, recovered):
        for language in ("en", "zh"):
            shown = view(candidate, language)
            assert advisory(candidate, language) == [] and prefix[language] not in shown
            assert text["prior_failure"][language] not in shown and text["affected"][language] not in shown
            if candidate is stopped:
                assert interrupted[language] in shown
    assert packet == original
