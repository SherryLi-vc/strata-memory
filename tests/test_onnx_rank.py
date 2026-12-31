import asyncio
import hashlib
import threading
import time
from dataclasses import replace

import pytest

from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers import onnx_rank as rank

ROWS = [{"candidate_id": str(i), "text": text} for i, text in enumerate(("pear", "kiwi", "pear"))]
CFG = CapabilityConfig(True, "local-cross-encoder", "synthetic/one", "0" * 64)


class Engine:
    def __init__(self):
        self.seen = []
        self.outputs = iter([-1.0, 1.0, -1.0])

    def encode(self, query, text):
        return [query, text]

    def score(self, encoded):
        self.seen.append(encoded)
        return next(self.outputs)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    data = (b"fake weights", b"fake tokenizer")
    for name, b in zip(("model.onnx", "tokenizer.json"), data):
        (tmp_path / name).write_bytes(b)
    rev = rank.asset_revision(*(hashlib.sha256(b).hexdigest() for b in data))
    fake = Engine()

    def load(*assets):
        assert assets == data
        return fake

    monkeypatch.setattr(rank, "_Engine", load)

    def make(auth=lambda *_: True, *, unavailable=False, **kw):
        res = rank.onnx_ranker(tmp_path, replace(CFG, revision=rev), authorize=auth, **kw)
        if unavailable:
            assert res.status == "unavailable" and res.reason_code == "INITIALIZATION_FAILED"
            return None
        assert res.status == "ready"
        return res.provider

    return fake, make


def test_closed(tmp_path):
    class Trap:
        def __fspath__(self):
            pytest.fail("disabled accessed directory")

    assert rank.onnx_ranker(Trap(), replace(CFG, enabled=False), authorize=None).status == "disabled"
    assert rank.onnx_ranker(tmp_path, CFG, authorize=lambda *_: True).status == "unavailable"


@pytest.mark.parametrize("mode", ["tamper", "symlink", "wrong"])
def test_bad_assets(engine, tmp_path, mode):
    _, make = engine
    p = tmp_path / "model.onnx"
    if mode == "symlink":
        p.rename(tmp_path / "orig")
        p.symlink_to(tmp_path / "orig")
    elif mode == "tamper":
        p.write_bytes(b"different")
    else:
        p = tmp_path / "tokenizer.json"
        p.write_bytes(b"fake weights")
    assert make(unavailable=True) is None


@pytest.mark.asyncio
async def test_pairs(engine):
    fake, make = engine
    provider = make()
    assert (await provider.rerank("fruit", [], 1)).status == "empty"
    out = await provider.rerank("fruit", ROWS, 15)
    assert out.status == "ok" and out.original == ("0", "1", "2")
    assert tuple(k for k, _ in out.items) == ("1", "0", "2")
    assert out.total_tokens == 6 and out.items[0][1] == pytest.approx(0.73105858)
    assert fake.seen == [["fruit", r["text"]] for r in ROWS]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["deny", "token", "pair", "oom", "nan", "mutate", "revoke", "duplicate"])
async def test_denial(engine, kind):
    fake, make = engine
    records = [r.copy() for r in ROWS]
    authorized = kind != "deny"

    def score(encoded):
        nonlocal authorized
        fake.seen.append(encoded)
        if kind == "oom":
            raise MemoryError("private")
        if kind == "nan":
            return float("nan")
        if kind == "mutate":
            records[0]["text"] = "other"
        if kind == "revoke":
            authorized = False
        return 1.0

    if kind == "duplicate":
        records[0]["candidate_id"] = "1"
    fake.score = score
    provider = make(
        lambda *_: authorized, token_limit=5 if kind == "token" else 20, pair_limit=1 if kind == "pair" else 8
    )
    out = await provider.rerank("fruit", records, 2)
    assert not out.items and "private" not in repr(out)
    if kind in ("deny", "token", "pair", "duplicate"):
        assert not fake.seen
    if kind in ("deny", "mutate", "revoke", "duplicate"):
        assert not out.original and out.status == "denied"
    if kind in ("oom", "nan"):
        assert out.original == ("0", "1", "2") and out.status == "degraded"
    assert len(fake.seen) <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_single_flight(engine, cancel):
    fake, make = engine
    entered = threading.Event()
    gate = threading.Event()

    def block(pair):
        fake.seen.append(pair)
        entered.set()
        gate.wait(3)
        return 0.0

    fake.score = block
    provider = make(timeout_ms=100)
    task = asyncio.create_task(provider.rerank("fruit", ROWS, 2))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).reason_code == "TIMEOUT"
        assert (await provider.rerank("fruit", ROWS, 2)).reason_code == "BUSY"
    finally:
        gate.set()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        await asyncio.sleep(0.01)
        out = await provider.rerank("fruit", ROWS, 2)
        if out.reason_code != "BUSY":
            break
    assert out.status == "ok" and len(fake.seen) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("logit", [True, False, 1, "1.0", None, float("inf"), float("-inf")])
async def test_invalid_native_logit_type(engine, logit):
    fake, make = engine
    fake.score = lambda _: logit
    provider = make()
    out = await provider.rerank("fruit", [ROWS[0]], 1)
    assert out.status == "degraded" and out.reason_code == "INVALID_SCORE"
    assert out.attempted is True and out.original == ("0",)
    assert out.items == () and out.total_tokens is None


@pytest.mark.asyncio
async def test_submit_failure_releases_capacity_and_reauthorizes(engine, monkeypatch):
    fake, make = engine
    state = {"allowed": True, "revoke": False}
    provider = make(lambda *_: state["allowed"])
    original = rank._NATIVE_EXECUTOR.submit

    def reject(_):
        if state["revoke"]:
            state["allowed"] = False
        raise RuntimeError("private submission failure")

    monkeypatch.setattr(rank._NATIVE_EXECUTOR, "submit", reject)
    out = await provider.rerank("fruit", [ROWS[0]], 1)
    assert out.status == "degraded" and out.reason_code == "INFERENCE_UNAVAILABLE"
    assert out.attempted is False and out.original == ("0",)
    state["revoke"] = True
    out = await provider.rerank("fruit", [ROWS[0]], 1)
    assert out.status == "denied" and out.reason_code == "NOT_AUTHORIZED"
    assert out.original == () and "private" not in repr(out)

    monkeypatch.setattr(rank._NATIVE_EXECUTOR, "submit", original)
    state.update(allowed=True, revoke=False)
    fake.outputs = iter([0.0])
    out = await provider.rerank("fruit", [ROWS[0]], 1)
    assert out.status == "ok" and out.items == (("0", 0.5),)


@pytest.mark.asyncio
async def test_shared_capacity_cancellation_and_reuse(engine):
    fake, make = engine
    providers = [make(timeout_ms=3000) for _ in range(3)]
    entered = [threading.Event(), threading.Event()]
    exited = [threading.Event(), threading.Event()]
    gate = threading.Event()
    lock = threading.Lock()

    def block(pair):
        with lock:
            index = len(fake.seen)
            fake.seen.append(pair)
        if index < 2:
            entered[index].set()
        try:
            if not gate.wait(3):
                raise RuntimeError("safety release failed")
            return float(index)
        finally:
            if index < 2:
                exited[index].set()

    fake.score = block
    tasks = [asyncio.create_task(provider.rerank("fruit", [ROWS[0]], 1)) for provider in providers[:2]]
    try:
        for event in entered:
            assert await asyncio.to_thread(event.wait, 1)
        out = await providers[2].rerank("fruit", [ROWS[0]], 1)
        assert out.status == "degraded" and out.reason_code == "BUSY" and not out.attempted
        for task in tasks:
            task.cancel()
        for task in tasks:
            with pytest.raises(asyncio.CancelledError):
                await task
        for provider in providers:
            out = await provider.rerank("fruit", [ROWS[0]], 1)
            assert out.reason_code == "BUSY" and out.items == ()
    finally:
        gate.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    for event in exited:
        assert await asyncio.to_thread(event.wait, 1)
    for provider in providers:
        deadline = time.monotonic() + 1
        while True:
            out = await provider.rerank("fruit", [ROWS[0]], 1)
            if out.reason_code != "BUSY":
                break
            assert time.monotonic() < deadline
            await asyncio.sleep(0)
        assert out.status == "ok" and out.original == ("0",)


def test_timeout_closes_loop_before_native_release(engine):
    fake, make = engine
    provider = make(timeout_ms=10)
    entered = threading.Event()
    exited = threading.Event()
    gate = threading.Event()
    results = []
    errors = []

    def block(pair):
        fake.seen.append(pair)
        entered.set()
        try:
            if not gate.wait(3):
                raise RuntimeError("safety release failed")
            return 0.0
        finally:
            exited.set()

    def run():
        try:
            results.append(asyncio.run(provider.rerank("fruit", [ROWS[0]], 1)))
        except BaseException as exc:
            errors.append(exc)

    fake.score = block
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(1)
        # asyncio.run must not join the still-blocked native worker on close.
        assert exited.is_set() is False
        thread.join(1)
        assert not thread.is_alive()
    finally:
        gate.set()
        thread.join(2)
    assert not thread.is_alive() and errors == []
    assert len(results) == 1 and results[0].reason_code == "TIMEOUT"
    assert exited.wait(1)

    deadline = time.monotonic() + 1
    while True:
        out = asyncio.run(provider.rerank("fruit", [ROWS[0]], 1))
        if out.reason_code != "BUSY":
            break
        assert time.monotonic() < deadline
        time.sleep(0)
    assert out.status == "ok"


def test_concurrent_callers_use_distinct_event_loops(engine):
    fake, make = engine
    providers = [make(timeout_ms=3000) for _ in range(2)]
    entered = [threading.Event(), threading.Event()]
    gate = threading.Event()
    lock = threading.Lock()
    results = [None, None]
    errors = []

    def block(pair):
        with lock:
            index = len(fake.seen)
            fake.seen.append(pair)
        if index < 2:
            entered[index].set()
        if not gate.wait(3):
            raise RuntimeError("safety release failed")
        return 0.0

    def run(index):
        try:
            results[index] = asyncio.run(providers[index].rerank("fruit", [ROWS[0]], 1))
        except BaseException as exc:
            errors.append(exc)

    fake.score = block
    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    try:
        for event in entered:
            assert event.wait(1)
    finally:
        gate.set()
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    assert errors == []
    assert all(out is not None and out.status == "ok" for out in results)


@pytest.mark.asyncio
async def test_submit_thread_start_failure_discards_queued_invocation(engine, monkeypatch):
    fake, make = engine
    provider = make(timeout_ms=3000)
    fresh = rank.ThreadPoolExecutor(max_workers=rank._NATIVE_LIMIT, thread_name_prefix="test-onnx-rank")
    monkeypatch.setattr(rank, "_NATIVE_EXECUTOR", fresh)
    real_start = threading.Thread.start
    failed = []

    def fail_first_start(thread):
        if not failed:
            failed.append(True)
            raise RuntimeError("synthetic thread start failure")
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_first_start)
    try:
        out = await provider.rerank("fruit", [ROWS[0]], 1)
        assert out.status == "degraded" and out.reason_code == "INFERENCE_UNAVAILABLE"
        assert out.attempted is False and failed == [True]
        assert fake.seen == []
    finally:
        monkeypatch.setattr(threading.Thread, "start", real_start)

    fake.outputs = iter([0.0])
    out = await provider.rerank("fruit", [ROWS[0]], 1)
    assert out.status == "ok" and out.items == (("0", 0.5),)
    assert fake.seen == [["fruit", "pear"]]

    providers = [make(timeout_ms=3000) for _ in range(2)]
    entered = [threading.Event(), threading.Event()]
    gate = threading.Event()
    lock = threading.Lock()
    calls = []

    def block(encoded):
        with lock:
            index = len(calls)
            calls.append(encoded)
            fake.seen.append(encoded)
        if index < 2:
            entered[index].set()
        if not gate.wait(3):
            raise RuntimeError("safety release failed")
        return 0.0

    fake.score = block
    tasks = [asyncio.create_task(item.rerank("fruit", [ROWS[0]], 1)) for item in providers]
    try:
        for event in entered:
            assert await asyncio.to_thread(event.wait, 1)
        gate.set()
        outputs = await asyncio.gather(*tasks)
    finally:
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(out.status == "ok" for out in outputs)
    assert len(calls) == 2 and len(fake.seen) == 3
    rank._NATIVE_EXECUTOR.shutdown(wait=False)
