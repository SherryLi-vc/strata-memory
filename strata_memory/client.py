"""Async Python client for the three-tool project memory interface."""

from __future__ import annotations

import asyncio
import json
import math
import re
from contextlib import AsyncExitStack
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .remote.facade import ERRORS, RETRYABLE


class StrataRemoteError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS.get(code, "The remote request could not be completed."))


_ANNOTATION_KINDS = frozenset({"document", "issue_comment", "manual", "conversation", "other"})
_GET_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _annotation_text(value, limit):
    """A non-blank plain str of at most ``limit`` characters that is valid UTF-8; never altered."""
    if type(value) is not str or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False  # a lone surrogate is not UTF-8 text
    return True


def _get_metadata_valid(data):
    """UX-LEGACY-55: every present annotation field of a get success matches the data contract.

    Boundary: ``reason`` is null or non-blank text <= 4000; ``source`` is null or exactly
    {kind, ref} with a known kind and a non-blank ref <= 512; ``source_trust`` is exactly
    caller_asserted or unknown; ``source_verification`` is exactly not_checked;
    ``source_revision`` is null or an untrimmed lower-case full hex revision of 40 or 64
    characters, and a non-null revision needs an explicit caller_asserted trust and a
    not_checked verification. Absent fields belong to an older server and stay valid.
    Legitimate whitespace inside text is kept; nothing is trimmed, inferred or promoted.
    Every object key, at the top level and inside ``source``, must be a plain built-in str:
    a str subclass hashes like its text and would otherwise pass the membership checks.
    """
    # D55: keys are checked before any membership test so an overloaded str subclass cannot pose as a field name.
    if type(data) is not dict or not all(type(key) is str for key in data):
        return False
    if "reason" in data and data["reason"] is not None and not _annotation_text(data["reason"], 4000):
        return False
    if "source" in data:
        source = data["source"]
        # Types are checked before membership so an unhashable or overloaded value cannot raise.
        if source is not None and (
            type(source) is not dict
            or not all(type(key) is str for key in source)
            or set(source) != {"kind", "ref"}
            or type(source["kind"]) is not str
            or source["kind"] not in _ANNOTATION_KINDS
            or not _annotation_text(source["ref"], 512)
        ):
            return False
    if "source_trust" in data and (
        type(data["source_trust"]) is not str or data["source_trust"] not in ("caller_asserted", "unknown")
    ):
        return False
    if "source_verification" in data and (
        type(data["source_verification"]) is not str or data["source_verification"] != "not_checked"
    ):
        return False
    if "source_revision" in data:
        revision = data["source_revision"]
        if revision is not None and (
            type(revision) is not str
            or _GET_REVISION.fullmatch(revision) is None
            or data.get("source_trust") != "caller_asserted"
            or data.get("source_verification") != "not_checked"
        ):
            return False
    return True


class StrataClient:
    def __init__(self, url, token, *, timeout=30, max_attempts=1):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"})
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Use HTTPS or a loopback HTTP URL without credentials, query or fragment")
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 256
            or any(ord(c) < 33 or ord(c) > 126 for c in token)
        ):
            raise ValueError("Invalid credential")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Timeout must be positive and finite")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
            raise ValueError("max_attempts must be 1 to 3")
        self.url, self._token, self.timeout, self.max_attempts = url, token, timeout, max_attempts
        self._task = None
        self._closed = True

    async def __aenter__(self):
        if self._task is not None:
            raise RuntimeError("Client is already open")
        self._queue = asyncio.Queue(maxsize=8)
        self._ready = asyncio.get_running_loop().create_future()
        self._closed = False
        self._task = asyncio.create_task(self._connection())
        try:
            await self._ready
            return self
        except BaseException:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
            raise

    @staticmethod
    def _fail(future):
        if not future.done():
            future.set_exception(StrataRemoteError("TRANSPORT_ERROR"))

    async def _connection(self):
        current = None
        try:
            async with AsyncExitStack() as stack:
                http = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers={"Authorization": "Bearer " + self._token},
                        timeout=self.timeout,
                        trust_env=False,
                        follow_redirects=False,
                    )
                )
                streams = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
                session = await stack.enter_async_context(
                    ClientSession(streams[0], streams[1], read_timeout_seconds=timedelta(seconds=self.timeout))
                )
                await session.initialize()
                if not self._ready.done():
                    self._ready.set_result(None)
                while True:
                    item = await self._queue.get()
                    if item is None:
                        break
                    method, args, current = item
                    if current.cancelled():
                        current = None
                        continue
                    response = await getattr(session, method)(*args)
                    if not current.done():
                        current.set_result(response)
                    current = None
        except (Exception, asyncio.CancelledError):
            # SDK internal cancellation stays inside this connection task. User
            # cancellation remains attached to the public caller's own future.
            pass
        finally:
            self._closed = True
            self._fail(self._ready)
            if current is not None:
                self._fail(current)
            self._drain()

    def _drain(self):
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not None:
                self._fail(item[2])

    async def __aexit__(self, exc_type, exc, tb):
        self._closed = True
        self._drain()
        if self._task is not None:
            if not self._task.done():
                self._queue.put_nowait(None)
            await asyncio.shield(self._task)
            self._task = None

    async def _request(self, method, *args):
        if self._closed or self._task is None or self._task.done():
            raise StrataRemoteError("TRANSPORT_ERROR")
        future = asyncio.get_running_loop().create_future()
        try:
            self._queue.put_nowait((method, args, future))
        except asyncio.QueueFull:
            raise StrataRemoteError("CLIENT_BUSY") from None
        return await future

    async def _call(self, name, args):
        for attempt in range(self.max_attempts):
            try:
                response = await self._request("call_tool", name, args)
            except Exception:
                raise StrataRemoteError("TRANSPORT_ERROR") from None
            data = response.structuredContent
            if (
                not isinstance(data, dict)
                or data.get("schema_version") != "1.0"
                or not isinstance(data.get("request_id"), str)
            ):
                raise StrataRemoteError("INVALID_RESPONSE")
            if response.isError:
                error = data.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                if code not in ERRORS:
                    raise StrataRemoteError("INVALID_RESPONSE")
                if code in RETRYABLE and attempt + 1 < self.max_attempts:
                    await asyncio.sleep(0.05 * (2**attempt))
                    continue
                raise StrataRemoteError(code)
            required = {
                "strata_remember": ("memory_id", str),
                "strata_get": ("memory_id", str),
                "strata_recall": ("memories", list),
            }[name]
            if "error" in data or not isinstance(data.get(required[0]), required[1]):
                raise StrataRemoteError("INVALID_RESPONSE")
            return data

    async def remember(self, **payload):
        return await self._call("strata_remember", payload)

    async def recall(self, query, *, limit=5, include_history=False):
        return await self._call("strata_recall", dict(query=query, limit=limit, include_history=include_history))

    async def get(self, memory_id):
        # UX-GET-41: bind the reply to the exact identifier the caller asked for. The local
        # name is taken before the await; a plain str is immutable, so neither a service nor
        # a later mutation can redirect the comparison, and a str subclass (which may override
        # __eq__) is not a plain identifier. Server errors and retries stay in _call.
        requested = memory_id
        data = await self._call("strata_get", {"memory_id": requested})
        status = data.get("status")
        # UX-LEGACY-55: the annotation metadata (reason, source, source_trust,
        # source_verification, source_revision) is checked only after the identity above holds.
        if (
            type(requested) is not str
            or not requested
            or type(data.get("request_id")) is not str
            or not data["request_id"]
            or type(status) is not str
            or status not in ("active", "archived")
            or type(data.get("memory_id")) is not str
            or data["memory_id"] != requested
            or not _get_metadata_valid(data)
        ):
            # Another memory, a malformed identity or a forged success is never returned or retried.
            raise StrataRemoteError("INVALID_RESPONSE")
        return data

    async def list_tools(self):
        try:
            response = await self._request("list_tools")
            return [tool.name for tool in response.tools]
        except Exception:
            raise StrataRemoteError("TRANSPORT_ERROR") from None


# UX-REST-39: opt-in REST projection of the same three contracts for one
# attempt against a synthetic loopback server. Only the exact origin below is
# ever contacted: no paths, proxies, environment, redirects or other hosts.
_REST_ORIGIN = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})")
_REST_OPERATIONS = {
    # operation: (matching facade tool, required success field, accepted statuses)
    "remember": ("strata_remember", "memory_id", ("ok",)),
    "recall": ("strata_recall", "memories", ("ok",)),
    "get": ("strata_get", "memory_id", ("active", "archived")),
}
_REST_BODY_LIMIT = 1024 * 1024
_REST_READY_MODES = ("lexical_bm25", "local_e5_v1")


class _InvalidRestArgument(StrataRemoteError, ValueError):
    """Bad caller input: the INVALID_ARGUMENT code, raised like StrataClient's ValueError."""


def _rest_finite(value):
    """math.isfinite for int or float, returning False (not raising) for ints too large."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_REST_DEPTH_LIMIT = 128


def _rest_body(arguments):
    """Bound the actual wire representation before allocating an HTTP client.

    A shared Python container can expand into many separate JSON values.
    Count the emitted bytes and delimiters in one pass, including those from
    custom iterators. Brackets in strings do not open containers.
    """
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
    body = bytearray()
    depth = 0
    quoted = escaped = False
    for chunk in encoder.iterencode(arguments):
        remaining = _REST_BODY_LIMIT - len(body)
        if len(chunk) > remaining:
            raise ValueError
        data = chunk.encode("utf-8")
        if len(data) > remaining:
            raise ValueError
        for char in chunk:
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted:
                if char in "[{":
                    depth += 1
                    if depth > _REST_DEPTH_LIMIT:
                        raise ValueError
                elif char in "]}":
                    depth -= 1
                    if depth < 0:
                        raise ValueError
        body.extend(data)
    # Some list subclasses report a nonzero length but yield no items.
    # On older encoders this can emit a closing bracket without its opener.
    if depth or quoted or escaped:
        raise ValueError
    return bytes(body)


def _rest_json(text):
    """Strict JSON: duplicate keys, non-finite constants and float overflow fail closed."""

    def pairs(items):
        data = {}
        for key, value in items:
            if key in data:
                raise ValueError("duplicate key")
            data[key] = value
        return data

    def constant(name):
        raise ValueError("non-finite")

    def floating(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("overflow")
        return value

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant, parse_float=floating)


def _rest_reply(raw, content_type, operation):
    """Validate one 200 reply; only constant errors leave this function."""
    media, _, parameters = content_type.partition(";")
    options = {piece.strip().lower() for piece in parameters.split(",") if piece.strip()}
    if media.strip().lower() != "application/json" or not options <= {"charset=utf-8"}:
        raise StrataRemoteError("INVALID_RESPONSE")
    try:
        # Strict UTF-8 first, so a BOM or invalid byte never reaches the parser.
        data = _rest_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise StrataRemoteError("INVALID_RESPONSE") from None
    if type(data) is not dict:
        raise StrataRemoteError("INVALID_RESPONSE")
    if operation == "ready":
        if set(data) != {"status", "retrieval_mode"} or data["status"] != "ready":
            raise StrataRemoteError("INVALID_RESPONSE")
        if type(data["retrieval_mode"]) is not str or data["retrieval_mode"] not in _REST_READY_MODES:
            raise StrataRemoteError("INVALID_RESPONSE")
        return {"status": "ready", "retrieval_mode": data["retrieval_mode"]}
    if data.get("schema_version") != "1.0" or type(data.get("request_id")) is not str or not data["request_id"]:
        raise StrataRemoteError("INVALID_RESPONSE")
    if data.get("status") == "error":
        error = data.get("error")
        code = error.get("code") if type(error) is dict else None
        if type(code) is not str or code not in ERRORS:
            raise StrataRemoteError("INVALID_RESPONSE")
        raise StrataRemoteError(code)
    _, field, statuses = _REST_OPERATIONS[operation]
    expected = str if field == "memory_id" else list
    if (
        "error" in data
        or data.get("status") not in statuses
        or type(data.get(field)) is not expected
        or (expected is str and not data[field])
    ):
        raise StrataRemoteError("INVALID_RESPONSE")
    return data


async def _rest_exchange(client, method, url, body, operation):
    """One request; the body is streamed and bounded before anything is parsed."""
    headers = {"Content-Type": "application/json"} if body is not None else {}
    async with client.stream(method, url, content=body, headers=headers) as response:
        status = response.status_code
        if status != 200:
            raise StrataRemoteError(
                {429: "RATE_LIMITED", 401: "UNAUTHENTICATED", 403: "FORBIDDEN", 503: "TEMPORARY_UNAVAILABLE"}.get(
                    status, "INVALID_RESPONSE"
                )
            )
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        length = response.headers.get("content-length")
        # Content-Length must be plain ASCII digits of at most the bound's own width; a
        # longer or non-ASCII value (e.g. "²", which str.isdigit() accepts) is rejected
        # before int() can raise, so no built-in error ever leaves this function.
        length_ok = length is None or (
            length.isascii() and length.isdigit() and len(length) <= 7 and int(length) <= _REST_BODY_LIMIT
        )
        if encoding != "identity" or not length_ok:
            raise StrataRemoteError("INVALID_RESPONSE")
        chunks, size = [], 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > _REST_BODY_LIMIT:
                raise StrataRemoteError("INVALID_RESPONSE")
            chunks.append(chunk)
        return _rest_reply(b"".join(chunks), response.headers.get("content-type", ""), operation)


async def local_rest(origin, token, operation, arguments=None, *, timeout=10):
    """Call the opt-in loopback REST projection once and validate its reply.

    Boundary: the destination is exactly ``http://127.0.0.1:PORT`` with a canonical
    port; ``operation`` is a plain ``"ready"`` (``GET /readyz``) or one of
    remember/recall/get (``POST /v1/<operation>`` with a plain dict). Caller input
    errors raise INVALID_ARGUMENT; every transport or reply failure is a constant
    StrataRemoteError with no cause attached. Nothing is retried.
    """
    # fullmatch, not match("$"): "$" also accepts a final newline, which is not the exact origin.
    match = _REST_ORIGIN.fullmatch(origin) if type(origin) is str else None
    if match is None or int(match.group(1)) > 65535:
        raise _InvalidRestArgument("INVALID_ARGUMENT")
    if type(token) is not str or not token or len(token) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise _InvalidRestArgument("INVALID_ARGUMENT")
    # math.isfinite raises OverflowError for ints beyond float range; that is still bad input.
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not _rest_finite(timeout) or timeout <= 0:
        raise _InvalidRestArgument("INVALID_ARGUMENT")
    if type(operation) is not str:
        raise _InvalidRestArgument("INVALID_ARGUMENT")
    if operation == "ready":
        if arguments is not None:
            raise _InvalidRestArgument("INVALID_ARGUMENT")
        method, url, body = "GET", "/readyz", None
    elif operation in _REST_OPERATIONS:
        if type(arguments) is not dict:
            raise _InvalidRestArgument("INVALID_ARGUMENT")
        # UX-GET-41: a get is bound to the exact plain id requested. It is read from the
        # caller's own dict before any await or encoding, so a later mutation of that dict
        # cannot change what the reply is compared against.
        requested = arguments.get("memory_id") if operation == "get" else None
        try:
            body = _rest_body(arguments)
        except Exception:  # Container subclasses may raise errors containing private input.
            raise _InvalidRestArgument("INVALID_ARGUMENT") from None
        method, url = "POST", "/v1/" + operation
    else:
        raise _InvalidRestArgument("INVALID_ARGUMENT")
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                headers={
                    "Authorization": "Bearer " + token,
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                data = await _rest_exchange(client, method, "http://127.0.0.1:" + match.group(1) + url, body, operation)
    except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError, OSError):
        raise StrataRemoteError("TRANSPORT_ERROR") from None
    if operation == "get" and (
        type(requested) is not str
        or not requested
        or type(data.get("request_id")) is not str
        or not data["request_id"]
        or type(data.get("status")) is not str
        or data["status"] not in ("active", "archived")
        or type(data.get("memory_id")) is not str
        or data["memory_id"] != requested
        or not _get_metadata_valid(data)  # UX-LEGACY-55: after the identity, as in StrataClient.get
    ):
        # UX-GET-41: a success for another or malformed identity is never returned or retried.
        raise StrataRemoteError("INVALID_RESPONSE")
    return data
