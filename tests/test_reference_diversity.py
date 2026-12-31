import hashlib
import json

import pytest

from strata_memory.application.host_background import _validate
from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack import compose
from strata_memory.application.host_pack_server import _Delivery
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_host_background import setup as setup


def test_switch_visible_cli_and_pin(args, intake):
    opts, service, writer, _, mid, _ = intake
    with pytest.raises(ValueError):
        run(*args, "--diverse-references")
    path = run(*args, *opts, "--diverse-references", "--pin-setting", "endpoint")["session"]
    b = _Bridge(path)
    assert b.c["catalog"]["project_memory"]["diversity"] == "text_mmr_v1"
    payload = compose(path, "handoff", 8192, 0, len)[0]
    editor = _Delivery(path, b.pin, "handoff", hashlib.sha256(payload).hexdigest())
    assert "9017" in editor.recovery_context()
    with pytest.raises(ValueError):
        compose(path, "handoff", 8192, 0, lambda raw: 9000 if "background" in json.loads(raw)["blocks"] else 1)
    service.forget(writer.read_text(), {"memory_id": mid})
    assert editor.save_checkpoint("done", "check", "local")["state"] == "unavailable"


def test_diverse_selection_in_real_store(setup):
    start, cfg, *_, remember = setup
    cfg["purposes"] = ["handoff"]
    cfg["items"].pop("cache")
    for i, value in enumerate(("alpha", "beta", "gamma")):
        cfg["items"][f"r{i}"] = remember(
            "project", f"Checkout checkout migration migration scripts use the {value} branch."
        )
    cfg["items"]["unique"] = remember(
        "project",
        "Checkout migration requires checking that invoice retries "
        "cannot duplicate a transaction in the payment ledger.",
    )
    cfg["items"]["miss"] = remember("project", "Library manuscripts are stored in a separate archive.")

    def pick(task):
        writer, pin = start(task, role="write")
        assert _Bridge(writer).save_checkpoint("begin", "migration", "none")["state"] == "new"
        session = start(task, role="continue", previous=pin, upper=1)[0]
        raw = compose(session, "handoff", 8192, 0, len)[0]
        return [i["ref"] for i in json.loads(raw)["blocks"]["background"]["items"]]

    assert set(pick("first")) == {"r0", "r1", "r2"}
    cfg["diversity"] = "text_mmr_v1"
    actual = pick("second")
    assert actual == ["r0", "unique", "r1"]
    cfg["items"] = dict(reversed(list(cfg["items"].items())))
    assert pick("third") == actual
    for value in (True, None, "bad"):
        with pytest.raises(ValueError):
            _validate(dict(cfg, diversity=value))
    with pytest.raises(ValueError):
        _validate(dict(cfg, purposes=["new_task"]))


def test_same_tokens_are_not_same_fact():
    from strata_memory.algorithms.reference_diversity import select

    forms = {"first": frozenset({"port"}), "next": frozenset({"port"}), "independent": frozenset({"sql"})}
    assert select(forms, (frozenset({"port", "sql"}),)) == ("first", "independent", "next")


def test_order_against_independent_full_matrix():
    from itertools import combinations
    from random import Random

    from strata_memory.algorithms.fusion_reference import mmr
    from strata_memory.algorithms.reference_diversity import select

    random = Random(931)
    for n in (0, 1, 2, 3, 7, 32):
        for _ in range(10):

            def terms():
                return frozenset(random.sample(range(12), 4))

            query = terms()
            forms = {f"x{k:02}": terms() for k in range(n)}

            def similarity(a, b):
                return len(a & b) / len(a | b)

            rel = {k: similarity(words, query) for k, words in forms.items()}
            pairs = {(a, b): similarity(forms[a], forms[b]) for a, b in combinations(forms, 2)}
            expected = mmr(rel, pairs, required=tuple(forms)[:1], limit=min(n, 3), weight=0.5, scale="text")
            assert select(forms, (query,)) == tuple(k for k, _ in expected)
    with pytest.raises(ValueError):
        select({str(i): frozenset() for i in range(33)}, (frozenset(),))
