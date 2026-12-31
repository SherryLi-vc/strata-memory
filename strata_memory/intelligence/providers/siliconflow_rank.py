"""Opt-in N09 wire adapter. No credentials, default transport or retrieval integration."""

import asyncio
import hashlib
import re

from ..contracts import CapabilityConfig
from .local_rank import _parse, _prepare, _require, _Signal

_MODEL = "BAAI/bge-reranker-v2-m3"
_URL = "https://api.siliconflow.cn/v1/rerank"


class _Rank:
    def __init__(self, cfg, authorize, meter, begin, exchange, observe, timeout_ms, token_limit):
        _require(type(cfg) is CapabilityConfig)
        _require(all(type(v) is str for v in (cfg.provider, cfg.model, cfg.revision, cfg.endpoint)))
        _require(cfg.endpoint == _URL and cfg.model == _MODEL and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", cfg.revision))
        _require(type(timeout_ms) is int and 1 <= timeout_ms <= 3000)
        _require(type(token_limit) is int and 1 <= token_limit <= 131072)
        _require(all(callable(fn) for fn in (authorize, meter, begin, exchange, observe)))
        self.cfg = cfg
        self.authorize = authorize
        self.meter = meter
        self.begin = begin
        self.exchange = exchange
        self.observe = observe
        self.limit = token_limit
        self.timeout = timeout_ms / 1000

    async def rerank(self, query, candidates, top_n):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        attempted = False

        def signal(status, reason, *args):
            return _Signal(status, reason, _MODEL, self.cfg.revision, attempted, *args)

        def permitted():
            try:
                return self.authorize(self.cfg, query, pairs) is True
            except Exception:
                return False

        try:
            pairs, count, raw = _prepare(query, candidates, top_n, _MODEL)
            if not count:
                return signal("empty", "NO_CANDIDATES")
            if not permitted():
                return signal("denied", "NOT_AUTHORIZED")
            total = 0
            for _, text in pairs:
                n = self.meter(query, text)
                _require(type(n) is int and n > 0)
                total += n
                _require(total <= self.limit)
        except Exception:
            return signal("denied", "INPUT_OR_BUDGET")

        ids = tuple(key for key, _ in pairs)
        try:
            _require(permitted())
            if loop.time() >= deadline:
                return signal("degraded", "TIMEOUT", ids)
            ticket = self.begin(self.cfg, query, pairs, hashlib.sha256(raw).hexdigest(), total)
            _require(type(ticket) is str and ticket)
        except Exception:
            return signal("denied", "RESERVATION_DENIED")

        items = usage = None
        reason = "SERVICE_UNAVAILABLE"
        try:
            if not permitted():
                return signal("denied", "NOT_AUTHORIZED")
            if loop.time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                attempted = True
                code, body = await self.exchange(_URL, raw, deadline)
                _require(type(code) is int)
                if code == 200:
                    reason = "INVALID_REPLY"
                    _require(type(body) is bytes)
                    items, usage = _parse(body, _MODEL, ids, count)
                elif code in (401, 403):
                    reason = "PROVIDER_AUTH"
                elif code in (400, 404):
                    reason = "PROVIDER_CONFIG"
                elif code == 429:
                    reason = "RATE_LIMIT"
        except TimeoutError:
            reason = "TIMEOUT"
        except Exception:
            pass
        finally:
            # Cancellation or failure does not prove zero usage. Observation
            # must survive reader revocation and cannot itself settle the bill.
            try:
                observed = self.observe(ticket, usage) is True
            except Exception:
                observed = False
        if not observed or not permitted():
            return signal("denied", "DELIVERY_DENIED")
        if loop.time() >= deadline:
            reason = "TIMEOUT"
        elif items is not None:
            return signal("ok", "READY", ids, items, usage)
        return signal("degraded", reason, ids)


def register_siliconflow_rank(
    registry, *, authorize, meter, begin, exchange, observe, timeout_ms=3000, token_limit=8192
):
    """Bind to a trusted controller only. No ambient transport or automatic retries.

    begin must atomically mark an authorized, unique reservation possibly sent.
    exchange enforces final egress permission and a bounded JSON body, returning
    (HTTP status, bytes) without redirects. observe records usage or unknown.
    Use a separate registry per controller binding.
    """

    def factory(cfg):
        return _Rank(cfg, authorize, meter, begin, exchange, observe, timeout_ms, token_limit)

    registry.register("reranker", "siliconflow", factory, external=True)
