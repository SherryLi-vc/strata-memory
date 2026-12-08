import asyncio
import gzip
import json

import httpx
import pytest

from strata_memory.embedding.siliconflow_semantic import SemanticEmbeddingError, SiliconFlowSemanticProvider


class Stream(httpx.AsyncByteStream):
    def __init__(self, body, *, wait=False):
        self.body, self.wait, self.closed = body, wait, False

    async def __aiter__(self):
        if self.wait:
            await asyncio.Event().wait()
        for offset in range(0, len(self.body), 97):
            yield self.body[offset : offset + 97]

    async def aclose(self):
        self.closed = True


def payload(n=1):
    return {
        "model": "BAAI/bge-m3",
        "data": [{"index": i, "embedding": [float(i + 1)] + [0.0] * 1023} for i in reversed(range(n))],
    }


def provider(handler, resolver=lambda: "synthetic-test-token"):
    return SiliconFlowSemanticProvider(resolver, transport=httpx.MockTransport(handler))


def response(data, status=200, headers=None):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return httpx.Response(status, stream=Stream(raw), headers=headers)


@pytest.mark.asyncio
async def test_exact_wire_order_and_usage_unknown(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.invalid:9")
    seen = []

    def handler(req):
        seen.append(req)
        assert str(req.url) == "https://api.siliconflow.cn/v1/embeddings"
        assert req.method == "POST"
        assert json.loads(req.content) == {"model": "BAAI/bge-m3", "input": ["a", "b"], "encoding_format": "float"}
        return response(payload(2))

    result = await provider(handler).embed_batch_observed(["a", "b"])
    assert [v[0] for v in result.vectors] == [1.0, 2.0]
    assert result.usage == (None,)
    assert result.sent_requests == 1
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation", ["model", "count", "duplicate", "boolindex", "dimension", "bool", "string", "zero", "nan"]
)
async def test_invalid_response_atomic(mutation):
    data = payload(2)
    if mutation == "model":
        del data["model"]
    elif mutation == "count":
        data["data"].pop()
    elif mutation == "duplicate":
        data["data"][0]["index"] = 0
    elif mutation == "boolindex":
        data["data"][0]["index"] = True
    elif mutation == "dimension":
        data["data"][0]["embedding"].pop()
    else:
        data["data"][0]["embedding"] = [{"bool": True, "string": "1", "zero": 0, "nan": float("nan")}[mutation]] * 1024
    with pytest.raises(SemanticEmbeddingError, match="EMBEDDING_INVALID"):
        await provider(lambda _: response(data)).embed_batch(["a", "b"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code", [(401, "EMBEDDING_AUTH"), (403, "EMBEDDING_AUTH"), (302, "EMBEDDING_HTTP"), (500, "EMBEDDING_HTTP")]
)
async def test_http_no_retry_redirect_or_body(status, code):
    calls = []

    def handler(req):
        calls.append(req)
        return response(b"private-provider-error", status, {"location": "https://elsewhere.invalid"})

    with pytest.raises(SemanticEmbeddingError) as caught:
        await provider(handler).embed("x")
    assert str(caught.value) == code
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_second_batch_failure_keeps_usage_not_vectors():
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 2:
            return response(b"failure", 500)
        data = payload(16)
        data["usage"] = {"prompt_tokens": 16, "total_tokens": 16}
        return response(data)

    with pytest.raises(SemanticEmbeddingError) as caught:
        await provider(handler).embed_batch(["x"] * 17)
    assert caught.value.sent_requests == 2
    assert caught.value.usage == ({"prompt_tokens": 16, "total_tokens": 16},)
    assert not hasattr(caught.value, "vectors")


@pytest.mark.asyncio
async def test_two_batches_success_and_invalid_usage_unknown():
    calls = []

    def handler(req):
        n = len(json.loads(req.content)["input"])
        calls.append(n)
        data = payload(n)
        data["usage"] = {"prompt_tokens": True, "total_tokens": -1}
        return response(data)

    result = await provider(handler).embed_batch_observed(["x"] * 32)
    assert len(result.vectors) == 32 and calls == [16, 16]
    assert result.usage == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [[], ["x"] * 33, ["x" * 2001], ["\ud800"], [""], ["界" * 2000] * 6, [True]])
async def test_input_limits_before_resolver_or_transport(texts):
    def forbidden(*args):
        raise AssertionError("must not run")

    with pytest.raises(SemanticEmbeddingError, match="INPUT_LIMIT"):
        await provider(forbidden, forbidden).embed_batch(texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("compressed", [False, True])
async def test_streaming_decompressed_cap_and_close(compressed):
    raw = b" " * (1048576 + 1)
    stream = Stream(gzip.compress(raw) if compressed else raw)
    p = provider(
        lambda _: httpx.Response(200, stream=stream, headers={"content-encoding": "gzip"} if compressed else {})
    )
    with pytest.raises(SemanticEmbeddingError, match="EMBEDDING_INVALID"):
        await p.embed("x")
    assert stream.closed


@pytest.mark.asyncio
async def test_cancel_closes_stream_and_propagates():
    stream = Stream(b"", wait=True)
    started = asyncio.Event()

    def handler(_):
        started.set()
        return httpx.Response(200, stream=stream)

    task = asyncio.create_task(provider(handler).embed("x"))
    await started.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b'{"model":1,"model":2}', b"[]", b"{", b'{"x":NaN}'])
async def test_json_invalid(raw):
    with pytest.raises(SemanticEmbeddingError, match="EMBEDDING_INVALID"):
        await provider(lambda _: response(raw)).embed("x")


@pytest.mark.asyncio
async def test_transport_error_sanitized():
    def handler(_):
        raise httpx.ConnectError("private-detail")

    with pytest.raises(SemanticEmbeddingError, match="^EMBEDDING_TRANSPORT$"):
        await provider(handler).embed("x")


@pytest.mark.asyncio
async def test_timeout_safe_and_total_deadline(monkeypatch):
    real_timeout = asyncio.timeout

    def short_timeout(seconds):
        assert seconds == 10
        return real_timeout(0.005)

    monkeypatch.setattr(asyncio, "timeout", short_timeout)
    stream = Stream(b"", wait=True)
    with pytest.raises(SemanticEmbeddingError, match="^EMBEDDING_TIMEOUT$") as caught:
        await provider(lambda _: httpx.Response(200, stream=stream)).embed("x")
    assert caught.value.sent_requests == 1
    assert stream.closed


@pytest.mark.asyncio
async def test_valid_gzip_and_extreme_finite_vector():
    data = payload()
    data["data"][0]["embedding"] = [1e308] * 1024
    result = await provider(
        lambda _: response(gzip.compress(json.dumps(data).encode()), headers={"content-encoding": "gzip"})
    ).embed("x")
    assert result == [1e308] * 1024


@pytest.mark.asyncio
async def test_request_bytes_limit_including_json_escapes():
    calls = []
    with pytest.raises(SemanticEmbeddingError, match="INPUT_LIMIT"):
        await provider(lambda _: calls.append(1)).embed_batch(["\x00" * 2000] * 3)
    assert calls == []


@pytest.mark.asyncio
async def test_invalid_answer_retains_valid_usage():
    data = payload()
    data["model"] = "wrong"
    data["usage"] = {"prompt_tokens": 7}
    with pytest.raises(SemanticEmbeddingError) as caught:
        await provider(lambda _: response(data)).embed("x")
    assert caught.value.usage == ({"prompt_tokens": 7},)


@pytest.mark.asyncio
async def test_fixed_client_configuration(monkeypatch):
    real_client = httpx.AsyncClient

    def checked(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        assert kwargs["timeout"].connect == 2
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", checked)
    await provider(lambda _: response(payload())).embed("x")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", None, "bad\nheader"])
async def test_secret_unavailable_zero_attempts(value):
    with pytest.raises(SemanticEmbeddingError, match="SECRET_UNAVAILABLE") as caught:
        await provider(lambda _: pytest.fail("network"), lambda: value).embed("x")
    assert caught.value.sent_requests == 0
