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
