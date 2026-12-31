import json

import pytest

from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack import compose
from strata_memory.intelligence.providers import onnx_rank
from strata_memory.intelligence.providers.local_rank import _Signal
from strata_memory.intelligence.registry import Resolution
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_host_background import setup as setup
from tests.test_host_shadow import compare, ready

SHA = "e" * 64


def test_cli_requires_explicit_consent(args, intake, tmp_path, monkeypatch):
    args[args.index("--next") + 1] = "api"
    session = run(*args, *intake[0])["session"]
    monkeypatch.setattr("strata_memory.ops.handoff.local_meter", lambda _: len)
    options = ["shadow", "--session", session, "--o200k-file", "/tmp/unused"]
    flags = ["--rank-dir", str(tmp_path), "--rank-model", "unit", "--rank-revision", SHA]
    for attempt in (flags, ["--approve-local-rank"], [*flags[:-2], "--approve-local-rank"]):
        with pytest.raises(ValueError):
            run(*options, *attempt)
    result = run(*options, *flags, "--approve-local-rank")
    assert result["reranker"] == "unavailable" and result["ranked"] == result["task"]


@pytest.mark.parametrize("mode", ["ok", "revoke", "change", "duplicate", "timeout", "oversize", "empty", "broken"])
def test_scoped_comparison(setup, tmp_path, monkeypatch, mode):
    path = ready(setup)
    before = compose(path, "handoff", 8192, 128, len)
    monkeypatch.setattr(
        "strata_memory.application.host_shadow.lexical_scores",
        lambda *a: {} if mode == "empty" else {"cache": 2.0, "tax": 1.0},
    )
    plain = compare(path)
    calls = []

    def resolve(directory, config, *, authorize):
        class Rank:
            async def rerank(self, query, rows, top_n):
                calls.append(rows)
                pairs = tuple((r["candidate_id"], r["text"]) for r in rows)
                ids = tuple(k for k, _ in pairs)
                assert ids == ("cache", "tax") and top_n == 2
                assert authorize(query, pairs)
                if mode == "revoke":
                    setup[4].revoke(setup[3])
                    assert not authorize(query, pairs)
                if mode == "change":
                    (_Bridge(path).root / "api.py").write_text("changed")
                if mode == "timeout":
                    return _Signal("degraded", "TIMEOUT", "unit", SHA, True, ids)
                items = (("tax", 0.8), ("tax" if mode == "duplicate" else "cache", 0.6))
                return _Signal("ok", "READY", "unit", SHA, True, ids, items, 12)

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)

    def run_rank():
        return compare(
            path,
            rank=(tmp_path, "unit", SHA),
            budget=1 if mode == "oversize" else 1024,
            model_dir="/bad" if mode == "broken" else None,
        )

    if mode in ("revoke", "change"):
        with pytest.raises(ValueError):
            run_rank()
        assert calls
        return
    result = run_rank()
    if mode == "ok":
        assert result["task"] == plain["task"] and result["baseline"] == plain["baseline"]
        assert result["ranked"]["items"][0]["ref"] == "tax"
        assert result["rank_tokens"] == 12 and result["rank_considered"] == 2
        assert "VAT" not in json.dumps(result) and str(path) not in json.dumps(result)
    elif mode == "oversize":
        assert not result["ranked"]["items"]
    else:
        assert result["ranked"] == result["task"] and result["reranker"] != "measured"
        if mode in ("empty", "broken"):
            assert not calls
    assert compose(path, "handoff", 8192, 128, len) == before


def test_deny_model_inside_workspace(setup):
    path = ready(setup)
    for folder in (_Bridge(path).root, path.parent):
        with pytest.raises(ValueError):
            compare(path, rank=(folder, "unit", SHA))


@pytest.mark.parametrize(
    "case",
    [
        "none",
        "duck",
        "subclass",
        "not_attempted",
        "attempted_int",
        "wrong_reason",
        "status_subclass",
        "reason_subclass",
        "model",
        "revision",
        "original_list",
        "original_reversed",
        "original_short",
        "items_list",
        "item_list",
        "item_short",
        "int_score",
        "bool_score",
        "nan",
        "negative",
        "over_one",
        "duplicate",
        "stranger",
        "short",
        "unsorted",
        "tie_unsorted",
        "tokens_none",
        "tokens_bool",
        "tokens_zero",
        "tokens_over",
        "tokens_text",
    ],
)
def test_false_success_is_never_measured(setup, tmp_path, monkeypatch, case):
    path = ready(setup)
    # Deterministic two-candidate channel so the original tuple is exactly ("cache", "tax").
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0, "tax": 1.0})
    plain = compare(path)
    before = compose(path, "handoff", 8192, 128, len)
    ids = ("cache", "tax")
    scores = (("tax", 0.8), ("cache", 0.6))

    class Text(str):
        pass

    # Duck-typed lookalike carrying exactly the values of a genuine success.
    duck = type(
        "Duck",
        (),
        dict(
            status="ok",
            reason_code="READY",
            model="unit",
            revision=SHA,
            attempted=True,
            original=ids,
            items=scores,
            total_tokens=12,
        ),
    )()

    class Child(_Signal):
        pass

    def ok(*rest):
        return _Signal("ok", "READY", "unit", SHA, True, *rest)

    signals = dict(
        none=None,
        duck=duck,
        subclass=Child("ok", "READY", "unit", SHA, True, ids, scores, 12),
        not_attempted=_Signal("ok", "READY", "unit", SHA, False, ids, scores, 12),
        attempted_int=_Signal("ok", "READY", "unit", SHA, 1, ids, scores, 12),
        wrong_reason=_Signal("ok", "TIMEOUT", "unit", SHA, True, ids, scores, 12),
        # str subclasses compare equal to the genuine codes but are not exact scalars.
        status_subclass=_Signal(Text("ok"), "READY", "unit", SHA, True, ids, scores, 12),
        reason_subclass=_Signal("ok", Text("READY"), "unit", SHA, True, ids, scores, 12),
        model=_Signal("ok", "READY", "other", SHA, True, ids, scores, 12),
        revision=_Signal("ok", "READY", "unit", "0" * 64, True, ids, scores, 12),
        original_list=ok(list(ids), scores, 12),
        original_reversed=ok(("tax", "cache"), scores, 12),
        original_short=ok(("cache",), scores, 12),
        items_list=ok(ids, list(scores), 12),
        item_list=ok(ids, (("tax", 0.8), ["cache", 0.6]), 12),
        item_short=ok(ids, (("tax",), ("cache", 0.6)), 12),
        int_score=ok(ids, (("tax", 1), ("cache", 0)), 12),
        bool_score=ok(ids, (("tax", True), ("cache", False)), 12),
        nan=ok(ids, (("tax", float("nan")), ("cache", 0.6)), 12),
        negative=ok(ids, (("tax", 0.8), ("cache", -0.1)), 12),
        over_one=ok(ids, (("tax", 1.5), ("cache", 0.6)), 12),
        duplicate=ok(ids, (("tax", 0.8), ("tax", 0.6)), 12),
        stranger=ok(ids, (("tax", 0.8), ("quiet", 0.6)), 12),
        short=ok(ids, (("tax", 0.8),), 12),
        unsorted=ok(ids, (("cache", 0.6), ("tax", 0.8)), 12),
        tie_unsorted=ok(ids, (("tax", 0.5), ("cache", 0.5)), 12),
        tokens_none=ok(ids, scores, None),
        tokens_bool=ok(ids, scores, True),
        tokens_zero=ok(ids, scores, 0),
        tokens_over=ok(ids, scores, 8193),
        tokens_text=ok(ids, scores, "12"),
    )
    calls = []

    def resolve(directory, config, *, authorize):
        class Rank:
            async def rerank(self, query, rows, top_n):
                calls.append(rows)
                return signals[case]

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    result = compare(path, rank=(tmp_path, "unit", SHA))
    assert calls and result["reranker"] == "invalid_signal"
    # The original authorized order is returned untouched; nothing is measured.
    assert result["ranked"] == result["task"] == plain["task"]
    assert result["rank_tokens"] is None and result["rank_considered"] == 0
    for key in ("baseline", "recent", "frequency", "semantic", "jev", "sent_requests", "budget", "limit"):
        assert result[key] == plain[key]
    assert compose(path, "handoff", 8192, 128, len) == before


@pytest.mark.parametrize(
    "status, reason, expected, subclass",
    [
        ("degraded", "TIMEOUT", "timeout", False),
        ("degraded", "BUSY", "unavailable", False),
        ("degraded", "INVALID_SCORE", "unavailable", False),
        ("empty", "NO_CANDIDATES", "unavailable", False),
        ("empty", "TIMEOUT", "unavailable", False),
        ("degraded", "TIMEOUT", "unavailable", True),
    ],
)
def test_signal_status_distinguishes_timeout_from_unavailable(
    setup, tmp_path, monkeypatch, status, reason, expected, subclass
):
    path = ready(setup)
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0, "tax": 1.0})
    plain = compare(path)
    before = compose(path, "handoff", 8192, 128, len)
    calls = []

    class Text(str):
        pass

    def resolve(directory, config, *, authorize):
        signal = _Signal(status, reason, "unit", SHA, status != "empty", ("cache", "tax"))
        if subclass:
            signal = _Signal(Text(status), Text(reason), "unit", SHA, signal.attempted, ("cache", "tax"))

        class Rank:
            async def rerank(self, query, rows, top_n):
                calls.append(rows)
                return signal

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    result = compare(path, rank=(tmp_path, "unit", SHA))
    assert calls and result["reranker"] == expected
    assert result["ranked"] == result["task"] == plain["task"]
    assert result["rank_tokens"] is None and result["rank_considered"] == 0
    assert compose(path, "handoff", 8192, 128, len) == before


def test_exact_success_is_measured_without_production_change(setup, tmp_path, monkeypatch):
    path = ready(setup)
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0, "tax": 1.0})
    plain = compare(path)
    before = compose(path, "handoff", 8192, 128, len)
    # Equal scores must keep the original candidate index order.
    tie = _Signal("ok", "READY", "unit", SHA, True, ("cache", "tax"), (("cache", 0.5), ("tax", 0.5)), 7)
    calls = []

    def resolve(directory, config, *, authorize):
        class Rank:
            async def rerank(self, query, rows, top_n):
                calls.append(rows)
                return tie

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    result = compare(path, rank=(tmp_path, "unit", SHA))
    assert calls and result["reranker"] == "measured"
    assert result["rank_considered"] == 2 and result["rank_tokens"] == 7
    assert [item["ref"] for item in result["ranked"]["items"]] == ["cache", "tax"]
    assert all(item["reasons"][-1] == "local_cross_encoder" for item in result["ranked"]["items"])
    # Production packet stays the unranked one; the measurement is a separate private field.
    for key in ("task", "baseline", "recent", "frequency", "semantic", "jev", "sent_requests", "budget", "limit"):
        assert result[key] == plain[key]
    assert compose(path, "handoff", 8192, 128, len) == before


@pytest.mark.parametrize("kind", ["real", "duck", "subclass"])
def test_denied_signal_fails_closed(setup, tmp_path, monkeypatch, kind):
    path = ready(setup)
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0, "tax": 1.0})
    before = compose(path, "handoff", 8192, 128, len)

    class Deny:
        status = "denied"

    class Text(str):
        pass

    # A denial still fails closed from a duck-typed object or a str-subclass code.
    denied = dict(
        real=_Signal("denied", "NOT_AUTHORIZED", "unit", SHA, True, ("cache", "tax")),
        duck=Deny(),
        subclass=_Signal(Text("denied"), "NOT_AUTHORIZED", "unit", SHA, True, ("cache", "tax")),
    )[kind]
    calls = []

    def resolve(directory, config, *, authorize):
        class Rank:
            async def rerank(self, query, rows, top_n):
                calls.append(rows)
                return denied

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    with pytest.raises(ValueError) as info:
        compare(path, rank=(tmp_path, "unit", SHA))
    assert calls and str(info.value) == "SHADOW_UNAVAILABLE"
    assert compose(path, "handoff", 8192, 128, len) == before


def test_stale_success_after_revocation_fails_closed(setup, tmp_path, monkeypatch):
    path = ready(setup)
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0, "tax": 1.0})

    def resolve(directory, config, *, authorize):
        class Rank:
            async def rerank(self, query, rows, top_n):
                # Plausible success that never consulted the live scope check.
                setup[4].revoke(setup[3])
                return _Signal("ok", "READY", "unit", SHA, True, ("cache", "tax"), (("tax", 0.8), ("cache", 0.6)), 12)

        return Resolution("ready", "READY", Rank())

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    with pytest.raises(ValueError) as info:
        compare(path, rank=(tmp_path, "unit", SHA))
    assert str(info.value) == "SHADOW_UNAVAILABLE"


def test_no_ranking_without_opt_in(setup, tmp_path, monkeypatch):
    path = ready(setup)
    before = compose(path, "handoff", 8192, 128, len)

    def forbidden(*a, **k):
        raise AssertionError("ranker resolved without opt-in")

    monkeypatch.setattr(onnx_rank, "onnx_ranker", forbidden)
    result = compare(path)
    assert "ranked" not in result
    assert result["reranker"] == "disabled" and result["jev"] == "disabled" and result["sent_requests"] == 0
    assert compose(path, "handoff", 8192, 128, len) == before


def test_join46_timeout(setup, tmp_path, monkeypatch):
    import hashlib
    import os
    import subprocess
    import threading
    from pathlib import Path

    # The live checks spawn git through os.defpath. On macOS that resolves to the xcrun shim,
    # which cannot cache under the sandbox and costs seconds per spawn, more than the whole
    # contract watchdog. Point the same lookups at the already selected real git instead; the
    # commands, environment and every authorization check stay exactly as production runs them.
    try:
        picked = subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=30)
        selected = picked.stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        selected = ""
    git = Path(selected or "/nonexistent") / "usr/bin/git"
    if selected.startswith("/") and git.is_file() and os.access(git, os.X_OK):
        monkeypatch.setattr(os, "defpath", str(git.parent))

    path = ready(setup)
    # Minimal real input: one lexical candidate, so one pair reaches the native scorer.
    monkeypatch.setattr("strata_memory.application.host_shadow.lexical_scores", lambda *a: {"cache": 2.0})
    plain = compare(path)
    before = compose(path, "handoff", 8192, 128, len)

    # Synthetic pinned assets outside the workspace, hashed exactly like test_onnx_rank.
    directory = tmp_path / "rank"
    directory.mkdir()
    data = (b"synthetic weights", b"synthetic tokenizer")
    for name, raw in zip(("model.onnx", "tokenizer.json"), data):
        (directory / name).write_bytes(raw)
    revision = onnx_rank.asset_revision(*(hashlib.sha256(raw).hexdigest() for raw in data))

    gate = threading.Event()
    entered = threading.Event()
    finished = threading.Event()
    expired = []

    class Engine:
        def encode(self, query, text):
            return [query, text]

        def score(self, encoded):
            # Native call that blocks until the test releases it, with a bounded safety release.
            # The bound only has to cover the watchdog plus the Git-backed teardown that still
            # runs before compare returns; the awaiter must never wait for it.
            entered.set()
            try:
                # True means the worker, not the awaiter, had to give up on its own.
                expired.append(not gate.wait(30))
                return 0.0
            finally:
                finished.set()

    def load(*assets):
        assert assets == data
        return Engine()

    monkeypatch.setattr(onnx_rank, "_Engine", load)

    real = onnx_rank.onnx_ranker

    def resolve(folder, config, *, authorize):
        # Only the watchdog is set, to the contract maximum because the three genuine
        # Git-backed checks before the native call precede it. Authorization, live
        # revalidation and scoring stay real.
        return real(folder, config, authorize=authorize, timeout_ms=3000)

    monkeypatch.setattr(onnx_rank, "onnx_ranker", resolve)
    try:
        result = compare(path, rank=(directory, "unit", revision))
        # The native call was reached before the watchdog expired, so this is a genuine native timeout.
        assert entered.is_set(), "native scoring not reached before the watchdog"
        assert result["reranker"] == "timeout"
        assert result["ranked"] == result["task"] == plain["task"]
        assert result["rank_tokens"] is None and result["rank_considered"] == 0
    finally:
        # Always release the blocked native call, whatever compare returned.
        gate.set()
    assert finished.wait(30)
    # Decisive: a loop that joined the native worker would only return after this bounded wait expired.
    assert expired == [False]
    for key in ("baseline", "recent", "frequency", "semantic", "jev", "sent_requests", "budget", "limit"):
        assert result[key] == plain[key]
    assert compose(path, "handoff", 8192, 128, len) == before
