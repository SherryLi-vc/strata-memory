import httpx
import pytest


def test_gateway_result_requires_actual_provider_success():
    from integrations.paperclip.common import AcceptanceError, provider_data

    valid = {"schema_version": "1.0", "request_id": "request", "memory_id": "memory"}
    assert provider_data({"result": {"structuredContent": valid, "isError": False}}) == valid
    for value in (
        {"status": "approval_required"},
        {"result": {"structuredContent": valid, "isError": True}},
        {"result": {}},
        {"status": "approved"},
    ):
        with pytest.raises(AcceptanceError):
            provider_data(value)


def test_api_errors_never_print_response_or_token():
    from integrations.paperclip.common import AcceptanceError, Api

    api = Api("http://127.0.0.1:3139")
    api.client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(403, text="private-marker")))
    with pytest.raises(AcceptanceError) as exc:
        api.call("GET", "/api/health", token="private-token")
    assert "private-marker" not in str(exc.value) and "private-token" not in str(exc.value)


@pytest.mark.parametrize(
    "url", ["http://other.example", "http://127.0.0.1:3139?token=x", "http://user:pass@localhost:3139"]
)
def test_acceptance_api_is_loopback_only(url):
    from integrations.paperclip.common import Api

    with pytest.raises(ValueError):
        Api(url)


def test_gateway_uses_host_specific_session_header():
    from integrations.paperclip.common import Api

    seen = []
    api = Api("http://127.0.0.1:3139")

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    api.client.close()
    api.client = httpx.Client(transport=httpx.MockTransport(handler))
    api.call("GET", "/api/tool-gateway/tools", token="synthetic-session", gateway=True)
    assert seen[0].headers["x-paperclip-tool-gateway-token"] == "synthetic-session"
    assert "authorization" not in seen[0].headers
    api.client.close()


def test_strata_health_probe_has_no_browser_origin():
    from integrations.paperclip.common import Api

    seen = []
    api = Api("http://127.0.0.1:8765", board_origin=False)
    api.client.close()
    api.client = httpx.Client(
        transport=httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(200, json={"status": "alive"}))
    )
    assert api.call("GET", "/healthz")["status"] == "alive"
    assert "origin" not in seen[0].headers
    api.client.close()


def test_security_checks_do_not_accept_transport_or_successful_replay():
    from integrations.paperclip.common import credential_rejected, provider_error

    for response in (
        {"error": "API_TRANSPORT_OR_FORMAT"},
        {"error": "HTTP_500"},
        {
            "value": {
                "status": "replayed",
                "result": {
                    "data": {"isError": False, "structuredContent": {"schema_version": "1.0", "memory_id": "m"}}
                },
            }
        },
        {"value": {"status": "completed"}},
        {},
    ):
        assert not credential_rejected(response)
        assert not provider_error(response, "NOT_FOUND_OR_FORBIDDEN")
    assert credential_rejected({"error": "HTTP_502", "reason": "mcp_remote_status", "upstream_status": 401})
    assert provider_error(
        {
            "value": {
                "result": {
                    "data": {"isError": True, "structuredContent": {"error": {"code": "NOT_FOUND_OR_FORBIDDEN"}}}
                }
            }
        },
        "NOT_FOUND_OR_FORBIDDEN",
    )


def test_gateway_normalized_success_is_unwrapped():
    from integrations.paperclip.common import provider_data

    data = {"schema_version": "1.0", "request_id": "r", "memory_id": "m"}
    assert (
        provider_data({"status": "completed", "result": {"data": {"isError": False, "structuredContent": data}}})
        == data
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            '{"schema_version":"1.0","status":"error","error":{"code":"NOT_FOUND_OR_FORBIDDEN"}}',
            "NOT_FOUND_OR_FORBIDDEN",
        ),
        ("private-secret", None),
        ("[]", None),
        ('{"schema_version":"1.0","status":"completed","error":{"code":"NOT_FOUND_OR_FORBIDDEN"}}', None),
    ],
)
def test_host_error_parser_only_accepts_structured_rejections(raw, expected):
    from integrations.paperclip.common import parse_provider_error

    assert parse_provider_error(raw) == expected


def test_host_error_is_sanitized_and_classified():
    import json

    from integrations.paperclip.common import AcceptanceError, Api, provider_error

    api = Api("http://127.0.0.1:3139")
    api.client.close()

    api.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                502,
                json={
                    "reasonCode": "tool_error",
                    "error": json.dumps(
                        {
                            "schema_version": "1.0",
                            "status": "error",
                            "error": {"code": "NOT_FOUND_OR_FORBIDDEN", "message": "private"},
                        }
                    ),
                },
            )
        )
    )
    with pytest.raises(AcceptanceError) as caught:
        api.call("POST", "/api/tool-gateway/tools/call")
    error = caught.value
    assert str(error) == "HTTP_502"
    assert provider_error(
        {"error": str(error), "reason": error.reason, "provider_code": error.provider_code}, "NOT_FOUND_OR_FORBIDDEN"
    )
    api.client.close()


def test_halt_does_not_certify_surviving_group_after_parent_exit(monkeypatch):
    """A crashed parent cannot enumerate its surviving, TERM-resistant children."""
    import signal

    from integrations.paperclip import run_acceptance as module

    class ExitedParent:
        pid = 918273

        def poll(self):
            return 1

    group = {"alive": True}

    def missing_parent(pid):
        raise module.psutil.NoSuchProcess(pid)

    def signal_group(pgid, sig):
        assert pgid == ExitedParent.pid
        if not group["alive"]:
            raise ProcessLookupError()
        if sig == signal.SIGKILL:
            group["alive"] = False

    monkeypatch.setattr(module.psutil, "Process", missing_parent)
    monkeypatch.setattr(module.os, "killpg", signal_group)
    try:
        module.halt(ExitedParent())
    except module.AcceptanceError:
        return  # Explicit cleanup failure is honest; silent success is not.
    assert not group["alive"], "halt returned success while an owned process group survived"


# UX-GATEWAY-40 (SOLO): the adapter only accepts plain provider success envelopes.


def _sc(**fields):
    return {"schema_version": "1.0", "request_id": "request-1", **fields}


@pytest.mark.parametrize(
    "value,host_status",
    [
        # Legacy fixtures: no outer status, direct and normalized (result.data) shapes.
        ({"result": {"structuredContent": _sc(memory_id="m"), "isError": False}}, None),
        ({"result": {"data": {"isError": False, "structuredContent": _sc(memory_id="m")}}}, None),
        ({"result": {"structuredContent": _sc(memory_id="m")}}, None),
        # Terminal host statuses, with and without the normalized data wrapper.
        (
            {"status": "completed", "result": {"data": {"isError": False, "structuredContent": _sc(memory_id="m")}}},
            "completed",
        ),
        ({"status": "replayed", "result": {"structuredContent": _sc(memory_id="m"), "isError": False}}, "replayed"),
        ({"status": "completed", "result": {"structuredContent": _sc(memory_id="m")}}, "completed"),
        # Provider statuses: ok (write/recall), active/archived (get).
        (
            {"status": "completed", "result": {"data": {"structuredContent": _sc(status="ok", memory_id="m")}}},
            "completed",
        ),
        (
            {"status": "completed", "result": {"data": {"structuredContent": _sc(status="active", memory_id="m")}}},
            "completed",
        ),
        (
            {"status": "replayed", "result": {"data": {"structuredContent": _sc(status="archived", memory_id="m")}}},
            "replayed",
        ),
        (
            {
                "status": "completed",
                "result": {"data": {"structuredContent": _sc(status="ok", memories=[{"memory_id": "m"}])}},
            },
            "completed",
        ),
        ({"result": {"data": {"structuredContent": _sc(memories=[]), "isError": False}}}, None),
    ],
)
def test_provider_data_accepts_legacy_completed_and_replayed_success(value, host_status):
    from integrations.paperclip.common import provider_data

    result = value["result"]
    expected = result.get("data", result)["structuredContent"]
    assert value.get("status", "completed") in {"completed", "replayed"}
    assert provider_data(value) == expected
    assert expected["request_id"] == "request-1"
    assert value.get("status") == host_status


@pytest.mark.parametrize(
    "status",
    [
        "pending",
        "approval_required",
        "approved",
        "approved_only",
        "denied",
        "declined",
        "failed",
        "stale",
        "executing",
        "cancelled",
        "expired",
        "unknown-status",
        "Completed",
        "completed ",
        None,
        200,
        True,
        ["completed"],
    ],
)
def test_provider_data_rejects_non_terminal_or_failed_host_status(status):
    from integrations.paperclip.common import AcceptanceError, provider_data

    nested = {"data": {"isError": False, "structuredContent": _sc(status="ok", memory_id="m")}}
    for value in (
        {"status": status, "result": nested},
        {"status": status, "result": {"structuredContent": _sc(memory_id="m"), "isError": False}},
        {"status": status, **nested},
        {"status": status},
        {"status": status, "actionRequestId": "synthetic-action", "request": {"id": "synthetic-request"}},
    ):
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) == "PROVIDER_NOT_SUCCESSFUL"
        assert caught.value.reason is None


def test_provider_data_rejects_conflicting_error_and_is_error_across_wrappers():
    from integrations.paperclip.common import AcceptanceError, provider_data

    good = {"isError": False, "structuredContent": _sc(memory_id="m")}
    conflicting = [
        {"status": "completed", "error": "private-marker", "result": good},
        {"status": "replayed", "result": {**good, "error": {"code": "private-marker"}}},
        {"status": "completed", "result": {"data": {**good, "error": "private-marker"}}},
        {"status": "completed", "result": {"isError": True, "structuredContent": _sc(memory_id="m")}},
        {"status": "replayed", "result": {"data": {"isError": True, "structuredContent": _sc(memory_id="m")}}},
        {"status": "completed", "result": {"isError": False, "data": {**good, "isError": True}}},
        {"status": "completed", "result": {"isError": False, "data": {**good, "isError": True, "error": None}}},
        {"status": "completed", "result": {"isError": 1, "structuredContent": _sc(memory_id="m")}},
        {"status": "completed", "result": {"isError": "false", "structuredContent": _sc(memory_id="m")}},
        {"status": "completed", "result": {"isError": 0, "structuredContent": _sc(memory_id="m")}},
        {"status": "completed", "result": {"isError": None, "structuredContent": _sc(memory_id="m")}},
        {"status": "completed", "result": {"data": {"isError": "false", "structuredContent": _sc(memory_id="m")}}},
        {"error": "HTTP_502", "reason": "mcp_remote_fetch_failed"},
        {"error": "HTTP_502", "reason": "mcp_remote_status", "upstream_status": 401},
        {
            "status": "replayed",
            "result": {
                "isError": False,
                "data": {"isError": False, "structuredContent": _sc(memory_id="m")},
                "error": None,
            },
        },
    ]
    for value in conflicting:
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) == "PROVIDER_NOT_SUCCESSFUL"
        assert "private-marker" not in str(caught.value)


def test_provider_data_rejects_ambiguous_or_untyped_success_shapes():
    from integrations.paperclip.common import AcceptanceError, provider_data

    data = _sc(memory_id="m")
    normalized = {"isError": False, "structuredContent": data}
    ambiguous = [
        {"status": "completed", "result": {"data": normalized, "structuredContent": data}},
        {"status": "replayed", "result": {"data": {"structuredContent": data}, "structuredContent": data}},
        {
            "status": "completed",
            "result": {"data": {"structuredContent": _sc(memory_id="other")}, "structuredContent": data},
        },
        {"status": "completed", "result": {"data": None, "structuredContent": data}},
    ]
    for value in ambiguous:
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) == "PROVIDER_RESULT_INVALID"
    for value in (
        {"status": "completed", "result": {"data": [data], "structuredContent": data}},
        {"status": "completed", "result": {"data": "private-marker"}},
        {"status": "completed", "result": {"data": ["private-marker"]}},
        {"status": "completed", "result": []},
        {"status": "completed", "result": "private-marker"},
        {"status": "completed", "result": None},
        {"status": "completed", "structuredContent": data, "isError": False},
    ):
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) in {"PROVIDER_NOT_SUCCESSFUL", "PROVIDER_RESULT_INVALID"}
        assert "private-marker" not in str(caught.value)


def test_provider_data_rejects_invalid_provider_schema():
    from integrations.paperclip.common import AcceptanceError, provider_data

    def normalized(content):
        return {"status": "completed", "result": {"data": {"isError": False, "structuredContent": content}}}

    invalid = [
        normalized(_sc(status="error", error={"code": "NOT_FOUND_OR_FORBIDDEN", "message": "private-marker"})),
        normalized({**_sc(status="error", memory_id="m")}),
        normalized(_sc(status="failed", memory_id="m")),
        normalized(_sc(status="OK", memory_id="m")),
        normalized(_sc(status="unknown", memory_id="m")),
        normalized(_sc(status=None, memory_id="m")),
        normalized(_sc(status=200, memory_id="m")),
        normalized({"schema_version": "1.0", "memory_id": "m"}),
        normalized({"schema_version": "1.0", "request_id": "", "memory_id": "m"}),
        normalized({"schema_version": "1.0", "request_id": None, "memory_id": "m"}),
        normalized({"schema_version": "1.0", "request_id": 7, "memory_id": "m"}),
        normalized({"schema_version": "1.0", "request_id": "request-1"}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memory_id": ""}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memory_id": None}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memory_id": 5}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memories": {"memory_id": "m"}}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memories": "private-marker"}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memories": None}),
        normalized({"schema_version": "2.0", "request_id": "request-1", "memory_id": "m"}),
        normalized({"schema_version": 1.0, "request_id": "request-1", "memory_id": "m"}),
        normalized({"request_id": "request-1", "memory_id": "m"}),
        normalized({"schema_version": "1.0", "request_id": "request-1", "memory_id": "m", "error": None}),
        {"status": "completed", "result": {"data": {"isError": False, "structuredContent": "private-marker"}}},
        {"status": "completed", "result": {"data": {"isError": False, "structuredContent": [_sc(memory_id="m")]}}},
        {"status": "completed", "result": {"data": {"isError": False, "structuredContent": None}}},
        {"status": "completed", "result": {"data": {"isError": False}}},
        {"status": "completed", "result": {"data": {"isError": False, "structuredContent": {}}}},
    ]
    for value in invalid:
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) == "PROVIDER_RESULT_INVALID"
        assert caught.value.reason is None
        assert "private-marker" not in str(caught.value)


def test_provider_data_never_takes_control_actions_outages_or_non_dicts_as_success():
    from integrations.paperclip.common import AcceptanceError, provider_data

    data = _sc(memory_id="m")
    rejected = [
        {"status": "completed", "request": {"id": "synthetic-action", "status": "executed"}},
        {"status": "replayed", "actionRequestId": "synthetic-action"},
        {"status": "completed", "approvalId": "synthetic-approval", "decision": "approve"},
        {"status": "completed", "result": {"actionRequest": {"id": "synthetic-action"}}},
        {"status": "completed", "result": {"data": {"actionRequest": {"id": "synthetic-action"}}}},
        {"error": "API_TRANSPORT_OR_FORMAT"},
        {"error": "HTTP_500"},
        {"error": "HTTP_502", "reason": "tool_error", "provider_code": "NOT_FOUND_OR_FORBIDDEN"},
        {"value": {"status": "completed", "result": {"data": {"structuredContent": data}}}},
        {"result": {"data": {"structuredContent": data}}, "isError": True},
        {},
        {"status": "completed"},
        {"result": {}},
        {"result": {"data": {}}},
        None,
        [],
        "private-marker",
        200,
        True,
        [data],
    ]
    for value in rejected:
        with pytest.raises(AcceptanceError) as caught:
            provider_data(value)
        assert str(caught.value) in {"PROVIDER_NOT_SUCCESSFUL", "PROVIDER_RESULT_INVALID"}
        assert caught.value.reason is None
        assert caught.value.upstream_status is None
        assert "private-marker" not in str(caught.value) and "synthetic" not in str(caught.value)


def test_provider_data_is_pure_and_does_not_reach_host_or_network(monkeypatch):
    """Unwrapping must not create sessions, call approvals or retry through any API."""
    import integrations.paperclip.common as common

    def forbidden(*args, **kwargs):
        raise AssertionError("provider_data must not invoke the host")

    monkeypatch.setattr(common.Api, "call", forbidden)
    monkeypatch.setattr(common.httpx.Client, "request", forbidden)
    monkeypatch.setattr(common.httpx.Client, "__init__", forbidden)
    data = _sc(status="ok", memory_id="m")
    value = {"status": "completed", "result": {"data": {"isError": False, "structuredContent": data}}}
    snapshot = json_dumps(value)
    assert common.provider_data(value) == data
    assert json_dumps(value) == snapshot, "provider_data must not mutate the envelope"
    with pytest.raises(common.AcceptanceError):
        common.provider_data({"status": "approval_required", "result": {"data": {"structuredContent": data}}})


def json_dumps(value):
    import json

    return json.dumps(value, sort_keys=True)


# JOIN-40: the real gateway adapter over the real ASGI /mcp boundary. The shared
# env fixture provides a real registry and project-bound credentials; nothing here
# starts a host, opens a socket or touches key material.
from tests.test_project_memory import env as env  # noqa: E402,F401


async def test_join40_callback(request):
    import httpx

    from integrations.paperclip.common import AcceptanceError, provider_data
    from strata_memory.remote.server import RemoteSettings, create_app
    from tests.test_project_memory import payload, store

    env = request.getfixturevalue("env")
    _, registry, tokens, _ = env
    token = tokens["a"]
    app = create_app(registry, RemoteSettings(allowed_hosts=("testserver",)))
    request_headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

    def message(arguments):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "strata_remember", "arguments": arguments},
        }

    # The host revokes the grant only once a second successful, distinct write has
    # committed and before the server serializes and releases its acknowledgement.
    committed = []
    original = app.facade.call

    async def revoke_after_second_write(live_token, name, arguments, **kwargs):
        result = await original(live_token, name, arguments, **kwargs)
        if name == "strata_remember" and not result.isError:
            committed.append(result.structuredContent)
            if len(committed) == 2:
                registry.revoke(live_token)
        return result

    app.facade.call = revoke_after_second_write
    second = payload("join40-second", fact_claim="The API gateway uses blue deployment configuration on port 8018.")
    async with app.lifespan():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as client:
            # Gateway adapter: a real MCP acknowledgement is data only as a plain completed success.
            normal = await client.post("/mcp", headers=request_headers, json=message(payload("join40-first")))
            assert normal.status_code == 200
            rpc = normal.json()
            assert (
                provider_data({"status": "completed", "result": {"data": rpc["result"]}})
                == rpc["result"]["structuredContent"]
            )
            with pytest.raises(AcceptanceError) as denied:
                provider_data({"status": "denied", "result": {"data": rpc["result"]}})
            assert str(denied.value) == "PROVIDER_NOT_SUCCESSFUL"

            # Same boundary, same credential shape: the write commits, the grant is revoked, the reply is withheld.
            interrupted = await client.post("/mcp", headers=request_headers, json=message(second))

    assert len(committed) == 2 and committed[0]["memory_id"] != committed[1]["memory_id"]
    # Decisive: a revoked credential yields a safe denial, never a 200 carrying provider data.
    assert interrupted.status_code in (401, 403)
    assert interrupted.headers["cache-control"] == "no-store"
    assert set(interrupted.json()) == {"error", "request_id"}
    assert interrupted.json()["error"] in {"UNAUTHENTICATED", "FORBIDDEN"}
    # The echoed request_id is the server's public correlation id; everything provider-bound stays private.
    private = (token, "amber", "blue deployment", *(ack["memory_id"] for ack in committed))
    assert all(value not in interrupted.text for value in private)
    with pytest.raises(AcceptanceError) as withheld:
        provider_data({"status": "completed", "result": {"data": interrupted.json()}})
    assert str(withheld.value) == "PROVIDER_NOT_SUCCESSFUL"
    # Only the acknowledgement was withheld; the committed write is not rolled back.
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 2
