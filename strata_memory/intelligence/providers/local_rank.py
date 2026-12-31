"""Private, opt-in, zero-fee Unix rerank signals. No recall or authorization policy."""

import asyncio
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from ...governance.secrets import contains_secret
from ..contracts import CapabilityConfig
from ..registry import ProviderRegistry
from .local_reports import _identity, _number, _unique

_LIMIT = 65536
_NAME = "local-rank"


def _require(ok):
    if not ok:
        raise ValueError("INVALID_RANK")


@dataclass(frozen=True)
class _Signal:
    status: str
    reason_code: str
    model: str
    revision: str
    attempted: bool
    original: tuple[str, ...] = ()
    items: tuple[tuple[str, float], ...] = ()
    total_tokens: int | None = None


def _parse(raw, model, ids, count):
    _require(len(raw) <= _LIMIT)
    # Reject out-of-domain decimals before binary rounding can conceal them.
    try:
        data = json.loads(raw.decode(), object_pairs_hook=_unique, parse_float=Decimal, parse_constant=_number)
    except (InvalidOperation, RecursionError):
        raise ValueError("INVALID_RANK") from None
    _require(type(data) is dict)
    _require(data.keys() <= {"model", "results", "meta", "id"} and data.get("model", model) == model)
    rows = data.get("results")
    meta = data.get("meta", {})
    _require(type(meta) is dict and type(rows) is list and len(rows) == count)
    usage = meta.get("total_tokens")
    if "total_tokens" in meta:
        _require(type(usage) is int and 0 <= usage <= 2**63 - 1)
    scores = {}
    for row in rows:
        _require(type(row) is dict and row.keys() == {"index", "relevance_score"})
        index = row["index"]
        score = row["relevance_score"]
        _require(type(index) is int and 0 <= index < len(ids) and index not in scores)
        _require(type(score) in (int, Decimal) and 0 <= score <= 1 and (score == 0 or float(score) > 0))
        scores[index] = float(score)
    # The index, not document text or reply order, binds duplicate documents.
    return tuple((ids[i], scores[i]) for i in sorted(scores, key=lambda i: (-scores[i], i))), usage


def _text(value):
    _require(type(value) is str and 0 < len(value) <= 8192 and value.strip() and not contains_secret(value))
    return value


def _prepare(query, candidates, top_n, model):
    _text(query)
    _require(type(top_n) is int and 1 <= top_n <= 30)
    _require(type(candidates) in (tuple, list) and len(candidates) <= 30)
    pairs = []
    for row in candidates:
        _require(type(row) is dict and all(type(k) is str for k in row) and row.keys() == {"candidate_id", "text"})
        mid = row["candidate_id"]
        _require(type(mid) is str and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", mid))
        pairs.append((mid, _text(row["text"])))
    _require(len({mid for mid, _ in pairs}) == len(pairs))
    count = min(top_n, len(pairs))
    raw = json.dumps(
        dict(model=model, query=query, documents=[v for _, v in pairs], top_n=count, return_documents=False),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    _require(len(raw) <= _LIMIT)
    return tuple(pairs), count, raw


class _Rank:
    def __init__(self, path, config, authorize, meter, timeout_ms, token_limit):
        _require(not config.endpoint and callable(authorize) and callable(meter))
        for value in config.model, config.revision:
            _require(type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}", value))
        _require(
            type(timeout_ms) is int
            and 1 <= timeout_ms <= 3000
            and type(token_limit) is int
            and 1 <= token_limit <= 131072
        )
        self.path = Path(path)
        self.pin = _identity(self.path)
        self.config = config
        self.authorize = authorize
        self.meter = meter
        self.limit = token_limit
        self.timeout = timeout_ms / 1000

    async def rerank(self, query, candidates, top_n):
        attempted = False
        model = self.config.model
        loop = asyncio.get_running_loop()
        end = loop.time() + self.timeout

        def result(status, reason, *fields):
            return _Signal(status, reason, model, self.config.revision, attempted, *fields)

        def allowed():
            try:
                return self.authorize(query, pairs) is True
            except Exception:
                return False

        try:
            pairs, count, raw = _prepare(query, candidates, top_n, model)
            if not count:
                return result("empty", "NO_CANDIDATES")
            if not allowed():
                return result("denied", "NOT_AUTHORIZED")
            used = 0
            for _, text in pairs:
                tokens = self.meter(query, text)
                _require(type(tokens) is int and tokens > 0)
                used += tokens
                _require(used <= self.limit)
        except Exception:
            return result("denied", "INPUT_OR_BUDGET")
        ids = tuple(k for k, _ in pairs)
        reason = "SERVICE_UNAVAILABLE"
        try:
            async with asyncio.timeout_at(end):
                transport = httpx.AsyncHTTPTransport(uds=str(self.path), trust_env=False, retries=0)
                async with httpx.AsyncClient(
                    transport=transport, trust_env=False, follow_redirects=False, timeout=self.timeout
                ) as client:
                    if not allowed():
                        return result("denied", "NOT_AUTHORIZED")
                    _require(_identity(self.path) == self.pin)
                    if loop.time() >= end:
                        raise TimeoutError
                    attempted = True
                    async with client.stream(
                        "POST",
                        "http://localhost/v1/rerank",
                        content=raw,
                        headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
                    ) as response:
                        if response.status_code == 429:
                            reason = "RATE_LIMIT"
                        _require(response.status_code == 200)
                        reason = "INVALID_REPLY"
                        _require(
                            "content-encoding" not in response.headers
                            and response.headers.get("content-type", "").partition(";")[0].strip().lower()
                            == "application/json"
                        )
                        data = bytearray()
                        async for part in response.aiter_raw():
                            _require(len(data) + len(part) <= _LIMIT)
                            data.extend(part)
                items, usage = _parse(data, model, ids, count)
                _require(_identity(self.path) == self.pin)
        except (TimeoutError, httpx.TimeoutException):
            reason = "TIMEOUT"
        except Exception:
            pass
        else:
            if not allowed():
                return result("denied", "NOT_AUTHORIZED")
            if loop.time() < end:
                return result("ok", "READY", ids, items, usage)
            reason = "TIMEOUT"
        # Even fallback discloses candidate identities. Never reuse a stale grant.
        if not allowed():
            return result("denied", "NOT_AUTHORIZED")
        return result("degraded", reason, ids)


def local_ranker(path, config, *, authorize, meter, timeout_ms=3000, token_limit=8192):
    """Resolve per trusted binding. Callers supply a synchronous policy check and exact local pair tokenizer."""
    _require(
        type(config) is CapabilityConfig
        and all(type(v) is str for v in (config.provider, config.model, config.revision, config.endpoint))
    )
    registry = ProviderRegistry()
    registry.register("reranker", _NAME, lambda cfg: _Rank(path, cfg, authorize, meter, timeout_ms, token_limit))
    return registry.resolve("reranker", config)
