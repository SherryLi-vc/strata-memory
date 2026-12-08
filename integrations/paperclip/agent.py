"""Deterministic process Agent for real Paperclip runs; not a model evaluation."""

import json
import os
import time
from pathlib import Path

from integrations.paperclip.common import AcceptanceError, Api


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.chmod(0o600)
    temporary.replace(path)


def main():
    state = Path(os.environ["STRATA_ACCEPTANCE_AGENT_DIR"])
    api = Api(os.environ["PAPERCLIP_API_URL"])
    auth = os.environ["PAPERCLIP_API_KEY"]
    session = None
    try:
        session = api.call(
            "POST",
            "/api/tool-gateway/sessions",
            {
                "companyId": os.environ["PAPERCLIP_COMPANY_ID"],
                "agentId": os.environ["PAPERCLIP_AGENT_ID"],
                "runId": os.environ["PAPERCLIP_RUN_ID"],
                "ttlMs": 600000,
                "issueId": json.loads((state / "issue.json").read_text())["id"],
            },
            token=auth,
        )
        save(state / "ready.json", {"run_id": os.environ["PAPERCLIP_RUN_ID"], "session_id": session["sessionId"]})
        last = None
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            if (state / "stop").exists():
                break
            command_path = state / "command.json"
            if not command_path.exists():
                time.sleep(0.1)
                continue
            command = json.loads(command_path.read_text())
            if command["sequence"] == last:
                time.sleep(0.1)
                continue
            last = command["sequence"]
            try:
                if command["operation"] == "list":
                    value = api.call("GET", "/api/tool-gateway/tools", token=session["token"], gateway=True)
                else:
                    value = api.call(
                        "POST", "/api/tool-gateway/tools/call", command["payload"], token=session["token"], gateway=True
                    )
                save(state / "result.json", {"sequence": last, "value": value})
            except AcceptanceError as exc:
                save(
                    state / "result.json",
                    {
                        "sequence": last,
                        "error": str(exc),
                        "reason": exc.reason,
                        "upstream_status": exc.upstream_status,
                        "provider_code": exc.provider_code,
                    },
                )
        print("Synthetic gateway Agent completed")
    except Exception:
        save(state / "failed.json", {"error": "AGENT_ACCEPTANCE_FAILED"})
        raise SystemExit(1) from None
    finally:
        if session:
            try:
                api.call(
                    "POST",
                    f"/api/tool-gateway/sessions/{session['sessionId']}/revoke",
                    {"companyId": os.environ["PAPERCLIP_COMPANY_ID"]},
                    token=auth,
                )
            except AcceptanceError:
                pass
        api.client.close()


if __name__ == "__main__":
    main()
