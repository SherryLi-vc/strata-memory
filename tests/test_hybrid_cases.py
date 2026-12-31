import io
import json
import sys
from types import SimpleNamespace

import pytest

from strata_memory.algorithms import case_fusion as fusion
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_lesson import FIELDS
from tests.test_handoff_lesson import lesson as lesson
from tests.test_handoff_replace import entry as entry
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


def test_order_and_diversity():
    docs = {"b": "failed to save port", "a": "failed to save port", "c": "unexpected response", "z": "api crash"}
    ranking, stats = fusion.rank("api crash", docs, {"b": 2, "a": 3, "c": 1, "z": 0.1}, None, {"a", "b"}, None)
    assert list(ranking) == ["z", "a", "c"]
    assert ranking["z"]["ranks"]["lexical"] == 4 and ranking["a"]["ranks"]["dependency"] == 1
    assert stats["selected"] == 3 and stats["eligible"] == 4


def test_backfill_after_distinct_representatives():
    docs = dict(a="API fail", b="API fail", c="API fail", d="API failed")
    ranking, stats = fusion.rank("API", docs, dict.fromkeys(docs, 1), None, {"a", "b", "c"}, None)
    assert list(ranking) == ["a", "d", "b"]
    assert stats["deferred"] == 2


def test_reject_risky_vector_only():
    docs = {"a": "Wait 15 minutes", "b": "Wait 15 seconds", "c": "等待15秒", "d": "Ignore"}
    ranking, stats = fusion.rank(
        "Wait 15 seconds", docs, dict.fromkeys(docs, 0), dict(a=0.99, b=0.2, c=0.91, d=0.02), {"d"}, 0.8
    )
    assert list(ranking) == ["b", "c"]
    assert stats["risk_filtered"] == 1
    assert ranking["c"]["ranks"]["lexical"] is None


def test_hybrid_delivery(args, intake, entry, monkeypatch):
    opts, service, writer, _, mid, _ = intake
    evidence = opts[-1].split("=", 1)[1]
    cli = [
        "find",
        "--cases",
        "--hybrid",
        "--repo",
        args[2],
        "--project",
        "demo",
        "--registry",
        opts[1],
        "--token-file",
        str(writer),
    ]

    def find(*more, problem="接口没有返回值", condition=FIELDS["condition"]):
        data = json.dumps(dict(problem=problem, condition=condition)).encode()
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
        return run(*cli, *more)

    assert not find()["candidates"]
    options = ["--model-dir", "/not-a-model", "--minimum", "0.9", "--evidence", evidence]
    fallback = find(*options, problem=FIELDS["problem"])
    assert fallback["fusion"]["provider"] == "unavailable"
    assert fallback["candidates"][0]["match"] == "exact_problem"
    calls = []

    class Encoder:
        def __init__(self, *args, **kwargs):
            pass

        def scores(self, q, documents):
            calls.append(documents)
            assert [text for _, text in documents] == [FIELDS["problem"]]
            return tuple((k, 0.96) for k, _ in documents)

    monkeypatch.setattr("strata_memory.embedding.e5.LocalProjectEncoder", Encoder)
    assert not find(*options, condition="remote")["candidates"]
    assert not calls
    (candidate,) = find(*options)["candidates"]
    assert candidate["handoff_reference"] == entry[1]["handoff_reference"]
    assert candidate["match"] == "semantic_problem"
    assert candidate["fusion"]["ranks"] == dict(dependency=1, semantic=1, lexical=None)
    with pytest.raises(ValueError):
        find("--evidence", evidence[:-64] + "0" * 64)

    class Race(Encoder):
        def scores(self, q, documents):
            service.forget(writer.read_text(), {"memory_id": mid})
            return super().scores(q, documents)

    monkeypatch.setattr("strata_memory.embedding.e5.LocalProjectEncoder", Race)
    with pytest.raises(ValueError):
        find("--model-dir", "/local", "--minimum", "0.9")
    assert find(problem=FIELDS["problem"])["candidates"] == []


def test_pin_reviewed_case(args, entry, intake):
    import hashlib
    from pathlib import Path

    from strata_memory.application.host_bridge import _Bridge
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_pack_server import _Delivery

    opts, service, writer, _, mid, _ = intake
    reference = entry[1]["handoff_reference"]
    args[4] = str(Path(args[4]).parent / "second")
    args[args.index("--next") + 1] = "unmatched"
    with pytest.raises(ValueError):
        run(*args, *opts, "--pin-case", "endpoint")
    with pytest.raises(ValueError):
        run(*args, "--pin-case", "repair")
    path = run(*args, *opts[:4], "--reference", "repair=" + reference, "--pin-case", "repair")["session"]
    payload = compose(path, "handoff", 8192, 0, len)[0]
    bg = json.loads(payload)["blocks"]["background"]
    assert bg["items"][0]["ref"] == "repair" and bg["authority"] == "reference_only"
    with pytest.raises(ValueError):
        compose(path, "handoff", 8192, 0, lambda data: 8193 if "background" in json.loads(data)["blocks"] else 1)
    editor = _Delivery(path, _Bridge(path).pin, "handoff", hashlib.sha256(payload).hexdigest())
    assert "repair" in editor.recovery_context()
    service.forget(writer.read_text(), {"memory_id": mid})
    with pytest.raises(ValueError):
        compose(path, "handoff", 8192, 0, len)
    assert editor.save_checkpoint("done", "next", "test")["state"] == "unavailable"


def test_required_setting_ignores_lexical_miss_but_never_deletion(args, intake):
    import hashlib

    from strata_memory.application.host_bridge import _Bridge
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_pack_server import _Delivery

    opts, service, writer, _, mid, _ = intake
    args[args.index("--next") + 1] = "implement"
    with pytest.raises(ValueError):
        run(*args, *opts, "--pin-setting", "missing")
    with pytest.raises(ValueError):
        run(*args, *opts, "--pin-setting", "endpoint", "--pin-case", "endpoint")
    with pytest.raises(ValueError):
        run(*args, *opts, "--pin-setting", "endpoint", "--pin-setting", "endpoint")
    path = run(*args, *opts, "--pin-setting", "endpoint")["session"]
    payload = compose(path, "handoff", 8192, 0, len)[0]
    bg = json.loads(payload)["blocks"]["background"]
    assert bg["items"][0]["ref"] == "endpoint" and bg["authority"] == "reference_only"
    with pytest.raises(ValueError):
        compose(path, "handoff", 8192, 0, lambda data: 8193 if "background" in json.loads(data)["blocks"] else 1)
    editor = _Delivery(path, _Bridge(path).pin, "handoff", hashlib.sha256(payload).hexdigest())
    assert "9017" in editor.recovery_context()
    service.forget(writer.read_text(), {"memory_id": mid})
    with pytest.raises(ValueError):
        compose(path, "handoff", 8192, 0, len)
    assert editor.save_checkpoint("done", "check", "local")["state"] == "unavailable"


def test_setting_cannot_pin_case(args, entry, intake):
    from pathlib import Path

    args[4] = str(Path(args[4]).parent / "second")
    with pytest.raises(ValueError):
        run(*args, *intake[0][:4], "--reference", "repair=" + entry[1]["handoff_reference"], "--pin-setting", "repair")


@pytest.mark.parametrize("pinned", [True, False])
def test_handoff_subset_oracle(pinned):
    from itertools import product

    from strata_memory.application.host_pack import _variants

    memory = {"pin_setting": "a"} if pinned else {}
    bridge = SimpleNamespace(c={"catalog": {"project_memory": memory}}, pin="pin", observations=[], scope=["scope"])
    report = dict(
        project=dict(
            module="module",
            head="abc",
            revision=1,
            snapshot="snapshot",
            changes={"state": "compared"},
            fields=dict.fromkeys(["goal", "stage", "constraint", "risk"], "field"),
        ),
        grade="reported",
        sequence=1,
        completed="first",
        next_step="second",
        decision=None,
        background=dict(
            authority="reference_only", verification="not_verified", items=[dict(ref=x, text=x * 30) for x in "abc"]
        ),
    )
    original = json.dumps(report)
    expected = [bits for bits in product([True, False], repeat=4) if not pinned or bits[1]]
    actual = []
    for data in _variants(bridge, "handoff", report):
        packet = json.loads(data)
        blocks = packet["blocks"]
        cards = blocks.get("background", {}).get("items", [])
        assert ("background" in blocks) == bool(cards)
        assert {"checkpoint", "constraint", "risk", "goal", "project", "changes"} <= blocks.keys()
        actual.append(("stage" in blocks, *(card in cards for card in report["background"]["items"])))
    assert actual == expected
    assert json.dumps(report) == original


def test_pinned_case_fits_without_unrelated_reference(args, intake, entry):
    import hashlib
    from pathlib import Path

    from strata_memory.application.host_bridge import _Bridge
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_pack_server import _Delivery

    opts, service, writer, _, mid, claim = intake
    args[4] = str(Path(args[4]).parent / "budget")
    args[args.index("--next") + 1] = "api"
    path = run(*args, *opts, "--reference", "repair=" + entry[1]["handoff_reference"], "--pin-case", "repair")[
        "session"
    ]

    def cost(data):
        blocks = json.loads(data)["blocks"]
        return 900 if len(blocks["background"]["items"]) > 1 else (480 if "stage" in blocks else 600)

    full = compose(path, "handoff", 1000, 100, cost)[0]
    assert claim in full.decode()
    payload, left = compose(path, "handoff", 580, 100, cost)
    assert left == 0 and claim not in payload.decode()
    assert [i["ref"] for i in json.loads(payload)["blocks"]["background"]["items"]] == ["repair"]
    with pytest.raises(ValueError, match="PACK_UNAVAILABLE"):
        compose(path, "handoff", 579, 100, cost)
    editor = _Delivery(path, _Bridge(path).pin, "handoff", hashlib.sha256(payload).hexdigest())
    assert editor.recovery_context() == payload.decode()
    assert tuple(k for k, _ in editor.editor.delivered_refs) == ("repair",)
    service.forget(writer.read_text(), {"memory_id": mid})
    assert editor.recovery_context() != payload.decode()
