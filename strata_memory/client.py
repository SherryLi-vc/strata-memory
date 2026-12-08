"""Async Python client for the three-tool project memory interface."""

from __future__ import annotations

import asyncio
import math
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
        return await self._call("strata_get", {"memory_id": memory_id})

    async def list_tools(self):
        try:
            response = await self._request("list_tools")
            return [tool.name for tool in response.tools]
        except Exception:
            raise StrataRemoteError("TRANSPORT_ERROR") from None
