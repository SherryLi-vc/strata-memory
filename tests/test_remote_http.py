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


@pytest.mark.parametrize("tool", ["strata_get", "strata_recall"])
@pytest.mark.parametrize("race", ["revoke", "delete", "replace", "tamper", "expiry", "policy"])
async def test_no_private_response_after_sdk_serialization(app, env, tool, race):
    from tests.test_project_memory import store
    from tests.test_remote_faults import headers, message

    service, registry, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload()))["memory_id"]
    original = app.manager.handle_request
    invoked = []

    async def intercept(scope, receive, send):
        async def before_send(event):
            if event["type"] == "http.response.body" and b"amber" in event.get("body", b""):
                invoked.append(True)
                if race == "revoke":
                    registry.revoke(token)
                elif race == "delete":
                    service.forget(token, dict(memory_id=mid))
                elif race == "policy":
                    registry.set_policy("a", allowed_ops=["remember"], expires_at=time.time() + 3600)
                elif race == "expiry":
                    with store(env)._conn() as db:
                        db.execute("UPDATE memories SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (mid,))
                elif race == "replace":
                    with store(env)._conn() as db:
                        db.execute("UPDATE memories SET fact_claim='changed' WHERE id=?", (mid,))
                else:
                    event = dict(event, body=event["body"].replace(b"amber", b"other"))
            await send(event)

        await original(scope, receive, before_send)

    app.manager.handle_request = intercept
    args = {"memory_id": mid} if tool == "strata_get" else {"query": "amber"}
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            response = await client.post("http://testserver/mcp", headers=headers(token), json=message(tool, args))
    assert invoked == [True]
    assert response.status_code == {"revoke": 401, "policy": 403}.get(race, 503)
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"error", "request_id"}
    assert all(s not in response.text for s in ("amber", "other", mid, token))


@pytest.mark.parametrize("op", ["recall", "get"])
async def test_fresh_read_uses_only_operation_permission_and_never_caches(app, env, op):
    from tests.test_remote_faults import headers, message

    service, registry, tokens, _ = env
    mid = (await service.remember(tokens["a"], payload()))["memory_id"]
    reader = registry.issue_credential("a", allowed_ops=[op], expires_at=time.time() + 3600)
    args = dict(query="amber") if op == "recall" else dict(memory_id=mid)
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            response = await client.post(
                "http://testserver/mcp", headers=headers(reader), json=message("strata_" + op, args)
            )
    assert response.status_code == 200 and mid in response.text
    assert response.headers["cache-control"] == "no-store"


async def test_local_rest_is_opt_in_and_setting_is_strict(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    assert RemoteSettings().local_rest is False
    for value in (0, 1, "true", None):
        with pytest.raises(ValueError):
            RemoteSettings(local_rest=value)
    app = create_app(env[1], RemoteSettings(allowed_hosts=("127.0.0.1",)))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post(
                "/v1/remember", json=payload(), headers={"Authorization": "Bearer " + env[2]["a"]}
            )
    assert response.status_code == 404
    assert response.json()["error"] == "NOT_FOUND"
    assert response.headers["cache-control"] == "no-store"


async def test_local_rest_requires_both_loopback_endpoints_and_exact_path(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            for path in ("/v1/remember/", "/v1/%72emember", "/v1/remember%2f"):
                response = await client.post(path, json=payload(), headers={"Authorization": "Bearer " + env[2]["a"]})
                assert response.status_code == 404
        for client_host, server_host in (("192.0.2.1", "127.0.0.1"), ("127.0.0.1", "localhost")):
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/v1/remember",
                "raw_path": b"/v1/remember",
                "query_string": b"",
                "client": (client_host, 12345),
                "server": (server_host, 80),
                "headers": [
                    (b"host", b"127.0.0.1"),
                    (b"authorization", ("Bearer " + env[2]["a"]).encode()),
                    (b"content-type", b"application/json"),
                ],
            }
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"{}"}

            async def send(message):
                messages.append(message)

            await app(scope, receive, send)
            assert messages[0]["status"] == 404


async def test_local_rest_projects_facade_and_preserves_idempotent_retry(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    responses = []
    async with app.lifespan():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + env[2]["a"]},
        ) as client:
            first = await client.post("/v1/remember", json=payload())
            retry = await client.post("/v1/remember", json=payload())
            memory_id = first.json()["memory_id"]
            recalled = await client.post("/v1/recall", json={"query": "amber"})
            expanded = await client.post("/v1/get", json={"memory_id": memory_id})
            responses = [first, retry, recalled, expanded]
    assert all(response.status_code == 200 for response in responses)
    assert all(response.headers["content-type"] == "application/json" for response in responses)
    assert all(response.headers["cache-control"] == "no-store" for response in responses)
    assert first.json()["schema_version"] == "1.0" and first.json()["status"] == "ok"
    assert retry.json()["memory_id"] == memory_id
    assert first.json()["request_id"] != retry.json()["request_id"]
    assert recalled.json()["memories"][0]["memory_id"] == memory_id
    assert expanded.json()["memory_id"] == memory_id and "amber" in expanded.json()["fact_claim"]
    assert set(expanded.json()) == {
        "schema_version",
        "request_id",
        "memory_id",
        "memory_type",
        "reason",
        "source",
        "context_tags",
        "status",
        "created_at",
        "updated_at",
        "supersedes_id",
        "superseded_by",
        "fact_claim",
        "truncated",
        "source_verification",
        "source_trust",
        "source_revision",
    }


async def test_local_rest_rejects_malformed_json_media_types_and_boundary_violations(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True, max_body_bytes=64))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post("/v1/recall", content=b"{}")
            assert response.status_code == 401
            headers = {"Authorization": "Bearer " + env[2]["a"]}
            for body in (
                b"[]",
                b'{"query":"a","query":"b"}',
                b'{"query":NaN}',
                b'{"query":Infinity}',
                b'{"query":1e999}',
                b"\xff",
                b"{}{}",
            ):
                response = await client.post(
                    "/v1/recall", content=body, headers={**headers, "Content-Type": "application/json"}
                )
                assert response.status_code == 400
                assert set(response.json()) == {"error", "request_id"}
            for content_type in ("text/plain", "application/json; charset=latin1", "application/json; version=1"):
                response = await client.post(
                    "/v1/recall", content=b'{"query":"amber"}', headers={**headers, "Content-Type": content_type}
                )
                assert response.status_code == 400
            response = await client.post(
                "/v1/recall",
                content=b'{"query":"amber"}',
                headers={**headers, "Content-Type": "application/json; charset=utf-8"},
            )
            assert response.status_code == 200
            assert (
                await client.post("/v1/recall?query=private", json={"query": "amber"}, headers=headers)
            ).status_code == 400
            assert (await client.get("/v1/recall", headers=headers)).status_code == 405
            assert (
                await client.post("/v1/recall", json={"query": "amber"}, headers={**headers, "Origin": "https://evil"})
            ).status_code == 403
            assert (
                await client.post("/v1/recall", json={"query": "amber"}, headers={**headers, "Host": "evil"})
            ).status_code == 421
            assert (
                await client.post(
                    "/v1/recall", json={"query": "amber"}, headers={**headers, "Content-Encoding": "gzip"}
                )
            ).status_code == 415
            assert (await client.post("/v1/recall", content=b"x" * 65, headers=headers)).status_code == 413


async def test_local_rest_shares_authenticated_rate_limit_with_mcp_boundary(env):
    from strata_memory.remote.server import RemoteSettings, create_app

    app = create_app(env[1], RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True, requests_per_window=2))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            headers = {"Authorization": "Bearer " + env[2]["a"]}
            assert (await client.get("/readyz", headers=headers)).status_code == 200
            assert (await client.post("/v1/recall", json={"query": "amber"}, headers=headers)).status_code == 200
            limited = await client.post("/v1/recall", json={"query": "amber"}, headers=headers)
            assert limited.status_code == 429 and limited.headers["retry-after"]
            other = {"Authorization": "Bearer " + env[2]["b"]}
            assert (await client.post("/v1/recall", json={"query": "amber"}, headers=other)).status_code == 200


@pytest.mark.parametrize("operation", ["get", "recall"])
@pytest.mark.parametrize("race", ["revoke", "delete"])
async def test_local_rest_read_race_never_releases_private_bytes(env, monkeypatch, operation, race):
    from strata_memory.remote import server
    from strata_memory.remote.server import RemoteSettings, create_app

    service, registry, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload()))["memory_id"]
    app = create_app(registry, RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    original = server.ReadDelivery.release

    def race_release(delivery, live_registry, live_token, envelope):
        if race == "revoke":
            registry.revoke(token)
        else:
            service.forget(token, {"memory_id": mid})
        return original(delivery, live_registry, live_token, envelope)

    monkeypatch.setattr(server.ReadDelivery, "release", race_release)
    arguments = {"memory_id": mid} if operation == "get" else {"query": "amber"}
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post(
                "/v1/" + operation, json=arguments, headers={"Authorization": "Bearer " + token}
            )
    assert response.status_code == (401 if race == "revoke" else 503)
    assert response.headers["cache-control"] == "no-store"
    assert all(private not in response.text for private in (mid, token, "amber"))


async def test_local_rest_successful_ack_reauthorizes_and_ledger_allows_retry(env, monkeypatch):
    from strata_memory.remote.server import RemoteSettings, create_app
    from tests.test_project_memory import store

    registry, token = env[1], env[2]["a"]
    app = create_app(registry, RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    original = registry.authorize
    calls = []

    def revoke_before_reauthorization(live_token, operation):
        calls.append(operation)
        if len(calls) == 2:
            registry.revoke(live_token)
        return original(live_token, operation)

    monkeypatch.setattr(registry, "authorize", revoke_before_reauthorization)
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            interrupted = await client.post(
                "/v1/remember", json=payload(), headers={"Authorization": "Bearer " + token}
            )
            assert interrupted.status_code == 401
            assert "amber" not in interrupted.text and token not in interrupted.text
            with store(env)._conn() as conn:
                assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
                assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1
            replacement = registry.issue_credential("a", expires_at=time.time() + 3600)
            retry = await client.post(
                "/v1/remember", json=payload(), headers={"Authorization": "Bearer " + replacement}
            )
    assert retry.status_code == 200 and retry.json()["status"] == "ok"
    assert calls == ["remember", "remember", "remember", "remember"]


async def test_local_rest_rejects_oversized_projection_before_read_release(env, monkeypatch):
    from strata_memory.remote import server
    from strata_memory.remote.server import RemoteSettings, create_app

    service, registry, tokens, _ = env
    mid = (await service.remember(tokens["a"], payload()))["memory_id"]
    app = create_app(registry, RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    original_call = app.facade.call

    async def oversized(*args, **kwargs):
        result = await original_call(*args, **kwargs)
        result.structuredContent["padding"] = "x" * 1048576
        return result

    releases = []
    original_release = server.ReadDelivery.release

    def observed_release(*args):
        releases.append(True)
        return original_release(*args)

    monkeypatch.setattr(app.facade, "call", oversized)
    monkeypatch.setattr(server.ReadDelivery, "release", observed_release)
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post(
                "/v1/get", json={"memory_id": mid}, headers={"Authorization": "Bearer " + tokens["a"]}
            )
    assert response.status_code == 503 and releases == []
    assert mid not in response.text and "amber" not in response.text and "x" * 100 not in response.text


async def test_local_rest_keeps_distinct_tenants_isolated_and_audit_excludes_claims(env, caplog):
    caplog.set_level("INFO", logger="strata.remote")
    from strata_memory.remote.server import RemoteSettings, create_app

    service, registry, tokens, root = env
    mid = (await service.remember(tokens["a"], payload()))["memory_id"]
    registry.register(
        binding_id="other-tenant",
        project_id="other-project",
        memory_space_id="shared",
        tenant_id="other",
        user_id="u",
        palace=root / "other",
        allowed_ops=["remember", "recall", "get"],
        expires_at=time.time() + 3600,
    )
    other = registry.issue_credential("other-tenant", expires_at=time.time() + 3600)
    app = create_app(registry, RemoteSettings(allowed_hosts=("127.0.0.1",), local_rest=True))
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post(
                "/v1/get", json={"memory_id": mid}, headers={"Authorization": "Bearer " + other}
            )
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
    assert mid not in response.text and "amber" not in response.text
    records = [record for record in caplog.records if record.name == "strata.remote"]
    assert records
    import json

    audited = json.loads(records[-1].getMessage())
    assert set(audited) == {"request_id", "binding_id", "operation", "status"}
    assert audited["binding_id"] == "other-tenant" and audited["operation"] == "get" and audited["status"] == 200
    assert other not in caplog.text and mid not in caplog.text and "amber" not in caplog.text


async def test_mcp_remember_success_and_replay_reauthorize_exact_projection(app, env, monkeypatch):
    from tests.test_project_memory import store
    from tests.test_remote_faults import headers, message

    registry, token = env[1], env[2]["a"]
    original = registry.authorize
    calls = []

    def observed_authorize(live_token, operation):
        calls.append(operation)
        return original(live_token, operation)

    monkeypatch.setattr(registry, "authorize", observed_authorize)
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            first = await client.post(
                "http://testserver/mcp", headers=headers(token), json=message("strata_remember", payload())
            )
            replay = await client.post(
                "http://testserver/mcp", headers=headers(token), json=message("strata_remember", payload())
            )
    assert first.status_code == replay.status_code == 200
    assert first.headers["cache-control"] == replay.headers["cache-control"] == "no-store"
    first_result = first.json()["result"]
    replay_result = replay.json()["result"]
    assert first_result["isError"] is replay_result["isError"] is False
    assert first_result["structuredContent"]["memory_id"] == replay_result["structuredContent"]["memory_id"]
    for result in (first_result, replay_result):
        import json

        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert calls == ["remember"] * 4
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


async def test_mcp_remember_revocation_after_commit_withholds_ack_and_replacement_replays_once(app, env):
    from tests.test_project_memory import store
    from tests.test_remote_faults import headers, message

    registry, token = env[1], env[2]["a"]
    original = app.manager.handle_request
    invoked = []

    async def revoke_before_release(scope, receive, send):
        async def intercept(event):
            if event["type"] == "http.response.body" and b'"result"' in event.get("body", b"") and not invoked:
                invoked.append(True)
                registry.revoke(token)
            await send(event)

        await original(scope, receive, intercept)

    app.manager.handle_request = revoke_before_release
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            interrupted = await client.post(
                "http://testserver/mcp", headers=headers(token), json=message("strata_remember", payload())
            )
            assert interrupted.status_code == 401
            assert interrupted.headers["cache-control"] == "no-store"
            assert set(interrupted.json()) == {"error", "request_id"}
            assert token not in interrupted.text and "amber" not in interrupted.text
            with store(env)._conn() as conn:
                assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
                assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1
                memory_id = conn.execute("SELECT id FROM memories").fetchone()[0]
            assert memory_id not in interrupted.text
            replacement = registry.issue_credential("a", expires_at=time.time() + 3600)
            retry = await client.post(
                "http://testserver/mcp",
                headers=headers(replacement),
                json=message("strata_remember", payload()),
            )
    assert invoked == [True]
    assert retry.status_code == 200
    assert retry.json()["result"]["structuredContent"]["memory_id"] == memory_id
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


@pytest.mark.parametrize("corruption", ["projection", "rpc_id", "envelope", "nonfinite", "fault"])
async def test_mcp_remember_corrupt_or_faulty_projection_never_releases_raw_bytes(app, env, corruption):
    from tests.test_remote_faults import headers, message

    token = env[2]["a"]
    original = app.manager.handle_request

    async def corrupt_before_release(scope, receive, send):
        async def intercept(event):
            if event["type"] == "http.response.body" and b'"result"' in event.get("body", b""):
                body = event["body"]
                if corruption == "projection":
                    event = dict(event, body=body.replace(b'"isError":false', b'"isError":true', 1))
                elif corruption == "rpc_id":
                    event = dict(event, body=body.replace(b'"id":1', b'"id":"1"', 1))
                elif corruption == "envelope":
                    event = dict(event, body=body.replace(b'"jsonrpc":"2.0"', b'"jsonrpc":"2.1"', 1))
                elif corruption == "nonfinite":
                    event = dict(event, body=body.replace(b'"isError":false', b'"isError":NaN', 1))
                await send(event)
                if corruption == "fault":
                    raise RuntimeError("injected transport fault")
                return
            await send(event)

        await original(scope, receive, intercept)

    app.manager.handle_request = corrupt_before_release
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            response = await client.post(
                "http://testserver/mcp", headers=headers(token), json=message("strata_remember", payload())
            )
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"error", "request_id"}
    assert response.json()["error"] == "TEMPORARY_UNAVAILABLE"
    assert all(private not in response.text for private in (token, "amber", "other", "injected transport fault"))


async def test_mcp_remember_tool_denial_retains_constant_facade_result_without_reauthorization(app, env, monkeypatch):
    import json

    from tests.test_project_memory import store
    from tests.test_remote_faults import headers, message

    registry = env[1]
    reader = registry.issue_credential("a", allowed_ops=["get"], expires_at=time.time() + 3600)
    original = registry.authorize
    calls = []

    def observed_authorize(live_token, operation):
        calls.append(operation)
        return original(live_token, operation)

    monkeypatch.setattr(registry, "authorize", observed_authorize)
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
            response = await client.post(
                "http://testserver/mcp", headers=headers(reader), json=message("strata_remember", payload())
            )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == "error"
    assert result["structuredContent"]["error"] == {
        "code": "FORBIDDEN",
        "message": "This credential does not permit the operation.",
        "retry_safe": False,
    }
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert calls == ["remember"]
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 0


async def test_core_get41_rejects_unrelated_or_malformed_service_details_without_echo():
    import json

    from strata_memory.remote.facade import ERRORS, MemoryFacade

    class DictSubclass(dict):
        pass

    class StrSubclass(str):
        pass

    requested_id = "mem-core-get41-requested"
    valid = {
        "memory_id": requested_id,
        "memory_type": "factual_truth",
        "reason": None,
        "source": None,
        "context_tags": [],
        "status": "active",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "supersedes_id": None,
        "superseded_by": None,
        "fact_claim": "private-claim-marker",
    }
    malformed = [
        ("none", None),
        ("list", [valid]),
        ("dict_subclass", DictSubclass(valid)),
        ("wrong_id", dict(valid, memory_id="mem-core-get41-other")),
        ("missing_id", {key: value for key, value in valid.items() if key != "memory_id"}),
        ("empty_id", dict(valid, memory_id="")),
        ("integer_id", dict(valid, memory_id=7)),
        ("id_subclass", dict(valid, memory_id=StrSubclass(requested_id))),
        ("missing_status", {key: value for key, value in valid.items() if key != "status"}),
        ("ok_status", dict(valid, status="ok")),
        ("deleted_status", dict(valid, status="deleted")),
        ("boolean_status", dict(valid, status=True)),
        ("status_subclass", dict(valid, status=StrSubclass("active"))),
        ("missing_fact", {key: value for key, value in valid.items() if key != "fact_claim"}),
        ("none_fact", dict(valid, fact_claim=None)),
        ("bytes_fact", dict(valid, fact_claim=b"private-claim-marker")),
        ("list_fact", dict(valid, fact_claim=["private-claim-marker"])),
        ("fact_subclass", dict(valid, fact_claim=StrSubclass("private-claim-marker"))),
    ]
    for label, raw in malformed:

        class Service:
            def __init__(self, response):
                self.response = response
                self.calls = []

            def get(self, token, arguments, **kwargs):
                self.calls.append((token, dict(arguments), kwargs))
                return self.response

        service = Service(raw)
        arguments = {"memory_id": requested_id}
        response = await MemoryFacade(service).call(
            "token-core-get41", "strata_get", arguments, request_id="rid-core-get41-" + label
        )
        data = response.structuredContent
        assert response.isError is True, label
        assert data == {
            "schema_version": "1.0",
            "request_id": "rid-core-get41-" + label,
            "status": "error",
            "error": {
                "code": "TEMPORARY_UNAVAILABLE",
                "message": ERRORS["TEMPORARY_UNAVAILABLE"],
                "retry_safe": True,
            },
        }, label
        assert json.loads(response.content[0].text) == data, label
        assert arguments == {"memory_id": requested_id}, label
        assert service.calls == [("token-core-get41", arguments, {})], label
        assert requested_id not in str(response) and "private-claim-marker" not in str(response), label
        assert "mem-core-get41-other" not in str(response), label


async def test_core_get41_request_mutation_cannot_rebind_detail_and_is_not_retried():
    from strata_memory.remote.facade import ERRORS, MemoryFacade

    requested_id = "mem-core-get41-before-mutation"
    mutated_id = "mem-core-get41-after-mutation"

    class Service:
        def __init__(self):
            self.calls = 0

        def get(self, token, arguments, **kwargs):
            self.calls += 1
            assert arguments["memory_id"] == requested_id
            arguments["memory_id"] = mutated_id
            return {
                "memory_id": mutated_id,
                "memory_type": "factual_truth",
                "reason": None,
                "source": None,
                "context_tags": [],
                "status": "archived",
                "created_at": None,
                "updated_at": None,
                "supersedes_id": None,
                "superseded_by": None,
                "fact_claim": "private-mutated-claim",
            }

    service = Service()
    response = await MemoryFacade(service).call(
        "token-core-get41",
        "strata_get",
        {"memory_id": requested_id},
        request_id="rid-core-get41-mutation",
    )
    assert service.calls == 1
    assert response.isError is True
    assert response.structuredContent == {
        "schema_version": "1.0",
        "request_id": "rid-core-get41-mutation",
        "status": "error",
        "error": {
            "code": "TEMPORARY_UNAVAILABLE",
            "message": ERRORS["TEMPORARY_UNAVAILABLE"],
            "retry_safe": True,
        },
    }
    assert all(marker not in str(response) for marker in (requested_id, mutated_id, "private-mutated-claim"))


async def test_core_get41_real_active_archived_and_forbidden_reads_keep_exact_identity(env):
    import json

    from strata_memory.remote.facade import ERRORS, MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    pointer = {
        "source_repo": "https://example.com/project",
        "source_path": "docs/core-get41.md",
        "source_rev": "a" * 40,
    }
    original = await facade.call(
        tokens["a"], "strata_remember", payload("core-get41-original", **pointer), request_id="rid-core-get41-write"
    )
    assert original.isError is False
    memory_id = original.structuredContent["memory_id"]
    arguments = {"memory_id": memory_id}
    active = await facade.call(tokens["a"], "strata_get", arguments, request_id="rid-core-get41-active")
    assert active.isError is False
    assert active.structuredContent["memory_id"] == memory_id
    assert active.structuredContent["status"] == "active"
    assert active.structuredContent["fact_claim"] == payload()["fact_claim"]
    assert active.structuredContent["request_id"] == "rid-core-get41-active"
    assert json.loads(active.content[0].text) == active.structuredContent
    assert arguments == {"memory_id": memory_id}

    replacement = await facade.call(
        tokens["a"],
        "strata_remember",
        payload(
            "core-get41-replacement",
            fact_claim="The API gateway uses blue deployment configuration on port 8018.",
            supersedes_id=memory_id,
            **dict(pointer, source_rev="b" * 40),
        ),
    )
    assert replacement.isError is False
    archived = await facade.call(tokens["a"], "strata_get", arguments, request_id="rid-core-get41-archived")
    assert archived.isError is False
    assert archived.structuredContent["memory_id"] == memory_id
    assert archived.structuredContent["status"] == "archived"
    assert archived.structuredContent["fact_claim"] == payload()["fact_claim"]
    assert archived.structuredContent["superseded_by"] == replacement.structuredContent["memory_id"]
    assert json.loads(archived.content[0].text) == archived.structuredContent
    assert arguments == {"memory_id": memory_id}

    forbidden = await facade.call(tokens["b"], "strata_get", arguments, request_id="rid-core-get41-forbidden")
    assert forbidden.isError is True
    assert forbidden.structuredContent == {
        "schema_version": "1.0",
        "request_id": "rid-core-get41-forbidden",
        "status": "error",
        "error": {
            "code": "NOT_FOUND_OR_FORBIDDEN",
            "message": ERRORS["NOT_FOUND_OR_FORBIDDEN"],
            "retry_safe": False,
        },
    }
    assert memory_id not in str(forbidden) and "amber" not in str(forbidden)
