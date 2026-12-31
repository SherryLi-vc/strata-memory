import asyncio
import hashlib
import json

import pytest

from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers.siliconflow_rank import register_siliconflow_rank
from strata_memory.intelligence.registry import ProviderRegistry

MODEL = "BAAI/bge-reranker-v2-m3"
ENDPOINT = "https://api.siliconflow.cn/v1/rerank"
CFG = CapabilityConfig(True, "siliconflow", MODEL, "test-v1", ENDPOINT)
ROWS = [{"candidate_id": k, "text": "same"} for k in ("a-private", "b-private")]
RAW = b'{"results":[{"index":1,"relevance_score":0.9},{"index":0,"relevance_score":0.3}],"meta":{"total_tokens":7}}'


class Controller:
    allowed = True
    ticket = "reserved"
    observed = True
    reply = (200, RAW)
    delay = 0
    revoke = False

    def __init__(self):
        self.events = []

    def begin(self, cfg, q, pairs, digest, tokens):
        self.events.append(("bind", digest, tokens))
        assert cfg == CFG and q == "apple" and pairs == (("a-private", "same"), ("b-private", "same"))
        return self.ticket

    async def exchange(self, url, raw, end):
        self.events.append(("post", url, raw))
        if self.revoke:
            self.allowed = False
        await asyncio.sleep(self.delay)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def observe(self, ticket, usage):
        self.events.append(("observe", ticket, usage))
        return self.observed

    def registry(self, **kwargs):
        r = ProviderRegistry()
        register_siliconflow_rank(
            r,
            authorize=lambda *_: self.allowed,
            begin=self.begin,
            exchange=self.exchange,
            observe=self.observe,
            meter=lambda q, t: 4,
            **kwargs,
        )
        return r

    def run(self, rows=ROWS, **kwargs):
        resolved = self.registry(**kwargs).resolve("reranker", CFG, allow_external=True)
        assert resolved.status == "ready"
        return asyncio.run(resolved.provider.rerank("apple", rows, 10))


def test_minimal():
    c = Controller()
    result = c.run()
    assert result.items == (("b-private", 0.9), ("a-private", 0.3)) and result.total_tokens == 7
    raw = c.events[1][2]
    assert c.events == [
        ("bind", hashlib.sha256(raw).hexdigest(), 8),
        ("post", ENDPOINT, raw),
        ("observe", "reserved", 7),
    ]
    assert json.loads(raw) == dict(
        model=MODEL, query="apple", documents=["same", "same"], top_n=2, return_documents=False
    )


def test_gate():
    c = Controller()
    r = c.registry()
    assert r.resolve("reranker", CFG, allow_external=True).status == "ready"
    assert r.resolve("reranker", CFG).reason_code == "EGRESS_DENIED"
    for model, url in [(MODEL, "https://localhost"), ("alias", ENDPOINT)]:
        assert (
            r.resolve("reranker", CapabilityConfig(True, "siliconflow", model, "v", url), allow_external=True).status
            != "ready"
        )
    assert c.run([]).status == "empty"
    assert c.run(token_limit=7).status == "denied"
    assert c.run(ROWS[:1] * 2).status == "denied"
    c.allowed = 1
    assert c.run().status == "denied" and not c.events
    c.allowed = True
    c.ticket = False
    assert c.run().status == "denied" and len(c.events) == 1


@pytest.mark.parametrize(
    "reply",
    [
        (401, RAW),
        (429, RAW),
        (503, RAW),
        (302, RAW),
        ConnectionError("private"),
        (200, RAW.replace(b'"index":0', b'"index":1')),
        (200, RAW.replace(b'"index":0', b'"index":2')),
        (200, RAW.replace(b"0.3", b"NaN")),
        (200, b" " * 65537),
        (200, RAW.replace(b"0.3", b"1.01")),
    ],
)
def test_fallback(reply):
    c = Controller()
    c.reply = reply
    result = c.run()
    assert result.status == "degraded" and not result.items and result.original == ("a-private", "b-private")
    assert len(c.events) == 3 and c.events[-1] == ("observe", "reserved", None)


def test_settlement_and_revocation():
    c = Controller()
    c.revoke = True
    result = c.run()
    assert result.status == "denied" and not result.items and not result.original
    assert c.events[-1] == ("observe", "reserved", 7)
    c = Controller()
    c.observed = None
    assert c.run().status == "denied"


def test_cancel_timeout():
    c = Controller()
    c.delay = 1
    assert c.run(timeout_ms=30).reason_code == "TIMEOUT"
    assert c.events[-1] == ("observe", "reserved", None)
    c = Controller()
    c.reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        c.run()
    assert c.events[-1] == ("observe", "reserved", None)


def test_permission_lost_in_begin():
    c = Controller()
    begin = c.begin

    def invalidate(*args):
        ticket = begin(*args)
        c.allowed = False
        return ticket

    c.begin = invalidate
    out = c.run()
    assert out.status == "denied" and not out.attempted and not out.original
    assert len(c.events) == 2 and c.events[-1] == ("observe", "reserved", None)
