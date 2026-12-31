"""Pinned, byte-verified multilingual inference. No network or persisted input."""

import hashlib
import os
import stat
import threading
from pathlib import Path

MODEL = "strata/e5-small-761b726d-v2"
BACKEND = "e5_onnx_v2"
SYMMETRIC = "strata/e5-small-761b726d-v3"
PROFILES = {MODEL: BACKEND, SYMMETRIC: "e5_onnx_v3"}
_SHORT = (
    "What is the answer?",
    "答案是什么？",
    "This is a sentence.",
    "这是一个句子。",
    "Information",
    "信息",
    "A general topic.",
    "一般主题。",
)
_FULL = (
    "The following sentence describes a general topic in ordinary language.",
    "下面这句话用日常语言描述了一个一般性话题。",
    "This note contains information about an object and some of its properties.",
    "这段笔记包含一个对象及其部分属性的信息。",
    "The paragraph includes an example and a short explanation of the situation.",
    "这段文字包括一个例子和对情况的简短说明。",
    "Some statements describe a process while others describe its result.",
    "有些陈述描述一个过程，另一些则描述它的结果。",
)

# Xenova/multilingual-e5-small @761b726dd34fb83930e26aab4e9ac3899aa1fa78
_ASSETS = {
    "tokenizer.json": (17082730, "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),
    "model_quantized.onnx": (118308185, "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"),
}


def _verified(directory, name):
    size, digest = _ASSETS[name]
    fd = os.open(Path(directory) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError("INVALID_LOCAL_ASSET")
        data = stream.read(size + 1)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("INVALID_LOCAL_ASSET")
    return data


class LocalProjectEncoder:
    model = MODEL

    def __init__(self, directory, *, model=MODEL):
        if type(model) is not str or model not in PROFILES:
            raise ValueError("INVALID_LOCAL_MODEL")
        self.model = model
        # Score each short fact independently of other texts in its int8 batch.
        self._chunk = 1 if model == SYMMETRIC else 8
        self._prefix = "query: " if model == SYMMETRIC else "passage: "
        tokenizer = _verified(directory, "tokenizer.json")
        weights = _verified(directory, "model_quantized.onnx")
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._lock = threading.Lock()
        self._tokenizer = Tokenizer.from_buffer(tokenizer)
        self._tokenizer.enable_truncation(max_length=512)
        self._tokenizer.enable_padding(pad_id=self._tokenizer.token_to_id("<pad>"))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = ort.InferenceSession(weights, options, providers=["CPUExecutionProvider"])

        # Center language-specific similarity on a fixed, non-user baseline.
        sentences = _FULL if model == SYMMETRIC else _SHORT
        anchors = self._encode(["passage: " + x for x in sentences])
        centers = anchors.reshape(-1, 2, 384).mean(axis=0)
        self._offset = centers - centers.mean(axis=0)

    def _encode(self, texts):
        import numpy as np

        batch = self._tokenizer.encode_batch(texts)
        mask = np.asarray([x.attention_mask for x in batch], dtype=np.int64)
        inputs = {
            "input_ids": np.asarray([x.ids for x in batch], dtype=np.int64),
            "attention_mask": mask,
            "token_type_ids": np.zeros_like(mask),
        }
        hidden = self._session.run(["last_hidden_state"], inputs)[0]
        if hidden.shape != (*mask.shape, 384):
            raise ValueError("INVALID_EMBEDDING")
        pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.isfinite(norms).all() or (norms <= 0).any():
            raise ValueError("INVALID_EMBEDDING")
        return pooled / norms

    def scores(self, query, passages):
        # Lock belongs to the worker, even when the caller cancels its await.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            q = self._encode(["query: " + query])[0]
            # Only v3 encodes passages independently. Batched int8 scores
            # may depend on the other texts in their batch. Never share
            # even an exact match across requests or authorization scopes.
            memo = {} if self.model == SYMMETRIC and self._chunk == 1 else None
            pairs = []
            for i in range(0, len(passages), self._chunk):
                chunk = passages[i : i + self._chunk]
                if memo is not None:
                    key, text = chunk[0]
                    if text in memo:
                        pairs.append((key, memo[text]))
                        continue
                vectors = self._encode([self._prefix + text for _, text in chunk])
                for (key, text), vector in zip(chunk, vectors, strict=True):
                    adjusted = self._passage(text, vector)
                    score = float((adjusted @ q).clip(0, 1))
                    if memo is not None:
                        memo[text] = score
                    pairs.append((key, score))
            return tuple(pairs)
        finally:
            self._lock.release()

    def _passage(self, text, vector):
        han = sum("一" <= ch <= "鿿" for ch in text)
        latin = sum(ch.isascii() and ch.isalpha() for ch in text)
        shift = self._offset[int(han * 2 > latin)] if han or latin else 0
        return vector - shift

    def vectors(self, texts, *, query):
        import numpy as np

        prefix = "query: " if query else self._prefix
        output = []
        with self._lock:
            for i in range(0, len(texts), self._chunk):
                chunk = texts[i : i + self._chunk]
                batch = self._encode([prefix + text for text in chunk])
                for text, vector in zip(chunk, batch, strict=True):
                    if not query:
                        vector = self._passage(text, vector)
                        norm = np.linalg.norm(vector)
                        if not np.isfinite(norm) or norm <= 0:
                            raise ValueError("INVALID_EMBEDDING")
                        # Keep the offset magnitude for adjusted dot product.
                    output.append(vector.tolist())
        return output


def document(*, ident_provider, claim, legacy):
    from .local import LocalEmbeddingProvider

    if isinstance(ident_provider, LocalEmbeddingProvider) and ident_provider.model in PROFILES:
        from .local import _hash_requested

        if not _hash_requested(ident_provider.model):
            return claim[:2000]
    return legacy
