"""Private offline cross-encoder. Trusted self-contained models only, no download or recall hook."""

import asyncio
import hashlib
import math
import os
import re
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..contracts import CapabilityConfig
from ..registry import ProviderRegistry
from .local_rank import _prepare, _require, _Signal

_NAME = "local-cross-encoder"
_NATIVE_LIMIT = 2
# A native score cannot be forcibly stopped. Interpreter shutdown still joins
# executor threads, so completion during shutdown cannot be guaranteed.
_NATIVE_EXECUTOR = ThreadPoolExecutor(max_workers=_NATIVE_LIMIT, thread_name_prefix="offline-onnx-rank")
_NATIVE_SLOTS = threading.BoundedSemaphore(_NATIVE_LIMIT)
_NATIVE_SUBMIT = threading.Lock()


def asset_revision(weights_sha256: str, tokenizer_sha256: str) -> str:
    """Controller pins both reviewed files, in order, independently of the deployment directory."""
    for digest in weights_sha256, tokenizer_sha256:
        _require(type(digest) is str and re.fullmatch("[a-f0-9]{64}", digest))
    return hashlib.sha256(f"cross-encoder/1:{weights_sha256}:{tokenizer_sha256}".encode()).hexdigest()


def _asset(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit)
        raw = f.read(info.st_size + 1)
        _require(len(raw) == info.st_size)
        return raw


class _Engine:
    def __init__(self, weights, tokenizer):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_buffer(tokenizer)
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(weights, options, providers=["CPUExecutionProvider"])
        inputs = self.session.get_inputs()
        self.names = {node.name for node in inputs}
        _require({"input_ids", "attention_mask"} <= self.names <= {"input_ids", "attention_mask", "token_type_ids"})
        for node in inputs:
            _require(node.type == "tensor(int64)" and len(node.shape) == 2 and not isinstance(node.shape[1], int))
        (output,) = self.session.get_outputs()
        _require(output.name == "logits" and output.type in ("tensor(float)", "tensor(float16)", "tensor(double)"))

    def encode(self, query, text):
        pair = self.tokenizer.encode(query, text, add_special_tokens=True)
        return tuple(zip(pair.ids, pair.attention_mask, pair.type_ids, strict=True))

    def score(self, encoded):
        import numpy as np

        inputs = {
            key: np.array([column], dtype=np.int64)
            for key, column in zip(("input_ids", "attention_mask", "token_type_ids"), zip(*encoded), strict=True)
            if key in self.names
        }
        (output,) = self.session.run(["logits"], inputs)
        _require(output.shape in ((1,), (1, 1)) and output.dtype.kind == "f")
        return float(output.item())


class _Local:
    def __init__(self, directory, config, authorize, timeout_ms, token_limit, pair_limit):
        _require(callable(authorize) and not config.endpoint)
        _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", config.model))
        for value, maximum in ((timeout_ms, 3000), (token_limit, 131072), (pair_limit, 8192)):
            _require(type(value) is int and 1 <= value <= maximum)
        folder = Path(directory)
        _require(folder.is_absolute() and folder.resolve(strict=True) == folder)
        weights = _asset(folder / "model.onnx", 2**31 - 1)
        tokenizer = _asset(folder / "tokenizer.json", 64 * 1024 * 1024)
        _require(
            asset_revision(hashlib.sha256(weights).hexdigest(), hashlib.sha256(tokenizer).hexdigest())
            == config.revision
        )
        self.engine = _Engine(weights, tokenizer)
        self.model = config.model
        self.revision = config.revision
        self.authorize = authorize
        self.timeout = timeout_ms / 1000
        self.limit = token_limit
        self.pair_limit = pair_limit
        self.busy = threading.Lock()

    async def rerank(self, query, candidates, top_n):
        global _NATIVE_EXECUTOR

        deadline = time.monotonic() + self.timeout
        stop = threading.Event()
        attempted = threading.Event()

        def result(status, reason, ids=(), items=(), tokens=None):
            return _Signal(status, reason, self.model, self.revision, attempted.is_set(), ids, items, tokens)

        try:
            pairs, count, _ = _prepare(query, candidates, top_n, self.model)
        except Exception:
            return result("denied", "INVALID_INPUT")
        if not count:
            return result("empty", "NO_CANDIDATES")
        ids = tuple(mid for mid, _ in pairs)

        def allowed():
            try:
                return (
                    self.authorize(query, pairs) is True and _prepare(query, candidates, top_n, self.model)[0] == pairs
                )
            except Exception:
                return False

        def guard():
            if stop.is_set() or not allowed():
                raise PermissionError
            if time.monotonic() >= deadline:
                raise TimeoutError

        def score():
            try:
                data = []
                used = 0
                for _, text in pairs:
                    guard()
                    tokens = self.engine.encode(query, text)
                    used += len(tokens)
                    if not 1 <= len(tokens) <= self.pair_limit or used > self.limit:
                        return "TOKEN_LIMIT", (), None
                    data.append(tokens)
                # Admission is all-or-nothing. Never return prefix-only results.
                scores = []
                for encoded in data:
                    guard()
                    attempted.set()
                    logit = self.engine.score(encoded)
                    if type(logit) is not float or not math.isfinite(logit):
                        return "INVALID_SCORE", (), None
                    exp = math.exp(-abs(logit))
                    scores.append(1 / (1 + exp) if logit >= 0 else exp / (1 + exp))
                order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
                return "READY", tuple((ids[i], scores[i]) for i in order[:count]), used
            except PermissionError:
                return "NOT_AUTHORIZED", (), None
            except TimeoutError:
                return "TIMEOUT", (), None
            except Exception:
                return "INFERENCE_UNAVAILABLE", (), None
            finally:
                # A timed-out native call can still be running. Only its worker
                # may release this instance or shared capacity, never the awaiter.
                self.busy.release()
                _NATIVE_SLOTS.release()

        # submit() can enqueue work before Thread.start() raises. A dequeued
        # invocation must not authorize, score, or release admission until the
        # submitter confirms that submission actually returned successfully.
        submission_decided = threading.Event()
        submission_confirmed = threading.Event()

        def submitted_score():
            submission_decided.wait()
            if not submission_confirmed.is_set():
                return "INFERENCE_UNAVAILABLE", (), None
            return score()

        if not allowed():
            return result("denied", "NOT_AUTHORIZED")
        if time.monotonic() >= deadline:
            return result("degraded", "TIMEOUT", ids)
        if not self.busy.acquire(blocking=False):
            return result("degraded", "BUSY", ids)
        if not _NATIVE_SLOTS.acquire(blocking=False):
            self.busy.release()
            return result("degraded", "BUSY", ids)
        submission_failed = False
        with _NATIVE_SUBMIT:
            executor = _NATIVE_EXECUTOR
            try:
                native = executor.submit(submitted_score)
            except Exception:
                submission_failed = True
                submission_decided.set()
                self.busy.release()
                _NATIVE_SLOTS.release()
                if not executor._work_queue.empty():
                    # Discard post-enqueue failures instead of letting a later
                    # request execute them. Active workers still drain confirmed
                    # work; a fresh executor has no confirmed queued invocation.
                    executor.shutdown(wait=False, cancel_futures=not executor._threads)
                    _NATIVE_EXECUTOR = ThreadPoolExecutor(
                        max_workers=_NATIVE_LIMIT, thread_name_prefix="offline-onnx-rank"
                    )
            else:
                submission_confirmed.set()
                submission_decided.set()
        if submission_failed:
            return result("degraded", "INFERENCE_UNAVAILABLE", ids) if allowed() else result("denied", "NOT_AUTHORIZED")
        try:
            # wrap_future creates an asyncio Future owned by this caller's loop.
            future = asyncio.wrap_future(native)
        except Exception:
            # Submission succeeded, so only the worker may release admission.
            stop.set()
            return result("degraded", "INFERENCE_UNAVAILABLE", ids) if allowed() else result("denied", "NOT_AUTHORIZED")
        try:
            reason, items, used = await asyncio.wait_for(asyncio.shield(future), deadline - time.monotonic())
        except TimeoutError:
            reason, items, used = "TIMEOUT", (), None
        finally:
            stop.set()
        if reason == "NOT_AUTHORIZED" or not allowed():
            return result("denied", "NOT_AUTHORIZED")
        if time.monotonic() >= deadline:
            return result("degraded", "TIMEOUT", ids)
        if reason != "READY":
            return result("degraded", reason, ids)
        return result("ok", reason, ids, items, used)


def onnx_ranker(directory, config, *, authorize, timeout_ms=3000, token_limit=8192, pair_limit=512):
    """Resolve once per trusted local binding. Authorization must be synchronous and thread-safe."""
    _require(
        type(config) is CapabilityConfig
        and all(type(v) is str for v in (config.provider, config.model, config.revision, config.endpoint))
    )
    registry = ProviderRegistry()
    registry.register(
        "reranker", _NAME, lambda cfg: _Local(directory, cfg, authorize, timeout_ms, token_limit, pair_limit)
    )
    return registry.resolve("reranker", config)
