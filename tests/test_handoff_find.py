import io
import json

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run


@pytest.fixture
def find(args, intake, monkeypatch):
    opts, _, writer, _, _, _ = intake

    def search(query=b"API port", project="demo", token=writer):
        monkeypatch.setattr(handoff.sys, "stdin", io.TextIOWrapper(io.BytesIO(query)))
        return run("find", "--repo", args[2], "--project", project, "--registry", opts[1], "--token-file", str(token))

    return search


def test_cross_task(find, args, intake, monkeypatch):
    opts, _, writer, reader, _, claim = intake
    response = find()
    assert response["authority"] == "reference_only"
    (item,) = response["candidates"]
    assert item["text"] == claim and "endpoint=" + item["handoff_reference"] == opts[-1]
    for secret in (writer, reader):
        assert secret.read_text() not in json.dumps(response)
    args[args.index("--next") + 1] = "repair_api"
    args[args.index("--task") + 1] = "new_task"
    session = run(*args, *opts[:4], "--reference", "recalled=" + item["handoff_reference"])["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    view = run("inspect", "--host", "codex", "--session", session, "--o200k-file", str(reader), "--total", "32000")
    assert view["packet"]["blocks"]["background"]["items"][0]["text"] == claim


def test_no_match_and_deleted(find, intake):
    _, service, writer, _, mid, _ = intake
    assert not find(b"zebra")["candidates"]
    assert find(b"API\n")["candidates"]
    service.forget(writer.read_text(), {"memory_id": mid})
    assert not find()["candidates"]


def test_wrong_role_or_scope(find, intake):
    with pytest.raises(ValueError):
        find(token=intake[3])
    with pytest.raises(ValueError):
        find(project="other")


@pytest.mark.parametrize("query", [b"", b"\xff", b"api\nport", b"word" * 1000, b"    "])
def test_invalid(find, query):
    with pytest.raises(ValueError):
        find(query)


@pytest.mark.parametrize("mode", ["revoke", "delete", "replace_token"])
def test_loss_during_scoring(find, intake, monkeypatch, mode):
    from strata_memory.ops import handoff_find

    _, service, writer, reader, mid, _ = intake
    score = handoff_find.lexical_scores

    def change(*a, **kw):
        if mode == "revoke":
            service.registry.revoke(writer.read_text())
        elif mode == "delete":
            service.forget(writer.read_text(), {"memory_id": mid})
        else:
            writer.write_text(reader.read_text())
        return score(*a, **kw)

    monkeypatch.setattr(handoff_find, "lexical_scores", change)
    with pytest.raises(ValueError):
        find()


def test_chinese_truncation_read_only(find, intake):
    import asyncio
    import sqlite3
    from contextlib import closing

    _, service, writer, *_ = intake
    token = writer.read_text()
    for i, word in enumerate(["蓝色", "图纸", "授权", "消息", "状态"]):
        claim = f"恢复检查点需先保存{word}。"
        asyncio.run(
            service.remember(
                token,
                dict(
                    idempotency_key=f"check-{i}", fact_claim=claim, memory_type="episodic_event", confidence_score=0.96
                ),
            )
        )
    _, store, _ = service._context(token, "get")
    with closing(sqlite3.connect(store.db_path)) as db:
        before = list(db.iterdump())
        result = find("检查点".encode())
        assert result["truncated"] and len(result["candidates"]) == 3
        assert all("检查点" in c["text"] for c in result["candidates"])
        assert find("检查点".encode()) == result
        assert list(db.iterdump()) == before


@pytest.fixture
def scoped(args, intake, monkeypatch):
    opts, _, writer, *_ = intake

    def search(required, *flags, token=writer):
        raw = json.dumps(dict(query="使用靛蓝色部署配置的网关监听哪个端口？", required=required)).encode()
        monkeypatch.setattr(handoff.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
        return run(
            "find",
            "--repo",
            args[2],
            "--project",
            "demo",
            "--registry",
            opts[1],
            "--token-file",
            str(token),
            "--reference-search",
            *flags,
        )

    return search


def test_identifier_lookup(scoped, intake):
    opts, service, writer, reader, mid, claim = intake
    result = scoped(["API"])
    assert result["authority"] == "reference_only"
    (item,) = result["candidates"]
    assert item["text"] == claim and opts[-1].endswith(item["handoff_reference"])
    assert item["fusion"]["review_flags"] == ["numerical_change"]
    for labels in (["api"], ["API", "missing"], ["API", "proj"]):
        assert not scoped(labels)["candidates"]
    with pytest.raises(ValueError):
        scoped(["API"], token=reader)
    service.forget(writer.read_text(), {"memory_id": mid})
    assert not scoped(["API"])["candidates"]


@pytest.mark.parametrize("required", [[], "API", ["a"], ["API"] * 2, ["a.+"], [1], ["abc"] * 5])
def test_identifier_invalid(scoped, required):
    with pytest.raises(ValueError):
        scoped(required)


def test_reference_embedding(scoped, intake, monkeypatch):
    from strata_memory.algorithms import case_fusion

    flags = ["--model-dir", "/no-weights", "--minimum", "0.8"]
    assert scoped(["API"], *flags)["fusion"]["provider"] == "unavailable"
    for forbidden in (["--cases"], ["--hybrid"], ["--evidence", "other"], ["--minimum", "0.5"]):
        with pytest.raises(ValueError):
            scoped(["API"], *forbidden)

    def revoke(path, query, docs):
        assert docs == {intake[4]: intake[5]}
        intake[1].registry.revoke(intake[2].read_text())
        return "fake", {k: 0.95 for k in docs}

    monkeypatch.setattr(case_fusion, "encode", revoke)
    with pytest.raises(ValueError):
        scoped([], *flags)


def test_review_reference_differences(scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    asyncio.run(
        service.remember(
            writer.read_text(),
            dict(
                idempotency_key="alt",
                fact_claim="The project API listens on port 8050.",
                memory_type="episodic_event",
                confidence_score=0.96,
            ),
        )
    )
    panel = scoped(["API"])["review"]
    assert panel["state"] == "check_differences" and panel["auto_select"] is False
    assert panel["rows"][0] == dict(index=0, compare_with=[1], warnings=["number"])
    assert "8050" not in json.dumps(panel)


def test_review_actions_reference_search(scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    asyncio.run(
        service.remember(
            writer.read_text(),
            dict(
                idempotency_key="alt",
                fact_claim="The project API listens on port 8050.",
                memory_type="episodic_event",
                confidence_score=0.96,
            ),
        )
    )
    result = scoped(["API"])
    # Sibling of the panel: a zero-based pair-by-pair checklist, no text inside.
    assert result["review_actions"] == [dict(left=0, right=1, checks=["verify_values"])]
    assert list(result["review_actions"][0]) == ["left", "right", "checks"]
    # the checklist shares the panel's visible slice and truncation flag
    assert result["review"] == {
        "state": "check_differences",
        "truncated": result["truncated"],
        "auto_select": False,
        "rows": [
            dict(index=0, compare_with=[1], warnings=["number"]),
            dict(index=1, compare_with=[0], warnings=["number"]),
        ],
    }
    dumped = json.dumps(result["review_actions"])
    assert "8050" not in dumped and "9017" not in dumped and "port" not in dumped
    # The checklist never leaks into candidate metadata or grants authority.
    assert result["authority"] == "reference_only"
    for item in result["candidates"]:
        assert "review_actions" not in item and "checks" not in item
        assert not {"left", "right"} & item.keys()


def test_review_actions_prioritized_and_truncated(scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    for i, (word, retries) in enumerate(zip(["蓝色", "图纸", "授权", "消息"], [3, 5, 7, 9])):
        asyncio.run(
            service.remember(
                writer.read_text(),
                dict(
                    idempotency_key=f"check-{i}",
                    fact_claim=f"API 检查点 {word} 重试 {retries} 次。",
                    memory_type="episodic_event",
                    confidence_score=0.96,
                ),
            )
        )
    result = scoped(["API"])
    assert result["truncated"] is True and len(result["candidates"]) == 3
    assert result["review"]["truncated"] is True
    # Every visible pair differs in number only; three pairs, all tied, so
    # the checklist follows (left, right) order and covers the visible slice.
    actions = result["review_actions"]
    assert [(a["left"], a["right"]) for a in actions] == [(0, 1), (0, 2), (1, 2)]
    assert all(a["checks"] == ["verify_values"] for a in actions)
    assert all(0 <= a["left"] < a["right"] < len(result["candidates"]) for a in actions)


def test_review_actions_only_on_reference_search(find, scoped, intake):
    # Non-reference find keeps its previous response: no panel, no checklist, no guidance.
    for query in (b"API port", b"zebra"):
        response = find(query)
        assert "review" not in response and "review_actions" not in response
        assert "review_guidance" not in response
    # Reference search always carries the checklist, empty when nothing is flagged.
    assert scoped(["API"])["review_actions"] == []
    empty = scoped(["missing"])
    assert not empty["candidates"] and empty["review_actions"] == [] and empty["review"]["state"] == "empty"


# Flag -> guidance step, mirroring the fixed sequence the CLI must expose.
_GUIDANCE_BY_CHECK = {
    "verify_polarity": "check_permission_wording",
    "verify_units": "check_measurement_units",
    "verify_values": "check_numeric_values",
}


def test_review_guidance_reference_search(find, scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    # "never" is a negation the shipped detector recognises without any
    # contraction support; the intake report stays affirmative. Same number in
    # both, so the pair differs in negation only.
    alt = "API clients never retry on port 9017."
    asyncio.run(
        service.remember(
            writer.read_text(),
            dict(
                idempotency_key="neg",
                fact_claim=alt,
                memory_type="episodic_event",
                confidence_score=0.96,
            ),
        )
    )
    result = scoped(["API"])
    assert result["authority"] == "reference_only"
    # Sibling of the panel and checklist, built from the same visible slice.
    guidance = result["review_guidance"]
    assert list(result).count("review_guidance") == 1
    assert {"review", "review_actions", "review_guidance", "candidates", "truncated"} <= result.keys()
    assert result["review_actions"] == [dict(left=0, right=1, checks=["verify_polarity"])]
    # refine_search leads exactly when the shared truncation flag is set.
    assert (guidance[0] == "refine_search") is result["truncated"]
    assert result["review"]["truncated"] is result["truncated"]
    # Flag-driven steps come from the same pairs as the checklist, then inspect.
    from_flags = [_GUIDANCE_BY_CHECK[c] for a in result["review_actions"] for c in a["checks"]]
    assert from_flags == ["check_permission_wording"]
    assert guidance == [
        *(["refine_search"] if result["truncated"] else []),
        "check_permission_wording",
        "inspect_original_sources",
    ]
    # Codes only: no report text, numbers or identifiers travel in the guidance.
    dumped = json.dumps(guidance)
    for leak in ("never", "retry", "9017", "API", "port", "clients"):
        assert leak not in dumped
    assert len(guidance) == len(set(guidance)) and all(isinstance(s, str) for s in guidance)
    # It never leaks into candidate metadata or changes the panel/checklist.
    for item in result["candidates"]:
        assert "review_guidance" not in item
        assert not {"refine_search", "inspect_original_sources"} & item.keys()
    assert "refine_search" not in json.dumps(result["review"]) + json.dumps(result["review_actions"])
    assert result["review"]["auto_select"] is False
    # Read-only and deterministic: the same search yields the same guidance.
    assert scoped(["API"])["review_guidance"] == guidance


def test_review_guidance_empty_single_and_multi_flag(find, scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    # Empty visible slice: only refine_search, never inspect_original_sources.
    empty = scoped(["missing"])
    assert empty["review_guidance"] == ["refine_search"]
    # Single visible candidate, no flagged pair: refine_search iff truncated,
    # then inspect_original_sources.
    single = scoped(["API"])
    assert single["review_guidance"] == [
        *(["refine_search"] if single["truncated"] else []),
        "inspect_original_sources",
    ]
    # Numbers and units differ across the slice: numeric and unit steps appear
    # once each in fixed order, regardless of how many pairs raise them.
    for i, (port, unit) in enumerate([(8050, "ms"), (8060, "s")]):
        asyncio.run(
            service.remember(
                writer.read_text(),
                dict(
                    idempotency_key=f"unit-{i}",
                    fact_claim=f"API listens on port {port} with timeout 3 {unit}.",
                    memory_type="episodic_event",
                    confidence_score=0.96,
                ),
            )
        )
    multi = scoped(["API"])
    assert len(multi["candidates"]) == 3 and multi["review_actions"]
    expected = {*(check for a in multi["review_actions"] for check in a["checks"])}
    assert {"verify_values", "verify_units"} <= expected
    assert multi["review_guidance"] == [
        *(["refine_search"] if multi["truncated"] else []),
        "check_measurement_units",
        "check_numeric_values",
        "inspect_original_sources",
    ]
    # Normal find still carries none of the review siblings.
    for query in (b"API port", b"zebra", b"timeout"):
        response = find(query)
        assert not {"review", "review_actions", "review_guidance"} & response.keys()


def test_review_actions_moved_unit_live(scoped, intake):
    import asyncio

    _, service, writer, *_ = intake
    # Both reports carry the same numbers (1, 2) and the same single recognized
    # unit (ms); only its attachment to a numeric position moves. The ordered
    # recognized-unit comparison saw ["ms"] == ["ms"] and flagged nothing, so a
    # verify_units check here can only come from the per-position comparison.
    moved = (
        "API retry policy a 1 ms b 2 before escalation.",
        "API retry policy a 1 b 2 ms before escalation.",
    )
    for i, claim in enumerate(moved):
        asyncio.run(
            service.remember(
                writer.read_text(),
                dict(
                    idempotency_key=f"moved-{i}",
                    fact_claim=claim,
                    memory_type="episodic_event",
                    confidence_score=0.96,
                ),
            )
        )
    result = scoped(["API"])
    assert result["authority"] == "reference_only"
    # The long Chinese query always truncates; the checklist must share the flag.
    assert result["review_actions"] and result["review"]["truncated"] is result["truncated"]
    texts = [item["text"] for item in result["candidates"]]
    assert len(texts) == 3 and all(claim in texts for claim in moved)
    # Candidate order follows MMR, so locate the moved pair by its texts.
    left, right = sorted((texts.index(moved[0]), texts.index(moved[1])))
    other = next(k for k in range(3) if k not in (left, right))
    touching = sorted(tuple(sorted((other, k))) for k in (left, right))
    # The intake report (port 9017, no unit) differs in number and unit from
    # both, so those pairs rank first; the moved-unit pair carries only verify_units.
    assert result["review_actions"] == [
        *(dict(left=i, right=j, checks=["verify_values", "verify_units"]) for i, j in touching),
        dict(left=left, right=right, checks=["verify_units"]),
    ]
    # The panel aggregates per candidate, so every row merges the intake pair's
    # number flag with the unit flag; only the pair-level checklist above
    # isolates the moved-unit pair as verify_units alone.
    assert [row["warnings"] for row in result["review"]["rows"]] == [["number", "unit"]] * 3
    # The checklist stays a sibling of the panel: no text and no leak into the
    # actionable candidate metadata (handoff_reference, fusion, match).
    assert "ms" not in json.dumps(result["review_actions"])
    dumped = json.dumps(result["candidates"])
    for leak in ("review_actions", "verify_units", "verify_values", '"checks"', '"left"', '"right"'):
        assert leak not in dumped
    for item in result["candidates"]:
        assert "review_actions" not in item and not {"checks", "left", "right"} & item.keys()
        assert item["handoff_reference"] and isinstance(item["fusion"], dict)


# JOIN-03: FUSE-POLARITY-03 (contraction negation) meets UX-VERIFY-03
# (verify_polarity -> check_permission_wording) on the live scoped CLI. Every
# report below shares the intake's single number (9017) and carries no
# recognized unit, so negation is the only flag the detector may raise.
# ensure_ascii=False so the typographic apostrophe and Chinese negations are
# compared as real characters rather than passing vacuously as \u escapes.
_JOIN_LEAKS = (
    "don't",
    "don’t",
    "doesn’t",
    "retry",
    "clients",
    "gateway",
    "9017",
    "listens",
    "不得",
    "请勿",
    "严禁",
    "无需",
    "重试",
    "客户端",
)


def _assert_join_codes_only(result):
    for key in ("review", "review_actions", "review_guidance"):
        dumped = json.dumps(result[key], ensure_ascii=False)
        for leak in _JOIN_LEAKS:
            assert leak not in dumped, (key, leak)
    for item in result["candidates"]:
        assert not {"review_actions", "review_guidance", "checks", "left", "right"} & item.keys()
        assert "verify_polarity" not in json.dumps(item)
        assert "check_permission_wording" not in json.dumps(item)
    assert result["authority"] == "reference_only"
    assert result["review"]["auto_select"] is False
    assert result["review"]["truncated"] is result["truncated"]


@pytest.mark.parametrize(
    "negated",
    [
        pytest.param("API clients don't retry on port 9017.", id="straight"),
        pytest.param("API clients don’t retry on port 9017.", id="typographic"),
        pytest.param("API 客户端不得重试端口 9017。", id="chinese"),
    ],
)
def test_join_contraction_polarity_live(find, scoped, intake, negated):
    import asyncio

    _, service, writer, _, _, claim = intake
    asyncio.run(
        service.remember(
            writer.read_text(),
            dict(
                idempotency_key="join-neg",
                fact_claim=negated,
                memory_type="episodic_event",
                confidence_score=0.96,
            ),
        )
    )
    result = scoped(["API"])
    # Candidate order follows MMR, so locate the pair by its texts.
    texts = [item["text"] for item in result["candidates"]]
    assert len(texts) == 2 and sorted(texts) == sorted([claim, negated])
    left, right = sorted((texts.index(claim), texts.index(negated)))
    # The detector flags the contraction on the real CLI and nothing else.
    assert result["review_actions"] == [dict(left=left, right=right, checks=["verify_polarity"])]
    assert result["review"]["state"] == "check_differences"
    assert [row["warnings"] for row in result["review"]["rows"]] == [["negation"]] * 2
    # verify_polarity maps to exactly one guidance step in its fixed position.
    guidance = result["review_guidance"]
    assert [_GUIDANCE_BY_CHECK[c] for a in result["review_actions"] for c in a["checks"]] == [
        "check_permission_wording"
    ]
    assert guidance == [
        *(["refine_search"] if result["truncated"] else []),
        "check_permission_wording",
        "inspect_original_sources",
    ]
    assert not {"check_measurement_units", "check_numeric_values"} & set(guidance)
    _assert_join_codes_only(result)
    # Read-only and deterministic: a repeated search yields the same siblings.
    again = scoped(["API"])
    assert again["review_actions"] == result["review_actions"]
    assert again["review_guidance"] == guidance
    # Plain find never exposes any review sibling for the same reports.
    plain = find(b"API port")
    assert plain["candidates"] and not {"review", "review_actions", "review_guidance"} & plain.keys()


@pytest.mark.parametrize(
    "first,second,unflagged",
    [
        pytest.param(
            "API clients retry on port 9017.",
            "API clients don’t retry on port 9017.",
            ("The project API listens on port 9017.", "API clients retry on port 9017."),
            id="opposite-polarity",
        ),
        pytest.param(
            "API clients don't retry on port 9017.",
            "API gateway doesn’t retry on port 9017.",
            ("API clients don't retry on port 9017.", "API gateway doesn’t retry on port 9017."),
            id="same-polarity",
        ),
    ],
)
def test_join_contraction_pair_among_three(find, scoped, intake, first, second, unflagged):
    import asyncio

    _, service, writer, _, _, claim = intake
    for i, text in enumerate((first, second)):
        asyncio.run(
            service.remember(
                writer.read_text(),
                dict(
                    idempotency_key=f"join-pair-{i}",
                    fact_claim=text,
                    memory_type="episodic_event",
                    confidence_score=0.96,
                ),
            )
        )
    result = scoped(["API"])
    texts = [item["text"] for item in result["candidates"]]
    assert len(texts) == 3 and set(texts) == {claim, first, second}
    # Exactly the pairs that disagree in polarity are flagged; the pair that
    # shares polarity (whichever it is) is omitted from the checklist.
    actions = result["review_actions"]
    assert all(a["checks"] == ["verify_polarity"] for a in actions)
    flagged = {tuple(sorted((a["left"], a["right"]))) for a in actions}
    every = {(i, j) for i in range(3) for j in range(i + 1, 3)}
    quiet = tuple(sorted((texts.index(unflagged[0]), texts.index(unflagged[1]))))
    assert flagged == every - {quiet}
    assert [row["warnings"] for row in result["review"]["rows"]] == [["negation"]] * 3
    # One negation step regardless of how many pairs raise it.
    assert result["review_guidance"] == [
        *(["refine_search"] if result["truncated"] else []),
        "check_permission_wording",
        "inspect_original_sources",
    ]
    _assert_join_codes_only(result)
    assert scoped(["API"])["review_guidance"] == result["review_guidance"]


@pytest.mark.parametrize("which", ["registry", "credential"])
def test_identical_swap_after_authorize_rejected(find, intake, monkeypatch, which):
    import os

    from strata_memory.ops import handoff_find

    _, service, writer, *_ = intake
    target = service.registry.path if which == "registry" else writer

    def swap(path):
        # Same bytes, new inode: only the pinned identity can tell them apart.
        copy = path.with_name(path.name + ".copy")
        copy.write_bytes(path.read_bytes())
        copy.chmod(path.stat().st_mode & 0o777)
        os.replace(copy, path)

    class Swapped(handoff_find.ProjectAccessRegistry):
        def authorize(self, token, operation):
            binding = super().authorize(token, operation)
            swap(target)
            return binding

    # Only the first authorize in discover is hooked; _project_read opens the
    # real class itself, so the swap lands exactly before the first snapshot.
    monkeypatch.setattr(handoff_find, "ProjectAccessRegistry", Swapped)
    with pytest.raises(ValueError, match="LOOKUP_UNAVAILABLE"):
        find()


def test_identical_copy_before_lookup_is_stable(find, intake):
    import os

    _, service, writer, *_ = intake
    # Inodes already in place when discover starts are the ones pinned. A lookup
    # over them must succeed and repeat identically; only a swap during the
    # lookup is refused.
    for path in (service.registry.path, writer):
        copy = path.with_name(path.name + ".copy")
        copy.write_bytes(path.read_bytes())
        copy.chmod(path.stat().st_mode & 0o777)
        os.replace(copy, path)
    result = find()
    assert result["state"] == "review" and result["authority"] == "reference_only"
    assert [item["text"] for item in result["candidates"]] == [intake[5]]
    assert find() == result


def test_join42_policy(find, intake):
    # JOIN-42: CORE-POLICY-42 (central stored-policy validation) meets
    # UX-SCOPE-42 (pinned inputs) on the live find CLI. A JSON object stored as
    # the credential policy must fail closed in the lookup, not be read as an
    # operation array, while both input files keep the inodes pinned at entry.
    import hashlib
    import sqlite3
    from contextlib import closing

    _, service, writer, _, _, claim = intake
    # Real lookup first: the fixture text is found while the policy is valid.
    first = find()
    assert [item["text"] for item in first["candidates"]] == [claim]
    registry = service.registry.path
    inodes = (registry.stat().st_ino, writer.stat().st_ino)
    # Only the writer credential's stored policy changes, in place via sqlite3.
    # No file is replaced, so the registry and token inodes stay stable.
    digest = hashlib.sha256(writer.read_text().encode()).hexdigest()
    with closing(sqlite3.connect(registry)) as db:
        db.execute("UPDATE credentials SET allowed_ops=? WHERE token_hash=?", ('{"recall":false,"get":false}', digest))
        db.commit()
    assert (registry.stat().st_ino, writer.stat().st_ino) == inodes
    try:
        find()
    except ValueError:
        denied = True
    else:
        denied = False
    # The old lookup path returned candidates over this corrupt object policy.
    assert denied is True
