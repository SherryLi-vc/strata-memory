import time

import httpx
import pytest

from tests.test_project_memory import env as env
from tests.test_project_memory import payload


@pytest.fixture
def app(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    return create_app(env[1], RemoteSettings(allowed_hosts=("testserver",)))


async def test_http_boundary_auth_host_origin_and_body(app, env):
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as client:
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 401
            client.headers["Authorization"] = "Bearer " + env[2]["a"]
            assert (await client.get("/readyz")).status_code == 200
            for headers, body, status in [
                ({"host": "evil.test"}, "{}", 421),
                ({"origin": "https://evil.test"}, "{}", 403),
                ({"content-encoding": "gzip"}, "{}", 415),
                ({}, '{"jsonrpc":"2.0","id":1,"method":"ping","method":"ping"}', 400),
                ({}, '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"x","arguments":{"n":NaN}}}', 400),
                ({}, "x" * 65537, 413),
                ({"mcp-session-id": "arbitrary"}, "{}", 400),
            ]:
                response = await client.post("/mcp", headers=headers, content=body)
                assert response.status_code == status
            response = await client.post(
                "/mcp", headers=[("Authorization", "Bearer x"), ("Authorization", "Bearer y")], content="{}"
            )
            assert response.status_code == 400
            assert (await client.get("/healthz?token=private")).status_code == 400
            env[1].revoke(env[2]["a"])
            assert (await client.get("/readyz")).status_code == 401


async def test_actual_sdk_over_asgi_and_project_isolation(app, env):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with app.lifespan():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), headers={"Authorization": "Bearer " + env[2]["a"]}
        ) as http:
            async with streamable_http_client("http://testserver/mcp", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    assert {tool.name for tool in (await session.list_tools()).tools} == {
                        "strata_remember",
                        "strata_recall",
                        "strata_get",
                    }
                    result = await session.call_tool("strata_remember", payload())
                    assert not result.isError
                    memory_id = result.structuredContent["memory_id"]
                    result = await session.call_tool("strata_get", {"memory_id": memory_id})
                    assert "amber" in result.structuredContent["fact_claim"]
                    http.headers["Authorization"] = "Bearer " + env[2]["b"]
                    result = await session.call_tool("strata_get", {"memory_id": memory_id})
                    assert result.isError and result.structuredContent["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
                    http.headers["Authorization"] = "Bearer " + env[1].issue_credential(
                        "a", expires_at=time.time() + 300, allowed_ops=["get"]
                    )
                    assert not (await session.call_tool("strata_get", {"memory_id": memory_id})).isError
                    assert (await session.call_tool("strata_remember", payload())).structuredContent["error"][
                        "code"
                    ] == "FORBIDDEN"


async def test_rate_limits_are_binding_scoped(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("testserver",), requests_per_window=1))
    async with app.lifespan():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + env[2]["a"]},
        ) as client:
            assert (await client.get("/readyz")).status_code == 200
            response = await client.get("/readyz")
            assert response.status_code == 429 and response.headers["retry-after"]
            client.headers["Authorization"] = "Bearer " + env[2]["b"]
            assert (await client.get("/readyz")).status_code == 200


async def test_slow_body_and_actual_chunk_limit(env):
    import asyncio

    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("testserver",), body_timeout=0.02, max_body_bytes=64))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"authorization", ("Bearer " + env[2]["a"]).encode())],
    }
    async with app.lifespan():
        messages = []

        async def send(message):
            messages.append(message)

        async def slow():
            await asyncio.sleep(0.1)
            return {"type": "http.request", "body": b"{}"}

        await app(scope, slow, send)
        assert messages[0]["status"] == 408
        messages.clear()

        async def big():
            return {"type": "http.request", "body": b"x" * 65}

        await app(scope, big, send)
        assert messages[0]["status"] == 413


async def test_cancelled_worker_holds_capacity_until_write_finishes(app):
    import threading

    import anyio

    started, release = threading.Event(), threading.Event()
    finished = []

    def work():
        started.set()
        release.wait(2)
        finished.append(True)

    async with app.lifespan():
        async with anyio.create_task_group() as group:
            group.start_soon(app._worker, work)
            while not started.is_set():
                await anyio.sleep(0.001)
            group.cancel_scope.cancel()
            assert app.workers == 1
            release.set()
        assert finished == [True] and app.workers == 0


async def test_max_active_binding_cache_does_not_evict_limits(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("testserver",), max_rate_bindings=1))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as client:
            assert (await client.get("/readyz", headers={"Authorization": "Bearer " + env[2]["a"]})).status_code == 200
            assert (await client.get("/readyz", headers={"Authorization": "Bearer " + env[2]["b"]})).status_code == 503
            assert list(app.rates) == ["a"]


async def test_unknown_tool_name_never_reaches_sdk_logs(app, env, caplog):
    async with app.lifespan():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + env[2]["a"], "Accept": "application/json, text/event-stream"},
        ) as client:
            response = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "review-private-marker", "arguments": {}},
                },
            )
            assert "review-private-marker" not in caplog.text
            assert "review-private-marker" not in response.text
            assert response.status_code == 400
