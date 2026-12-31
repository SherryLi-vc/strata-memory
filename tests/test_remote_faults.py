"""Real loopback HTTP admission, concurrent retries and post-commit TCP loss."""

import asyncio
import json
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager

import httpx
import uvicorn

from strata_memory.remote.server import RemoteSettings, create_app
from tests.test_project_memory import env as env
from tests.test_project_memory import payload


def headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}


def message(tool, arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


@contextmanager
def running(registry, *, configure=None, **settings):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = create_app(registry, RemoteSettings(allowed_hosts=(f"127.0.0.1:{port}",), **settings))
    if configure:
        configure(app)
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical", timeout_graceful_shutdown=5))
    failures = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            failures.append(type(exc).__name__)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if failures or not thread.is_alive() or time.monotonic() >= deadline:
                raise AssertionError("loopback test server failed to start")
            time.sleep(0.01)
        yield f"http://127.0.0.1:{port}", app
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive(), "test server did not drain"
        assert not failures, failures


def data(response):
    assert response.status_code == 200
    result = response.json()["result"]
    assert not result.get("isError"), result.get("structuredContent")
    return result["structuredContent"]


def test_twenty_real_http_retries_are_atomic(env):
    _, registry, tokens, root = env
    with running(registry, max_concurrency=24, requests_per_window=1000) as (url, _):

        async def exercise():
            async with httpx.AsyncClient(
                base_url=url, headers=headers(tokens["a"]), trust_env=False, timeout=15
            ) as client:
                replies = await asyncio.gather(
                    *[client.post("/mcp", json=message("strata_remember", payload())) for _ in range(20)]
                )
                ids = {data(reply)["memory_id"] for reply in replies}
                assert len(ids) == 1
                conflict = await client.post(
                    "/mcp",
                    json=message(
                        "strata_remember", payload(fact_claim="The gateway now uses violet deployment configuration.")
                    ),
                )
                assert conflict.json()["result"]["structuredContent"]["error"]["code"] == "IDEMPOTENCY_CONFLICT"
                other = await client.post(
                    "/mcp", headers=headers(tokens["b"]), json=message("strata_get", {"memory_id": next(iter(ids))})
                )
                assert other.json()["result"]["structuredContent"]["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"

        asyncio.run(exercise())
    with sqlite3.connect(root / "a/truth/strata.db") as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


def test_default_http_admission_rejects_overload_and_recovers(env):
    service, registry, tokens, _ = env
    memory = asyncio.run(service.remember(tokens["a"], payload()))
    admitted, rejected, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    count = 0

    def configure(app):
        original = app.service.get

        def held(*args, **kwargs):
            nonlocal count
            value = original(*args, **kwargs)
            with lock:
                count += 1
                if count == 8:
                    admitted.set()
            if not release.wait(10):
                raise RuntimeError("test gate timed out")
            return value

        app.service.get = held

    try:
        with running(registry, configure=configure) as (url, app):

            async def exercise():
                statuses = []
                async with httpx.AsyncClient(
                    base_url=url, headers=headers(tokens["a"]), trust_env=False, timeout=15
                ) as client:

                    async def request():
                        response = await client.post(
                            "/mcp", json=message("strata_get", {"memory_id": memory["memory_id"]})
                        )
                        statuses.append(response.status_code)
                        if statuses.count(503) == 12:
                            rejected.set()
                        return response

                    tasks = [asyncio.create_task(request()) for _ in range(20)]
                    try:
                        assert await asyncio.to_thread(admitted.wait, 5)
                        assert await asyncio.to_thread(rejected.wait, 5)
                    finally:
                        release.set()
                        replies = await asyncio.gather(*tasks)
                    assert statuses.count(200) == 8 and statuses.count(503) == 12
                    for response in replies:
                        if response.status_code == 503:
                            assert response.json()["error"] == "TEMPORARY_UNAVAILABLE"
                            assert response.headers["retry-after"]
                        else:
                            assert data(response)["memory_id"] == memory["memory_id"]
                    assert (await client.get("/readyz")).status_code == 200

            asyncio.run(exercise())
        assert app.active == 0 and app.workers == 0
    finally:
        release.set()


def test_default_http_rate_window_is_enforced(env):
    with running(env[1]) as (url, _):
        with httpx.Client(base_url=url, headers=headers(env[2]["a"]), trust_env=False, timeout=10) as client:
            assert all(client.get("/readyz").status_code == 200 for _ in range(60))
            limited = client.get("/readyz")
            assert limited.status_code == 429
            assert limited.json()["error"] == "RATE_LIMITED"
            assert limited.headers["retry-after"]
            assert client.get("/readyz", headers=headers(env[2]["b"])).status_code == 200


def test_real_tcp_loss_after_commit_and_restart_replays_original_id(env):
    _, registry, tokens, root = env
    committed, release = threading.Event(), threading.Event()
    original_result = []

    def configure(app):
        original = app.service.remember

        async def held(*args, **kwargs):
            result = await original(*args, **kwargs)
            original_result.append(result)
            committed.set()  # This event is after the real business transaction.
            if not release.wait(10):
                raise RuntimeError("test gate timed out")
            return result

        app.service.remember = held

    try:
        with running(registry, configure=configure) as (url, app):
            port = int(url.rsplit(":", 1)[1])
            body = json.dumps(message("strata_remember", payload())).encode()
            request_headers = (
                f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {tokens['a']}\r\n"
                "Accept: application/json, text/event-stream\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
                    client.sendall(request_headers + body)
                    assert committed.wait(5)
                    # Close the actual TCP connection without consuming any response.
            finally:
                release.set()
        assert app.active == 0 and app.workers == 0
    finally:
        release.set()
    with running(registry) as (url, _):
        with httpx.Client(base_url=url, headers=headers(tokens["a"]), trust_env=False, timeout=10) as client:
            retried = data(client.post("/mcp", json=message("strata_remember", payload())))
            assert retried["memory_id"] == original_result[0]["memory_id"]
    with sqlite3.connect(root / "a/truth/strata.db") as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


def test_loopback_revoke_after_projection_before_response(env):
    service, registry, tokens, _ = env
    token = tokens["a"]
    mid = asyncio.run(service.remember(token, payload()))["memory_id"]
    observed = []

    def configure(app):
        original = app.service.get

        def held(*args, **kwargs):
            result = original(*args, **kwargs)
            observed.append(result["memory_id"])
            registry.revoke(token)
            return result

        app.service.get = held

    with running(registry, configure=configure) as (url, _):
        with httpx.Client(base_url=url, headers=headers(token), trust_env=False, timeout=10) as client:
            response = client.post("/mcp", json=message("strata_get", {"memory_id": mid}))
    assert observed == [mid]
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"] == "UNAUTHENTICATED"
    assert mid not in response.text and "amber" not in response.text
