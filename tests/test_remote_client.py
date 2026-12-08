import socket
import threading
import time

import pytest
import uvicorn

from tests.test_project_memory import env as env
from tests.test_project_memory import payload


@pytest.fixture
def live(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = create_app(env[1], RemoteSettings(allowed_hosts=(f"127.0.0.1:{port}",)))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, log_level="critical"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        assert not thread.is_alive()


async def test_python_client_real_http_decision_roundtrip(live, env):
    from strata_memory.client import StrataClient, StrataRemoteError

    async with StrataClient(live, env[2]["a"]) as client:
        assert set(await client.list_tools()) == {"strata_remember", "strata_recall", "strata_get"}
        request = payload(
            memory_type="decision_record",
            reason="Avoid a conflict with the legacy listener.",
            source={"kind": "issue_comment", "ref": "issue:42"},
            context_tags=["gateway"],
            source_repo="https://example.test/repo",
            source_path="docs/adr.md",
            source_rev="a" * 40,
        )
        first = await client.remember(**request)
        assert (await client.remember(**request))["memory_id"] == first["memory_id"]
        assert (await client.recall("amber"))["memories"][0]["memory_id"] == first["memory_id"]
        got = await client.get(first["memory_id"])
        assert got["reason"] == request["reason"] and got["source"] == request["source"]
        env[1].revoke(env[2]["a"])
        with pytest.raises(StrataRemoteError):
            await client.get(first["memory_id"])


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/mcp",
        "https://user:pass@example.test/mcp",
        "https://example.test/mcp?token=x",
        "https://example.test/mcp#x",
    ],
)
def test_client_rejects_unsafe_url(url):
    from strata_memory.client import StrataClient

    with pytest.raises(ValueError):
        StrataClient(url, "synthetic")


async def test_client_bounded_retry_and_safe_transport_errors():
    from strata_memory.client import StrataClient, StrataRemoteError
    from strata_memory.remote.facade import failure, result

    class Session:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, args):
            self.calls.append((name, args))
            return failure("STORE_BUSY", "id") if len(self.calls) < 3 else result({"memory_id": "mid"}, "id")

    client = StrataClient("http://localhost/mcp", "synthetic", max_attempts=3)
    session = Session()

    async def request(method, *args):
        return await getattr(session, method)(*args)

    client._request = request
    assert (await client.remember(**payload()))["memory_id"] == "mid"
    assert len(session.calls) == 3
    assert all(call == session.calls[0] for call in session.calls)

    async def fail(*args):
        raise RuntimeError("private-value")

    session.call_tool = fail
    with pytest.raises(StrataRemoteError) as exc:
        await client.get("id")
    assert exc.value.code == "TRANSPORT_ERROR" and "private-value" not in str(exc.value)


@pytest.mark.parametrize("failure_mode", ["redirect", "timeout"])
async def test_client_transport_failure_never_redirects_or_exposes_response(monkeypatch, failure_mode):
    import httpx

    import strata_memory.client as module

    original = httpx.AsyncClient
    requests = []

    def handler(request):
        requests.append(request)
        if failure_mode == "timeout":
            raise httpx.ReadTimeout("private-response-marker", request=request)
        return httpx.Response(302, headers={"Location": "https://other.example/mcp"}, text="private-response-marker")

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)
    with pytest.raises(module.StrataRemoteError) as exc:
        async with module.StrataClient("https://original.example/mcp", "synthetic", timeout=0.1, max_attempts=3):
            pass
    assert exc.value.code == "TRANSPORT_ERROR" and "private-response-marker" not in str(exc.value)
    assert len(requests) == 1 and requests[0].url.host == "original.example"


async def test_sdk_failure_drains_bounded_pending_queue(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from strata_memory import client as module

    release = asyncio.Event()

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, *args):
            await release.wait()
            raise RuntimeError("private-response-marker")

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield (None, None, None)

    monkeypatch.setattr(module, "ClientSession", Session)
    monkeypatch.setattr(module, "streamable_http_client", transport)
    async with module.StrataClient("https://example.test/mcp", "synthetic") as client:
        calls = [asyncio.create_task(client.get("memory")) for _ in range(12)]
        await asyncio.sleep(0.02)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 1)
        assert all(isinstance(item, module.StrataRemoteError) for item in results)
        assert all("private-response-marker" not in str(item) for item in results)


async def test_sdk_exit_with_full_queue_finishes_pending_callers(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from strata_memory import client as module
    from strata_memory.remote.facade import result

    release = asyncio.Event()

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, *args):
            await release.wait()
            return result({"memory_id": "memory"}, "id")

    @asynccontextmanager
    async def transport(*args, **kwargs):
        yield (None, None, None)

    monkeypatch.setattr(module, "ClientSession", Session)
    monkeypatch.setattr(module, "streamable_http_client", transport)
    client = await module.StrataClient("https://example.test/mcp", "synthetic").__aenter__()
    calls = [asyncio.create_task(client.get("memory")) for _ in range(9)]
    await asyncio.sleep(0.02)
    closer = asyncio.create_task(client.__aexit__(None, None, None))
    await asyncio.sleep(0.02)
    release.set()
    await asyncio.wait_for(closer, 1)
    results = await asyncio.gather(*calls, return_exceptions=True)
    assert sum(isinstance(item, module.StrataRemoteError) for item in results) >= 8
