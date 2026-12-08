"""Local acceptance helpers. Never print upstream payloads or credentials."""

import json
from urllib.parse import urlsplit

import httpx


class AcceptanceError(Exception):
    def __init__(self, message, *, reason=None, upstream_status=None, provider_code=None):
        super().__init__(message)
        self.reason = reason
        self.upstream_status = upstream_status
        self.provider_code = provider_code


class Api:
    def __init__(self, base, *, board_origin=True):
        url = urlsplit(base)
        if (
            url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username is not None
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
        ):
            raise ValueError("Acceptance requires an isolated loopback HTTP origin")
        self.base = base.rstrip("/")
        self.board_origin = board_origin
        self.client = httpx.Client(trust_env=False, follow_redirects=False, timeout=60)

    def call(self, method, path, data=None, *, token=None, gateway=False, expected=(200, 201, 202)):
        headers = {"Origin": self.base} if self.board_origin else {}
        if token:
            headers["x-paperclip-tool-gateway-token" if gateway else "Authorization"] = (
                token if gateway else "Bearer " + token
            )
        try:
            response = self.client.request(method, self.base + path, json=data, headers=headers)
            if response.status_code not in expected:
                try:
                    error = response.json()
                except Exception:
                    error = {}
                reason = error.get("reasonCode") if isinstance(error, dict) else None
                allowed = {
                    "mcp_remote_status",
                    "mcp_remote_fetch_failed",
                    "tool_error",
                    "deny_default",
                    "deny_connection_not_installed",
                    "tool_not_available",
                    "tool_not_found",
                    "tool_access_denied",
                    "formal_approval_required",
                    "action_request_invalidated",
                    "approved_tool_target_changed",
                    "action_not_pending",
                    "action_scope_mismatch",
                    "approval_path_missing",
                    "approval_required",
                    "action_requires_approval",
                }
                status = error.get("status") if isinstance(error, dict) else None
                raise AcceptanceError(
                    f"HTTP_{response.status_code}",
                    reason=reason if reason in allowed else None,
                    upstream_status=status if status in (401, 403) else None,
                    provider_code=parse_provider_error(error.get("error")) if reason == "tool_error" else None,
                )
            return response.json()
        except AcceptanceError:
            raise
        except Exception:
            raise AcceptanceError("API_TRANSPORT_OR_FORMAT") from None


def provider_data(value):
    result = value.get("result") if isinstance(value, dict) else None
    if not isinstance(result, dict) or result.get("isError"):
        raise AcceptanceError("PROVIDER_NOT_SUCCESSFUL")
    result = result.get("data", result)
    if not isinstance(result, dict) or result.get("isError"):
        raise AcceptanceError("PROVIDER_NOT_SUCCESSFUL")
    data = result.get("structuredContent")
    if not isinstance(data, dict) or data.get("schema_version") != "1.0" or "error" in data:
        raise AcceptanceError("PROVIDER_RESULT_INVALID")
    return data


def provider_error(response, code):
    """Only a structured provider rejection proves the data-boundary check."""
    if "value" not in response and response.get("error") == "HTTP_502" and response.get("reason") == "tool_error":
        return response.get("provider_code") == code
    value = response.get("value", {})
    result = value.get("result", {})
    result = result.get("data", result)
    return result.get("isError") is True and result.get("structuredContent", {}).get("error", {}).get("code") == code


def credential_rejected(response):
    return (
        response.get("error") == "HTTP_502"
        and response.get("reason") == "mcp_remote_status"
        and response.get("upstream_status") in (401, 403)
        and "value" not in response
    )


def parse_provider_error(raw):
    """Extract only known codes from the host's JSON-encoded provider error."""
    try:
        data = json.loads(raw)
        if data.get("schema_version") == "1.0" and data.get("status") == "error":
            code = data.get("error", {}).get("code")
            if code in {"NOT_FOUND_OR_FORBIDDEN", "INVALID_ARGUMENT"}:
                return code
    except (ValueError, TypeError, AttributeError):
        pass
    return None
