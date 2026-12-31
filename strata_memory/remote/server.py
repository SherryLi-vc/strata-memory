"""Stateless MCP HTTP with a bounded, authenticated project boundary."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response

from ..application.project_memory import ProjectMemoryService
from ..governance import ToolError
from ..governance.project_access import ProjectAccessRegistry
from ..storage.project_state import IDENTITY_FIELDS
from .contracts import SCHEMAS, tools
from .delivery import ReadDelivery
from .facade import MemoryFacade

logger = logging.getLogger("strata.remote")
METHODS = {"initialize", "notifications/initialized", "notifications/cancelled", "ping", "tools/list", "tools/call"}


@dataclass(frozen=True)
class RemoteSettings:
    allowed_hosts: tuple[str, ...] = ("127.0.0.1:8765", "localhost:8765")
    allowed_origins: tuple[str, ...] = ()
    max_body_bytes: int = 65536
    body_timeout: float = 5
    max_concurrency: int = 8
    requests_per_window: int = 60
    window_seconds: float = 60
    max_rate_bindings: int = 1024
    local_rest: bool = False

    def __post_init__(self):
        if type(self.local_rest) is not bool:
            raise ValueError("local_rest must be a boolean")
        if not self.allowed_hosts or "*" in "".join(self.allowed_hosts):
            raise ValueError("Explicit Host values are required")
        if "*" in "".join(self.allowed_origins):
            raise ValueError("Origins must be explicit")
        if any(
            value <= 0
            for value in (
                self.max_body_bytes,
                self.body_timeout,
                self.max_concurrency,
                self.requests_per_window,
                self.window_seconds,
                self.max_rate_bindings,
            )
        ):
            raise ValueError("Limits must be positive")


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate key")
        data[key] = value
    return data


def _constant(_):
    raise ValueError("Non-JSON number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _json_object(body):
    raw = json.loads(
        body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant, parse_float=_finite_float
    )
    if type(raw) is not dict:
        raise ValueError("JSON object required")
    return raw


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class _RememberDelivery:
    """One request-local acknowledgement, bound before SDK serialization."""

    def __init__(self, rpc_id, binding):
        self.rpc_id = rpc_id
        self.binding = binding
        self.projection = None
        self.used = False

    def bind(self, result):
        if self.projection is not None:
            raise ValueError
        self.error = result.isError
        self.projection = _canonical_json(result.model_dump(mode="json", by_alias=True, exclude_none=True))

    def release(self, registry, token, envelope):
        if self.used:
            raise ValueError
        self.used = True
        if (
            set(envelope) != {"jsonrpc", "id", "result"}
            or envelope["jsonrpc"] != "2.0"
            or type(envelope["id"]) is not type(self.rpc_id)
            or envelope["id"] != self.rpc_id
            or _canonical_json(envelope["result"]) != self.projection
        ):
            raise ValueError
        # Constant facade errors remain tool results. A committed success still
        # requires a fresh grant against the originally authenticated project.
        if self.error:
            return
        current = registry.authorize(token, "remember")
        if any(current.get(key) != self.binding.get(key) for key in (*IDENTITY_FIELDS, "palace")):
            raise ValueError


class RemoteApp:
    def __init__(self, registry, settings, *, local_semantic=None):
        self.registry, self.settings = registry, settings
        self.service = ProjectMemoryService(registry, local_semantic=local_semantic)
        self.facade = MemoryFacade(self.service)
        self.active = self.workers = 0
        self.accepting = False
        self.rates = {}
        self.limiter = anyio.CapacityLimiter(settings.max_concurrency)
        server = Server("strata-memory-remote")

        @server.list_tools()
        async def list_tools():
            return tools()

        @server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            # Request metadata travels with the SDK message. ContextVars from the
            # HTTP caller need not propagate to the manager's long-lived task group.
            scope = server.request_context.request.scope
            started = time.monotonic()
            delivery = scope.get("strata.delivery")
            result = await self._worker(
                lambda: asyncio.run(
                    self.facade.call(
                        scope["strata.token"],
                        name,
                        arguments,
                        request_id=scope["strata.request_id"],
                        _delivery=delivery,
                    )
                )
            )
            if delivery is not None:
                delivery.bind(result)
            logger.info(
                json.dumps(
                    {
                        "request_id": scope["strata.request_id"],
                        "binding_id": scope["strata.binding_id"],
                        "stage": "projection" if delivery is not None else "tool",
                        "operation": name if name in {"strata_remember", "strata_recall", "strata_get"} else "unknown",
                        "code": result.structuredContent.get("error", {}).get("code", "OK"),
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    }
                )
            )
            return result

        self.manager = StreamableHTTPSessionManager(
            server,
            stateless=True,
            json_response=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=list(settings.allowed_hosts),
                allowed_origins=list(settings.allowed_origins),
            ),
        )
        self.lifecycle = Starlette(lifespan=self._starlette_lifespan)

    @asynccontextmanager
    async def _starlette_lifespan(self, app):
        async with self.lifespan():
            yield

    @asynccontextmanager
    async def lifespan(self):
        async with self.manager.run():
            self.accepting = True
            try:
                yield
            finally:
                self.accepting = False
                # A disconnected caller may leave a committed write. Keep capacity
                # held until the worker exits and drain before SDK cancellation.
                with anyio.CancelScope(shield=True):
                    while self.active or self.workers:
                        await anyio.sleep(0.01)

    async def _worker(self, fn):
        self.workers += 1
        try:
            with anyio.CancelScope(shield=True):
                return await anyio.to_thread.run_sync(fn, abandon_on_cancel=False, limiter=self.limiter)
        finally:
            self.workers -= 1

    async def _reply(self, scope, receive, send, status, code, request_id):
        headers = {"Retry-After": str(max(1, int(self.settings.window_seconds)))} if status in (429, 503) else {}
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        await JSONResponse({"error": code, "request_id": request_id}, status_code=status, headers=headers)(
            scope, receive, send
        )

    def _rate(self, binding_id):
        now = time.monotonic()
        self.rates = {key: value for key, value in self.rates.items() if now - value[0] < self.settings.window_seconds}
        if binding_id not in self.rates:
            if len(self.rates) >= self.settings.max_rate_bindings:
                return 503
            self.rates[binding_id] = (now, 0)
        start, count = self.rates[binding_id]
        if count >= self.settings.requests_per_window:
            return 429
        self.rates[binding_id] = (start, count + 1)
        return None

    def _local_operation(self, scope, path):
        """Recognize only direct literal-loopback requests; aliases stay unknown paths."""
        if not self.settings.local_rest or path not in {"/v1/remember", "/v1/recall", "/v1/get"}:
            return None
        raw_path = scope.get("raw_path")
        if raw_path is not None and raw_path != path.encode("ascii"):
            return None
        for key in ("client", "server"):
            endpoint = scope.get(key)
            if not isinstance(endpoint, (tuple, list)) or not endpoint or endpoint[0] not in {"127.0.0.1", "::1"}:
                return None
        return path.removeprefix("/v1/")

    @staticmethod
    def _json_content_type(value):
        if value is None:
            return False
        media, *parameters = value.split(";")
        if media.strip().lower() != "application/json" or len(parameters) > 1:
            return False
        if not parameters:
            return True
        key, separator, parameter = parameters[0].partition("=")
        return bool(separator) and key.strip().lower() == "charset" and parameter.strip().lower() == "utf-8"

    async def _local_rest(self, scope, receive, send, reject, token, binding, request_id, operation, headers, body):
        """Project one facade result without emitting any private bytes before authorization."""
        name = "strata_" + operation

        def audit(status):
            logger.info(
                json.dumps(
                    {
                        "request_id": request_id,
                        "binding_id": binding["binding_id"],
                        "operation": operation,
                        "status": status,
                    }
                )
            )

        if not self._json_content_type(headers.get(b"content-type")):
            audit(400)
            return await reject(400, "INVALID_REQUEST")
        try:
            arguments = _json_object(body)
        except Exception:
            audit(400)
            return await reject(400, "INVALID_REQUEST")

        delivery = ReadDelivery(operation, request_id) if operation in {"recall", "get"} else None
        try:
            tool_result = await self._worker(
                lambda: asyncio.run(
                    self.facade.call(
                        token,
                        name,
                        arguments,
                        request_id=request_id,
                        _delivery=delivery,
                    )
                )
            )
            if delivery is not None:
                delivery.bind(tool_result)
            response = json.dumps(
                tool_result.structuredContent, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
            if len(response) > 1048576:
                raise ValueError
            # The release digest covers the actual final JSON projection, not a
            # second serialization or the raw service result.
            projected = tool_result.model_dump(mode="json", by_alias=True, exclude_none=True)
            projected["structuredContent"] = _json_object(response)
            envelope = {"jsonrpc": "2.0", "id": request_id, "result": projected}
            if delivery is not None:
                await self._worker(lambda: delivery.release(self.registry, token, envelope))
            elif tool_result.structuredContent.get("status") == "ok":
                current = await self._worker(lambda: self.registry.authorize(token, "remember"))
                if any(current.get(key) != binding.get(key) for key in (*IDENTITY_FIELDS, "palace")):
                    raise ValueError
        except ToolError as exc:
            status = 403 if exc.code == "FORBIDDEN" else 401 if exc.code == "UNAUTHENTICATED" else 503
            audit(status)
            return await reject(
                status,
                "FORBIDDEN" if status == 403 else "UNAUTHENTICATED" if status == 401 else "TEMPORARY_UNAVAILABLE",
            )
        except PermissionError:
            audit(403)
            return await reject(403, "FORBIDDEN")
        except Exception:
            audit(503)
            return await reject(503, "TEMPORARY_UNAVAILABLE")
        audit(200)
        return await Response(response, media_type="application/json")(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.lifecycle(scope, receive, send)
        if scope["type"] != "http":
            return
        downstream = send

        async def send(event):
            if event["type"] == "http.response.start":
                headers = [(k, v) for k, v in event.get("headers", ()) if k.lower() != b"cache-control"]
                event = dict(event, headers=[*headers, (b"cache-control", b"no-store")])
            await downstream(event)

        request_id = str(uuid4())

        async def reject(status, code):
            await self._reply(scope, receive, send, status, code, request_id)

        headers = {}
        for key, value in scope["headers"]:
            key = key.lower()
            if key in headers and key in {
                b"authorization",
                b"host",
                b"origin",
                b"content-length",
                b"content-type",
                b"content-encoding",
                b"mcp-session-id",
            }:
                return await reject(400, "INVALID_HEADERS")
            headers[key] = value.decode("latin1")
        if headers.get(b"host") not in self.settings.allowed_hosts:
            return await reject(421, "INVALID_HOST")
        if b"origin" in headers and headers[b"origin"] not in self.settings.allowed_origins:
            return await reject(403, "INVALID_ORIGIN")
        if scope.get("query_string") or b"mcp-session-id" in headers:
            return await reject(400, "INVALID_REQUEST")
        if headers.get(b"content-encoding", "identity").lower() != "identity":
            return await reject(415, "UNSUPPORTED_ENCODING")
        path, method = scope["path"], scope["method"]
        operation = self._local_operation(scope, path)
        if path == "/healthz" and method == "GET":
            return await JSONResponse({"status": "alive"})(scope, receive, send)
        if path not in {"/mcp", "/readyz"} and operation is None:
            return await reject(404, "NOT_FOUND")
        if not self.accepting or self.active >= self.settings.max_concurrency:
            return await reject(503, "TEMPORARY_UNAVAILABLE")
        self.active += 1
        try:
            authorization = headers.get(b"authorization", "")
            if not authorization.startswith("Bearer "):
                return await reject(401, "UNAUTHENTICATED")
            token = authorization[7:]
            try:
                binding = await self._worker(lambda: self.registry.authenticate(token))
            except ToolError:
                return await reject(401, "UNAUTHENTICATED")
            except Exception:
                return await reject(503, "TEMPORARY_UNAVAILABLE")
            limited = self._rate(binding["binding_id"])
            if limited:
                return await reject(limited, "RATE_LIMITED" if limited == 429 else "TEMPORARY_UNAVAILABLE")
            if path == "/readyz":
                if method != "GET":
                    return await reject(405, "METHOD_NOT_ALLOWED")
                permissions = set(binding["allowed_ops"]) & {"get", "recall", "remember"}
                if not permissions:
                    return await reject(403, "FORBIDDEN")
                try:
                    await self._worker(lambda: self.service._context(token, sorted(permissions)[0]))
                except Exception:
                    return await reject(503, "TEMPORARY_UNAVAILABLE")
                mode = "local_e5_v1" if self.service.local_semantic is not None else "lexical_bm25"
                return await JSONResponse({"status": "ready", "retrieval_mode": mode})(scope, receive, send)
            if method == "GET":
                return await reject(405, "METHOD_NOT_ALLOWED")
            if method != "POST":
                return await reject(405, "METHOD_NOT_ALLOWED")
            try:
                length = int(headers.get(b"content-length", "0"))
                if length < 0:
                    raise ValueError()
            except ValueError:
                return await reject(400, "INVALID_REQUEST")
            if length > self.settings.max_body_bytes:
                return await reject(413, "BODY_TOO_LARGE")
            body = bytearray()
            try:
                with anyio.fail_after(self.settings.body_timeout):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        body.extend(message.get("body", b""))
                        if len(body) > self.settings.max_body_bytes:
                            return await reject(413, "BODY_TOO_LARGE")
                        if not message.get("more_body"):
                            break
            except TimeoutError:
                return await reject(408, "BODY_TIMEOUT")
            if operation is not None:
                return await self._local_rest(
                    scope,
                    receive,
                    send,
                    reject,
                    token,
                    binding,
                    request_id,
                    operation,
                    headers,
                    bytes(body),
                )
            try:
                raw = json.loads(body, object_pairs_hook=_unique, parse_constant=_constant)
                types.JSONRPCMessage.model_validate(raw)
                if raw.get("method") not in METHODS:
                    raise ValueError()
                if "id" in raw:
                    types.ClientRequest.model_validate(raw)
                    # SDK warns with raw unknown names before invoking our handler.
                    if raw["method"] == "tools/call" and raw["params"]["name"] not in SCHEMAS:
                        raise ValueError()
                else:
                    types.ClientNotification.model_validate(raw)
            except Exception:
                return await reject(400, "INVALID_REQUEST")
            scope = dict(
                scope,
                **{"strata.token": token, "strata.binding_id": binding["binding_id"], "strata.request_id": request_id},
            )
            delivered = False

            async def replay():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            name = raw["params"]["name"] if raw.get("method") == "tools/call" else None
            if name not in {"strata_remember", "strata_recall", "strata_get"}:
                return await self.manager.handle_request(scope, replay, send)

            # Hold both headers and body until the exact serialized SDK result
            # is authorized. Never stream a prefix for a subsequently denied call.
            if name == "strata_remember":
                delivery = _RememberDelivery(raw["id"], binding)
            else:
                delivery = ReadDelivery(name.removeprefix("strata_"), raw["id"])
            scope["strata.delivery"] = delivery
            start = None
            response = bytearray()
            complete = False

            async def capture(event):
                nonlocal start, complete
                if event["type"] == "http.response.start" and start is None:
                    start = event
                elif event["type"] == "http.response.body" and start and not complete:
                    data = event.get("body", b"")
                    if len(response) + len(data) > 1048576:
                        raise ValueError
                    response.extend(data)
                    complete = not event.get("more_body")
                else:
                    raise ValueError

            try:
                await self.manager.handle_request(scope, replay, capture)
                if not complete or not start:
                    raise ValueError
                if start["status"] == 200:
                    envelope = json.loads(
                        response, object_pairs_hook=_unique, parse_constant=_constant, parse_float=_finite_float
                    )
                    await self._worker(lambda: delivery.release(self.registry, token, envelope))
                elif delivery.projection is not None:
                    raise ValueError
            except ToolError as exc:
                if exc.code == "FORBIDDEN":
                    return await reject(403, "FORBIDDEN")
                return await reject(401, "UNAUTHENTICATED")
            except PermissionError:
                return await reject(403, "FORBIDDEN")
            except Exception:
                return await reject(503, "TEMPORARY_UNAVAILABLE")
            if start["status"] == 200:
                # Rebuild transport headers only from the validated body.
                return await Response(bytes(response), media_type="application/json")(scope, receive, send)
            await send(start)
            await send({"type": "http.response.body", "body": bytes(response)})
        finally:
            self.active -= 1


def create_app(registry, settings=None, *, local_semantic=None):
    return RemoteApp(registry, settings or RemoteSettings(), local_semantic=local_semantic)


def main():
    parser = argparse.ArgumentParser(description="Loopback project memory MCP server")
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--host", choices=["127.0.0.1", "::1", "localhost"], default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--local-e5-dir", type=Path, help="Enable local_e5_v1 with pinned offline assets")
    args = parser.parse_args()
    if not args.registry.is_file() or not 1 <= args.port <= 65535:
        parser.error("An existing registry and a valid port are required")
    import uvicorn

    host = f"[{args.host}]" if ":" in args.host else args.host
    encoder = None
    if args.local_e5_dir is not None:
        from ..embedding.e5 import SYMMETRIC, LocalProjectEncoder

        encoder = LocalProjectEncoder(args.local_e5_dir, model=SYMMETRIC)
    app = create_app(
        ProjectAccessRegistry(args.registry),
        RemoteSettings(allowed_hosts=(f"{host}:{args.port}",)),
        local_semantic=encoder,
    )
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
