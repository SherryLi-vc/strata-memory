import io
import json
import sys
from types import SimpleNamespace

import pytest

from strata_memory.ops import handoff_find
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_lesson import FIELDS
from tests.test_handoff_lesson import lesson as lesson
from tests.test_handoff_replace import FIX
from tests.test_handoff_replace import entry as entry
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


@pytest.fixture
def cases(args, intake, monkeypatch):
    opts, _, writer, *_ = intake

    def query(problem=FIELDS["problem"], condition=FIELDS["condition"], raw=None):
        data = json.dumps(dict(problem=problem, condition=condition)).encode() if raw is None else raw
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
        return run(
            "find",
            "--cases",
            "--repo",
            args[2],
            "--project",
            "demo",
            "--registry",
            opts[1],
            "--token-file",
            str(writer),
        )

    return query


def test_case_reuse(cases, entry, intake, lesson):
    verify, old = entry
    result = cases()
    assert result["authority"] == "reference_only"
    (item,) = result["candidates"]
    assert item["match"] == "exact_problem" and item["handoff_reference"] == old["handoff_reference"]
    assert cases("API sample")["candidates"][0]["match"] == "related_problem"
    assert not cases("integer")["candidates"]
    assert not cases(condition="Local demo api")["candidates"]
    flags = ["--replace", old["handoff_reference"]]
    draft = lesson(verify, *flags, fields=FIX)
    new = lesson(verify, *flags, "--approve", draft["approval"], fields=FIX)
    assert not cases()["candidates"]
    assert cases(FIX["problem"], FIX["condition"])["candidates"][0]["handoff_reference"] == new["handoff_reference"]
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    assert not cases(FIX["problem"], FIX["condition"])["candidates"]


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"problem":"a","condition":"ok","condition":"x"}',
        b'{"problem":1,"condition":"a"}',
        b'{"problem":"abc","condition":""}',
        b'{"problem":"abc","condition":"x. Solution: y"}',
    ],
)
def test_input(cases, raw):
    with pytest.raises(ValueError):
        cases(raw=raw)


def test_loss(cases, entry, intake, monkeypatch):
    score = handoff_find.lexical_scores

    def lose(*a, **kw):
        intake[1].registry.revoke(intake[2].read_text())
        return score(*a, **kw)

    monkeypatch.setattr(handoff_find, "lexical_scores", lose)
    with pytest.raises(ValueError):
        cases()


def test_short_id_and_long_tail(cases, entry, lesson):
    verify, _ = entry
    short = dict(FIELDS, event="short", problem="X")
    draft = lesson(verify, fields=short)
    saved = lesson(verify, "--approve", draft["approval"], fields=short)
    (item,) = cases("X")["candidates"]
    assert item["match"] == "exact_problem" and item["handoff_reference"] == saved["handoff_reference"]


def test_strict_segments():
    assert handoff_find._problem("Problem: 问题. Cause: 原因. When: 本地. Solution: 修复", "本地") == "问题"
    assert not handoff_find._problem("Problem: 错误. Cause: x. When: y. When: z. Solution: a", "z")


def test_exact_in_large_pool(monkeypatch):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("create table memories(id, fact_claim, created_at, memory_type,tenant_id,user_id,binding)")
        db.execute("create table memory_annotations(memory_id, reason)")
        for i in range(130):
            problem = "slow api" if not i else "slow api " + str(i)
            db.execute(
                "insert into memories values (?,?,?,'episodic_event','t','u','b')",
                (str(i), f"Problem: {problem}. Cause: load. When: local. Solution: wait", i),
            )
            db.execute("insert into memory_annotations values (?, 'experience-v2:example')", (str(i),))
        monkeypatch.setattr(handoff_find.bg, "_VISIBLE", "tenant_id=? and user_id=? and ?=? and binding=?")
        monkeypatch.setattr(
            handoff_find.bg,
            "_eligible",
            lambda db, cfg, _: {
                mid: db.execute("select * from memories where id=?", (mid,)).fetchone() for mid in cfg["items"]
            },
        )
        monkeypatch.setattr(handoff_find, "marked", lambda r: True)
        found, truncated = handoff_find._pool(
            db, ("b", None, None, "t", "u"), ["slow", "api"], "token", "local", "slow api"
        )
        assert "0" in found and truncated and len(found) == 128


# UX-EPISODE-49 (SOLO): case details are projected from the SAME visible text the
# candidate carries, under the exact requested condition. New functions only.


def test_case_detail_projects_visible_text(cases, entry, intake):
    result = cases()
    assert result["authority"] == "reference_only" and result["state"] == "review"
    (item,) = result["candidates"]
    f = FIELDS
    assert item["case_detail"] == dict(
        problem=f["problem"],
        cause=f["cause"],
        condition=f["condition"],
        solution=f["solution"],
        authority="operator_report",
    )
    assert (
        item["text"]
        == f"Problem: {f['problem']}. Cause: {f['cause']}. When: {f['condition']}. Solution: {f['solution']}"
    )
    assert item["match"] == "exact_problem" and item["condition"] == f["condition"]
    assert item["next_step"] == "recheck_environment_and_outcome"
    assert set(item) == {
        "text",
        "kind",
        "recorded_at",
        "handoff_reference",
        "match",
        "condition",
        "lexical_score",
        "next_step",
        "case_detail",
    }
    assert set(item["case_detail"]) == {"problem", "cause", "condition", "solution", "authority"}
    related = cases("API sample")["candidates"][0]
    assert related["match"] == "related_problem" and related["case_detail"] == item["case_detail"]
    dumped = json.dumps(result)
    assert intake[2].read_text() not in dumped and "experience-v2" not in dumped and "context_tags" not in dumped


@pytest.mark.parametrize("condition", ["Local demo api", "Local", "Local demo APIx"])
def test_case_detail_requires_exact_condition(cases, entry, condition):
    assert not cases(condition=condition)["candidates"]


def test_case_detail_rejects_unstripped_condition(cases, entry):
    # Fail closed at input; never widened to a stripped or partial match.
    with pytest.raises(ValueError):
        cases(condition="Local demo API ")


def test_case_detail_follows_replacement(cases, entry, lesson, intake):
    verify, old = entry
    assert cases()["candidates"][0]["case_detail"]["problem"] == FIELDS["problem"]
    flags = ["--replace", old["handoff_reference"]]
    draft = lesson(verify, *flags, fields=FIX)
    new = lesson(verify, *flags, "--approve", draft["approval"], fields=FIX)
    assert not cases()["candidates"]
    (item,) = cases(FIX["problem"], FIX["condition"])["candidates"]
    assert item["handoff_reference"] == new["handoff_reference"]
    assert item["case_detail"] == dict(
        problem=FIX["problem"],
        cause=FIX["cause"],
        condition=FIX["condition"],
        solution=FIX["solution"],
        authority="operator_report",
    )
    assert old["id"] not in json.dumps(item) and FIELDS["solution"] not in json.dumps(item["case_detail"])
    # A deleted dependency removes the whole delivery; no detail survives it.
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    assert not cases(FIX["problem"], FIX["condition"])["candidates"]


def test_case_detail_not_delivered_after_revocation(cases, entry, intake):
    assert cases()["candidates"][0]["case_detail"]["authority"] == "operator_report"
    intake[1].registry.revoke(intake[2].read_text())
    with pytest.raises(ValueError):
        cases()


def test_fields_strict_ordered_parser():
    fields = handoff_find._fields
    text = "Problem: 问题，含标点。. Cause: e.g. 空值（未设置）. When: 本地 #42（demo）. Solution: 返回 42；见注."
    assert fields(text) == ("问题，含标点。", "e.g. 空值（未设置）", "本地 #42（demo）", "返回 42；见注.")
    assert handoff_find._problem(text, "本地 #42（demo）") == "问题，含标点。"
    assert handoff_find._problem(text, "本地") is None
    for bad in (
        "Problem: a. When: b. Solution: c. Cause: d",  # misordered: the old loop accepted this for condition b
        "Problem: a. Solution: b. Cause: c. When: d",
        "Problem: a. Cause: b. When: c. When: c. Solution: d",
        "Problem: a. Cause: b. When: c. Solution: d. Solution: e",
        "Problem: a. Cause: b. When: c. Solution: wait. When: done",
        "Problem: a. Cause: b. Cause: b2. When: c. Solution: d",
        "Problem: a. Cause: b. When: c.",
        "Problem: . Cause: b. When: c. Solution: d",
        "Problem: a . Cause: b. When: c. Solution: d",
        "Problem: a. Cause: b. When: c. Solution: d\n",
        "problem: a. Cause: b. When: c. Solution: d",
        " Problem: a. Cause: b. When: c. Solution: d",
        "",
    ):
        assert fields(bad) is None, bad
        assert handoff_find._problem(bad, "b") is None, bad


def test_pool_never_returns_ambiguous_claims(monkeypatch):
    import sqlite3
    from contextlib import closing

    texts = {
        "ok": "Problem: slow api. Cause: load. When: local. Solution: wait",
        "misordered": "Problem: slow api. When: local. Solution: wait. Cause: load",
        "repeated": "Problem: slow api. Cause: load. When: local. When: local. Solution: wait",
        "embedded": "Problem: slow api. Cause: load. When: local. Solution: wait. When: done",
        "padded": "Problem: slow api. Cause: load. When: local . Solution: wait",
        "staging": "Problem: slow api. Cause: load. When: staging. Solution: wait",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("create table memories(id, fact_claim, created_at, memory_type,tenant_id,user_id,binding)")
        db.execute("create table memory_annotations(memory_id, reason)")
        for i, (mid, text) in enumerate(texts.items()):
            db.execute("insert into memories values (?,?,?,'episodic_event','t','u','b')", (mid, text, i))
            db.execute("insert into memory_annotations values (?, 'experience-v2:example')", (mid,))
        monkeypatch.setattr(handoff_find.bg, "_VISIBLE", "tenant_id=? and user_id=? and ?=? and binding=?")
        monkeypatch.setattr(
            handoff_find.bg,
            "_eligible",
            lambda db, cfg, _: {
                mid: db.execute("select * from memories where id=?", (mid,)).fetchone() for mid in cfg["items"]
            },
        )
        monkeypatch.setattr(handoff_find, "marked", lambda r: True)
        found, truncated = handoff_find._pool(
            db, ("b", None, None, "t", "u"), ["slow", "api"], "token", "local", "slow api"
        )
        assert set(found) == {"ok"} and not truncated


# JOIN-49: the real case lookup (UX-EPISODE-49) meets the real review gate
# (CORE-EPISODE-49) on the actual project setup. The strict projection and
# parser checks stay in the solo tests above; this joins producer and consumer.


def test_join49_case(cases, entry, lesson, intake):
    verify, old = entry
    flags = ["--replace", old["handoff_reference"]]
    # Positive real case: the delivered detail is projected from the stored report.
    (item,) = cases()["candidates"]
    assert item["handoff_reference"] == old["handoff_reference"]
    assert item["case_detail"] == dict(
        problem=FIELDS["problem"],
        cause=FIELDS["cause"],
        condition=FIELDS["condition"],
        solution=FIELDS["solution"],
        authority="operator_report",
    )
    # Control: the same lesson accepts every other field of the replacement (preview only).
    assert lesson(verify, *flags, fields=FIX)["state"] == "pending"
    # A solution embedding a reserved separator can never be split back losslessly by
    # case lookup, so the producer must deny it before approval or write. The old
    # producer permitted this unsearchable correction.
    ambiguous = dict(FIX, solution=FIX["solution"] + ". Cause: misleading")
    try:
        lesson(verify, *flags, fields=ambiguous)
    except ValueError:
        denied = True
    else:
        denied = False
    assert denied is True
    # No commit: the original report is still active and still the delivered case.
    assert intake[1].get(intake[2].read_text(), {"memory_id": old["id"]})["status"] == "active"
    (item,) = cases()["candidates"]
    assert item["handoff_reference"] == old["handoff_reference"]
    assert item["case_detail"]["solution"] == FIELDS["solution"] and "misleading" not in json.dumps(item)
