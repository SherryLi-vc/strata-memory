import io
import json
import sys
from types import SimpleNamespace

import pytest

from strata_memory.application import host_experience as experience
from strata_memory.application.host_experience import preview
from strata_memory.governance.errors import ToolError
from strata_memory.ops.handoff_lesson import attempt_card, correction_card
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_verify import PROGRAM
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register
from tests.test_host_experience import correction as correction  # noqa: F401
from tests.test_host_experience import save as save  # noqa: F401
from tests.test_host_experience import setup as setup  # noqa: F401  (alias of the shared actual-project fixture)

FIELDS = dict(
    event="case-1",
    problem="The API sample gave no value",
    cause="Placeholder body",
    condition="Local demo API",
    solution="Return the expected integer",
)


@pytest.fixture
def lesson(monkeypatch, intake):
    def act(verify, *flags, token=None, fields=FIELDS):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(fields).encode())))
        return run("experience", *verify[1:3], "--token-file", str(token or intake[2]), *flags)

    return act


def test_review_and_replay(register, lesson, intake):
    verify = register(PROGRAM)
    with pytest.raises(ValueError):
        lesson(verify)
    assert run(*verify)["state"] == "passed"
    preview = lesson(verify)
    assert preview["state"] == "pending" and preview["authority"] == "operator_report"
    flags = ["--approve", preview["approval"]]
    with pytest.raises(ValueError):
        lesson(verify, *flags, fields=dict(FIELDS, solution="Other"))
    with pytest.raises(ToolError):
        lesson(verify, *flags, token=intake[3])
    saved = lesson(verify, *flags)
    assert saved == lesson(verify, *flags)
    assert saved["handoff_reference"].split(":")[0] == saved["id"]
    assert all(p.read_text() not in str((saved, preview)) for p in intake[2:4])


def test_reference_removed_after_preview(register, lesson, intake):
    verify = register(PROGRAM)
    assert run(*verify)["state"] == "passed"
    approval = lesson(verify)["approval"]
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    with pytest.raises(ValueError):
        lesson(verify, "--approve", approval)


def test_failed_cannot_write(register, lesson):
    verify = register("def verify(payload): return False")
    assert run(*verify)["state"] == "failed"
    with pytest.raises(ValueError):
        lesson(verify)


# UX-CASE-36 (SOLO): the upstream attempt_review is absent until merge, so these
# tests drive attempt_card through a local stand-in and drive correction_card against
# the real preview. No JOIN; no existing test body is modified.
HEX = "a" * 64


def review(state, condition=HEX, comparison="uncompared", advice=None):
    # Exact shape attempt_review is specified to return: four keys, no reason.
    _, expected = {
        "failed": ("test_failed", "avoid_repeat"),
        "passed": ("test_passed", "review_result"),
        "pending": ("awaiting_result", "wait"),
        "unknown": ("no_current_result", "verify_current"),
    }[state]
    return dict(state=state, condition=condition, comparison=comparison, advice=advice or expected)


def card(state, condition=HEX, comparison="uncompared"):
    reason, advice = {
        "failed": ("test_failed", "avoid_repeat"),
        "passed": ("test_passed", "review_result"),
        "pending": ("awaiting_result", "wait"),
        "unknown": ("no_current_result", "verify_current"),
    }[state]
    return dict(state=state, condition=condition, comparison=comparison, advice=advice, reason=reason)


@pytest.fixture
def upstream(monkeypatch):
    calls = []

    def install(result, *, fail=False, count=None):
        base = len(calls)  # count is relative to this install, so re-installs stay independent

        def fake(config, pin, *, action, prior=None):
            calls.append((config, pin, action, prior))
            if count is not None and len(calls) - base > count:
                raise AssertionError("attempt_review called more than once")
            if fail:
                raise ValueError("ATTEMPT_UNAVAILABLE")
            return result(action, prior) if callable(result) else result

        monkeypatch.setattr(experience, "attempt_review", fake, raising=False)
        return calls

    return install


@pytest.mark.parametrize(
    "state,comparison,prior",
    [("failed", "uncompared", None), ("passed", "uncompared", None), ("pending", "uncompared", None)],
)
def test_attempt_card_states(upstream, state, comparison, prior):
    calls = upstream(review(state, comparison=comparison), count=1)
    card_ = attempt_card("config", HEX, action="unit", prior=prior)
    assert card_ == card(state, comparison=comparison) and card_["state"] == state
    assert calls == [("config", HEX, "unit", prior)]


def test_attempt_card_comparison(upstream):
    # Stand-in honours the spec: comparison reflects prior vs condition.
    upstream(
        lambda action, prior: review(
            "unknown", comparison="uncompared" if prior is None else "same" if prior == HEX else "different"
        ),
        count=1,
    )
    # The condition differs from the local hint: the card may only prompt re-verification.
    assert attempt_card("config", HEX, action="unit", prior="b" * 64) == card("unknown", comparison="different")
    upstream(lambda action, prior: review("passed", comparison="same"), count=1)
    assert attempt_card("config", HEX, action="unit", prior=HEX)["comparison"] == "same"
    # Incoherent upstream output (claims "same" for a different prior) is never surfaced.
    upstream(lambda action, prior: review("passed", comparison="same"), count=1)
    assert attempt_card("config", HEX, action="unit", prior="b" * 64) == dict(state="unavailable")


def test_attempt_card_malformed(upstream):
    for bad in (None, 1, {}, "x"):
        upstream(bad)
        assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")
    upstream(review("failed", advice="review_result"), count=1)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")
    upstream(review("failed", comparison="same"), count=1)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")
    upstream(review("failed", comparison="different"), count=1)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")
    upstream(review("failed", condition="short"), count=1)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")


def test_attempt_card_error(upstream):
    upstream(None, fail=True, count=1)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")


@pytest.mark.parametrize(
    "pin,action,prior",
    [
        (None, "unit", None),
        ("z" * 64, "unit", None),
        (HEX, None, None),
        (HEX, "", None),
        (HEX, "unit", "b" * 63),
        (HEX, "unit", 7),
    ],
)
def test_attempt_card_input_rejected(upstream, pin, action, prior):
    calls = upstream(review("failed"), count=1)
    assert attempt_card("config", pin, action=action, prior=prior) == dict(state="unavailable")
    assert calls == []


def test_attempt_card_absent_upstream(monkeypatch):
    monkeypatch.delattr(experience, "attempt_review", raising=False)
    assert attempt_card("config", HEX, action="unit") == dict(state="unavailable")


def replacement(old):
    return dict(
        event="case-fix",
        action="unit",
        problem="Checkout tax mismatch",
        cause="stale cache",
        condition="local checkout",
        solution="clear the checkout session",
        replaces_id=old["id"],
        replaces_sha256=old["sha256"],
    )


def test_correction_card_requires_matching_preview(setup, monkeypatch):
    args, data, _, count, _, _ = setup
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    calls = []
    original = experience.preview

    def spy(*a, **kw):
        calls.append(kw)
        return original(*a, **kw)

    monkeypatch.setattr(experience, "preview", spy)
    card = correction_card(*args, fields=fields)
    assert card == dict(state="review_required", authority="operator_report", next_action="review_replacement")
    assert calls == [fields] and count() == (1, 1, 1)
    assert not {"claim", "previous_claim", "token", "proof"} & set(card)


def test_correction_card_denied(setup, monkeypatch):
    args, data, _, count, _, tokens = setup
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    original = experience.preview
    calls = []

    def denied(*a, **kw):
        calls.append(kw)
        raise ValueError("EXPERIENCE_UNAVAILABLE")

    monkeypatch.setattr(experience, "preview", denied)
    assert correction_card(*args, fields=fields) == dict(state="suggest_only")
    assert calls == [fields] and count() == (1, 1, 1)
    # Wrong identity is denied by the real preview, never by the card's own logic.
    monkeypatch.setattr(experience, "preview", original)
    other = (*args[:3], tokens["other"])
    assert correction_card(*other, fields=fields) == dict(state="suggest_only")
    assert count() == (1, 1, 1)


def test_correction_card_stale_and_malformed(setup, monkeypatch):
    args, data, check, count, root, _ = setup
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    # Stale: a newer trial row (still pending) supersedes the passed attempt the card relied on.
    check("third", None)
    assert correction_card(*args, fields=fields) == dict(state="suggest_only")
    # Denied: a well-formed digest that does not match the old claim is rejected by the real preview.
    assert correction_card(*args, fields=dict(fields, replaces_sha256="0" * 64)) == dict(state="suggest_only")
    monkeypatch.setattr(experience, "preview", lambda *a, **kw: dict(fields))
    assert correction_card(*args, fields=fields) == dict(state="suggest_only")
    assert count() == (1, 1, 1)


def test_correction_card_malformed(setup, monkeypatch):
    args, data, _, count, _, _ = setup
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    calls = []
    monkeypatch.setattr(experience, "preview", lambda *a, **kw: calls.append(kw))
    # Malformed input is refused before any preview: unavailable, never suggest_only.
    for bad in (None, [], "x", 7, dict(fields, solution=" "), dict(fields, replaces_sha256="0" * 63)):
        assert correction_card(*args, fields=bad) == dict(state="unavailable")
    missing = {k: v for k, v in fields.items() if k != "cause"}
    assert correction_card(*args, fields=missing) == dict(state="unavailable")
    extra = dict(fields, root_cause="cache")
    assert correction_card(*args, fields=extra) == dict(state="unavailable")
    not_str = dict(fields, cause=5)
    assert correction_card(*args, fields=not_str) == dict(state="unavailable")
    not_str_key = {**fields, 7: "unit"}
    assert correction_card(*args, fields=not_str_key) == dict(state="unavailable")
    for bad in ((b"c", HEX, None, None), (args[0], None, *args[2:]), (args[0], "z" * 64, *args[2:])):
        assert correction_card(*bad, fields=fields) == dict(state="unavailable")
    assert calls == [] and count() == (1, 1, 1)


def test_correction_card_absent_upstream(monkeypatch):
    # Well-formed fields, but the verified workflow itself is missing: suggest_only.
    fields = dict(
        event="case-fix",
        action="unit",
        problem="Checkout tax mismatch",
        cause="stale cache",
        condition="local checkout",
        solution="clear the checkout session",
        replaces_id="m" * 32,
        replaces_sha256=HEX,
    )
    monkeypatch.delattr(experience, "preview", raising=False)
    assert correction_card("c", HEX, None, None, fields=fields) == dict(state="suggest_only")


def test_attempt_card_actual_setup_path(setup, upstream):
    # The real session path is a PosixPath, not type(config) is Path.
    args = setup[0]
    calls = upstream(review("failed"), count=1)
    assert type(args[0]).__name__ == "PosixPath"
    assert attempt_card(args[0], args[1], action="unit") == card("failed")
    assert calls == [(args[0], args[1], "unit", None)] and type(calls[0][0]) is type(args[0])
    # A plain string config is still accepted; a Path subclass that is not a Path is not.
    upstream(review("passed"), count=2)
    assert attempt_card(str(args[0]), args[1], action="unit")["state"] == "passed"
    assert attempt_card(b"c", args[1], action="unit") == dict(state="unavailable")
    assert len(calls) == 2


def test_correction_card_reversed_fields(setup, monkeypatch):
    args, data, _, count, _, _ = setup
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    reversed_fields = dict(reversed(list(fields.items())))
    assert list(reversed_fields) != list(fields)
    calls = []
    original = experience.preview

    def spy(*a, **kw):
        calls.append(kw)
        return original(*a, **kw)

    monkeypatch.setattr(experience, "preview", spy)
    result = correction_card(*args, fields=reversed_fields)
    assert result == dict(state="review_required", authority="operator_report", next_action="review_replacement")
    assert set(result) == {"state", "authority", "next_action"}
    assert len(calls) == 1 and calls[0] == fields
    assert count() == (1, 1, 1)


# JOIN-36: the real attempt_review (CASE-TRIAL-36) behind the real cards (UX-CASE-36)
# on the actual project setup. No mock, no stub: every card reads the live store.


def test_join36_current(setup):
    import time

    from strata_memory.application.host_grant import revoke_session

    args, data, check, count, _, tokens = setup
    config, pin = args[:2]
    suggest_only = dict(state="suggest_only")
    review_required = dict(state="review_required", authority="operator_report", next_action="review_replacement")

    # The setup's initial trial passed; the first card must reflect that current evidence.
    card = attempt_card(config, pin, action="unit")
    assert card["state"] == "passed"
    assert set(card) == {"state", "condition", "comparison", "advice", "reason"}
    condition = card["condition"]
    assert card == dict(
        state="passed", condition=condition, comparison="uncompared", advice="review_result", reason="test_passed"
    )
    assert len(condition) == 64 and int(condition, 16) >= 0

    # A failed latest trial in the same condition discourages a repeat; the condition did not move.
    check("join36-failed", 1)
    failed = attempt_card(config, pin, action="unit", prior=condition)
    assert failed == dict(
        state="failed", condition=condition, comparison="same", advice="avoid_repeat", reason="test_failed"
    )
    assert count() == (0, 0, 0)

    # Latest start wins: a newer passing trial supersedes the failure.
    check("join36-passed", 0)
    passed = attempt_card(config, pin, action="unit", prior=condition)
    assert passed == dict(
        state="passed", condition=condition, comparison="same", advice="review_result", reason="test_passed"
    )

    # Existing verified workflow: save the episode that the replacement will supersede.
    old = save(args, preview(*args, **data))
    fields = replacement(old)
    assert count() == (1, 1, 1)

    # Authorized, current preview accepted every field: the card only points at review.
    fix = correction_card(*args, fields=fields)
    assert fix == review_required and set(fix) == {"state", "authority", "next_action"}
    assert count() == (1, 1, 1)

    # Missing authority: a credential without the required operations, and another identity.
    limited = args[2].registry.issue_credential(
        "project", allowed_ops=["remember", "get"], expires_at=time.time() + 600
    )
    assert correction_card(*args[:3], limited, fields=fields) == suggest_only
    assert correction_card(*args[:3], tokens["other"], fields=fields) == suggest_only
    assert count() == (1, 1, 1)

    # Cards carry no claim, token, digest or write ability; nothing was written by any card.
    for shown in (card, failed, passed, fix):
        assert not {"claim", "previous_claim", "token", "proof", "sha256", "replaces_id"} & set(shown)
    assert all(tokens[k] not in str((card, failed, passed, fix)) for k in tokens)

    # Explicit reviewed correction through the existing helper and save; old ID archived.
    new = save(args, correction(args, data, old))
    assert count() == (2, 2, 2)
    svc, token = args[2:]
    detail = svc.get(token, dict(memory_id=old["id"]))
    assert detail["status"] == "archived" and detail["superseded_by"] == new["id"]
    assert svc.get(token, dict(memory_id=new["id"]))["supersedes_id"] == old["id"]

    # Stale target (already replaced) and wrong digest cannot produce an actionable correction.
    assert correction_card(*args, fields=fields) == suggest_only
    current = replacement(new)
    assert correction_card(*args, fields=dict(current, replaces_sha256="0" * 64)) == suggest_only
    assert count() == (2, 2, 2)

    # A pending latest trial means wait; the card suggests only, never review.
    check("join36-pending", None)
    waiting = attempt_card(config, pin, action="unit", prior=condition)
    assert waiting == dict(
        state="pending", condition=condition, comparison="same", advice="wait", reason="awaiting_result"
    )
    assert correction_card(*args, fields=current) == suggest_only
    assert count() == (2, 2, 2)

    # Revoked grant: no current evidence, and no correction can be proposed.
    revoke_session(config.parent, pin)
    assert attempt_card(config, pin, action="unit") == dict(state="unavailable")
    assert correction_card(*args, fields=current) == suggest_only
    assert count() == (2, 2, 2)
