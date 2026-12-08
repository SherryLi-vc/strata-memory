"""Strict RS1-P embedding ABI. Private, opt-in; not registered in the factory.

No secret lookup or grant creation occurs here. The future public caller must
authorize dispatch independently. Tests inject a transport and synthetic token.
"""

from __future__ import annotations

import asyncio
import json
import zlib
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from ..intelligence.providers.remote_semantic import unit_vector
from .base import EmbeddingProvider

ENDPOINT = "https://api.siliconflow.cn/v1/embeddings"
MODEL = "BAAI/bge-m3"
RESPONSE_LIMIT = 1048576


class SemanticEmbeddingError(ValueError):
    """Fixed safe code, with independent usage observations; never response text."""

    def __init__(self, code: str, *, sent_requests: int = 0, usage: tuple = ()):
        super().__init__(code)
        self.code = code
        self.sent_requests = sent_requests
        self.usage = usage


@dataclass(frozen=True)
class EmbeddingBatch:
    vectors: list[list[float]]
    usage: tuple[dict[str, int] | None, ...]
    sent_requests: int


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite")


def _usage(data) -> dict[str, int] | None:
    value = data.get("usage") if type(data) is dict else None
    if type(value) is not dict:
        return None
    result = {key: value[key] for key in ("prompt_tokens", "total_tokens") if key in value}
    if not result or any(type(n) is not int or n < 0 for n in result.values()):
        return None
    return result


def _vectors(data, count: int) -> list[list[float]]:
    if type(data) is not dict or data.get("model") != MODEL:
        raise ValueError("invalid")
    rows = data.get("data")
    if type(rows) is not list or len(rows) != count:
        raise ValueError("invalid")
    by_index = {}
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid")
        index, vector = row.get("index"), row.get("embedding")
        if type(index) is not int or not 0 <= index < count or index in by_index:
            raise ValueError("invalid")
        unit_vector(vector)  # Validate norm safely; do not alter/truncate provider values.
        by_index[index] = vector
    return [by_index[i] for i in range(count)]


async def _read_limited(response: httpx.Response) -> bytes:
    # Already-buffered responses occur in MockTransport; real streams use raw
    # chunks and bounded inflate, so a gzip bomb cannot allocate its full body.
    if response.is_stream_consumed:
        body = response.content
        if len(body) > RESPONSE_LIMIT:
            raise ValueError("limit")
        return body
    encoding = response.headers.get("content-encoding", "identity").lower()
    if encoding not in ("identity", "gzip"):
        raise ValueError("encoding")
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    async for chunk in response.aiter_raw():
        if inflater is not None:
            chunk = inflater.decompress(chunk, RESPONSE_LIMIT + 1 - len(body))
        body.extend(chunk)
        if len(body) > RESPONSE_LIMIT:
            raise ValueError("limit")
        if inflater is not None and (inflater.unconsumed_tail or inflater.unused_data):
            raise ValueError("limit_or_trailing_stream")
    if inflater is not None and not inflater.eof:
        raise ValueError("truncated")
    return bytes(body)


def _requests(texts: list[str]) -> list[bytes]:
    try:
        if type(texts) is not list or not 1 <= len(texts) <= 32:
            raise ValueError("limit")
        if any(type(text) is not str or not 1 <= len(text) <= 2000 for text in texts):
            raise ValueError("limit")
        if sum(len(text.encode("utf-8")) for text in texts) > 32768:
            raise ValueError("limit")
        bodies = [
            json.dumps(
                {"model": MODEL, "input": texts[i : i + 16], "encoding_format": "float"},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            for i in range(0, len(texts), 16)
        ]
        if any(len(body) > 32768 for body in bodies):
            raise ValueError("limit")
        return bodies
    except (ValueError, UnicodeError):
        raise SemanticEmbeddingError("INPUT_LIMIT") from None


class SiliconFlowSemanticProvider(EmbeddingProvider):
    def __init__(self, secret_resolver: Callable[[], str], *, transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(MODEL, ENDPOINT, "", 1024)
        self._secret_resolver = secret_resolver
        self._transport = transport

    async def close(self) -> None:
        """Clients belong to individual calls and always close in their context."""

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return (await self.embed_batch_observed(texts)).vectors

    async def embed_batch_observed(self, texts: list[str]) -> EmbeddingBatch:
        bodies = _requests(texts)  # Validate ALL batches before secret/IO.
        count = len(texts)
        observations = []
        vectors = []
        sent = 0
        try:
            async with asyncio.timeout(10):
                try:
                    secret = self._secret_resolver()
                    if (
                        type(secret) is not str
                        or not secret
                        or not secret.isascii()
                        or any(c.isspace() for c in secret)
                    ):
                        raise ValueError("secret")
                except Exception:
                    raise SemanticEmbeddingError("SECRET_UNAVAILABLE") from None
                async with httpx.AsyncClient(
                    transport=self._transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(10, connect=2),
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Content-Type": "application/json",
                        "Accept-Encoding": "gzip, identity",
                    },
                ) as client:
                    for i, body in enumerate(bodies):
                        sent += 1  # Attempt, not proof of provider receipt or billing.
                        async with client.stream("POST", ENDPOINT, content=body) as response:
                            if response.status_code != 200:
                                code = "EMBEDDING_AUTH" if response.status_code in (401, 403) else "EMBEDDING_HTTP"
                                raise SemanticEmbeddingError(code)
                            try:
                                raw = await _read_limited(response)
                                data = json.loads(
                                    raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant
                                )
                                observations.append(_usage(data))
                                vectors.extend(_vectors(data, min(16, count - i * 16)))
                            except (ValueError, TypeError, OverflowError, RecursionError, zlib.error):
                                raise SemanticEmbeddingError("EMBEDDING_INVALID") from None
            return EmbeddingBatch(vectors, tuple(observations), sent)
        except SemanticEmbeddingError as exc:
            raise SemanticEmbeddingError(exc.code, sent_requests=sent, usage=tuple(observations)) from None
        except (TimeoutError, httpx.TimeoutException):
            raise SemanticEmbeddingError("EMBEDDING_TIMEOUT", sent_requests=sent, usage=tuple(observations)) from None
        except httpx.HTTPError:
            raise SemanticEmbeddingError("EMBEDDING_TRANSPORT", sent_requests=sent, usage=tuple(observations)) from None
