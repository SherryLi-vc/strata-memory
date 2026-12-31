"""Isolated real Paperclip process-Agent/Gateway acceptance (synthetic data only).

Run with the remote extra installed and a prepared, fixed upstream checkout.
No direct Paperclip DB writes, cloud model calls or third-party instances.
"""

import argparse
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import psutil

from integrations.paperclip.agent import save
from integrations.paperclip.common import (
    AcceptanceError,
    Api,
    credential_rejected,
    parse_provider_error,
    provider_data,
    provider_error,
)
from strata_memory.governance.project_access import ProjectAccessRegistry

UPSTREAM_SHA = "39ab339c76103f7731d7c6a9e81910985f3516a5"
REPO = Path(__file__).resolve().parents[2]


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(fn, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.15)
    raise AcceptanceError("WAIT_TIMEOUT")


def halt(process):
    if not process:
        return
    descendants = []
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        pass
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    # Each launch owns its process group, including children left by a crashed parent.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    for child in descendants:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(descendants, timeout=5)
    for child in alive:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(alive, timeout=5)
    if alive:
        raise AcceptanceError("CHILD_CLEANUP_FAILED")
    # The parent may have vanished before descendant enumeration. Verify the
    # owned group independently rather than certifying an empty snapshot.
    for force in (False, True):
        if force:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
    raise AcceptanceError("PROCESS_GROUP_CLEANUP_FAILED")


class Acceptance:
    def __init__(self, checkout, root):
        if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip() != UPSTREAM_SHA:
            raise AcceptanceError("UPSTREAM_REVISION_MISMATCH")
        if subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=checkout, text=True
        ).strip():
            raise AcceptanceError("UPSTREAM_DIRTY")
        root.mkdir(mode=0o700, parents=False, exist_ok=False)
        self.checkout, self.root = checkout, root
        self.paper_port, self.strata_port, self.db_port = port(), port(), port()
        self.api = Api(f"http://127.0.0.1:{self.paper_port}")
        self.paper = self.strata = None
        self.files = []
        self.agents = []
        self.connections = []
        self.tokens = {}
        self.companies = {}
        self.evidence = {
            "paperclip_sha": UPSTREAM_SHA,
            "strata_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
            "agent_mode": "deterministic_process",
            "approval_mode": "board_api",
            "checks": [],
        }
        self.registry = ProjectAccessRegistry(root / "strata-access.db")

    def check(self, name, condition=True, **details):
        if not condition:
            raise AcceptanceError(name)
        self.evidence["checks"].append({"name": name, "passed": True, **details})
        print("PASS " + name, flush=True)

    def launch(self, command, env, cwd, logname):
        log = open(self.root / logname, "ab")
        os.chmod(log.name, 0o600)
        self.files.append(log)
        return subprocess.Popen(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def start(self):
        p = self.root
        config = {
            "$meta": {"version": 1, "updatedAt": "2026-12-08T00:00:00Z", "source": "configure"},
            "database": {
                "mode": "embedded-postgres",
                "embeddedPostgresDataDir": str(p / "db"),
                "embeddedPostgresPort": self.db_port,
                "backup": {"enabled": False, "dir": str(p / "backups")},
            },
            "logging": {"mode": "file", "logDir": str(p / "logs")},
            "server": {
                "deploymentMode": "local_trusted",
                "exposure": "private",
                "host": "127.0.0.1",
                "port": self.paper_port,
                "serveUi": False,
            },
            "telemetry": {"enabled": False},
            "updates": {"checkEnabled": False},
            "storage": {"provider": "local_disk", "localDisk": {"baseDir": str(p / "storage")}},
            "secrets": {"provider": "local_encrypted", "localEncrypted": {"keyFilePath": str(p / "master.key")}},
        }
        save(p / "config.json", config)
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        env.update(
            PAPERCLIP_HOME=str(p),
            PAPERCLIP_CONFIG=str(p / "config.json"),
            PAPERCLIP_MIGRATION_AUTO_APPLY="true",
            PAPERCLIP_MIGRATION_PROMPT="never",
            HEARTBEAT_SCHEDULER_ENABLED="false",
            PAPERCLIP_ANNOUNCEMENTS_ENABLED="false",
            PAPERCLIP_AGENT_JWT_SECRET=secrets.token_urlsafe(48),
            PAPERCLIP_TOOL_ACTION_SIGNING_SECRET=secrets.token_urlsafe(48),
        )
        self.paper = self.launch(
            ["node", "--import", "./server/node_modules/tsx/dist/loader.mjs", "server/src/index.ts"],
            env,
            self.checkout,
            "paperclip.log",
        )

        def healthy():
            if self.paper.poll() is not None:
                raise AcceptanceError("PAPERCLIP_START_FAILED")
            try:
                return self.api.call("GET", "/api/health").get("status") == "ok"
            except AcceptanceError:
                return False

        wait_for(healthy, 120)
        self.check("paperclip_real_server_ready")
        for name in ("a", "b"):
            self.registry.register(
                binding_id=name,
                project_id=name,
                memory_space_id="shared",
                tenant_id=name,
                user_id="service",
                palace=p / name,
                expires_at=time.time() + 3600,
            )
            self.tokens[name] = self.registry.issue_credential(name, expires_at=time.time() + 3600)
        self.start_strata()

    local_e5_dir = None

    def start_strata(self):
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO)}
        self.strata = self.launch(
            [
                sys.executable,
                "-m",
                "strata_memory.remote.server",
                "--registry",
                str(self.root / "strata-access.db"),
                "--port",
                str(self.strata_port),
                *(["--local-e5-dir", str(self.local_e5_dir)] if self.local_e5_dir else []),
            ],
            env,
            REPO,
            "strata.log",
        )
        api = Api(f"http://127.0.0.1:{self.strata_port}", board_origin=False)

        def healthy():
            if self.strata.poll() is not None:
                raise AcceptanceError("STRATA_START_FAILED")
            try:
                return api.call("GET", "/healthz").get("status") == "alive"
            except AcceptanceError:
                return False

        wait_for(healthy, 15)
        api.client.close()

    def count(self):
        with sqlite3.connect(self.root / "a/truth/strata.db") as conn:
            return conn.execute("SELECT count(*) FROM memories").fetchone()[0]

    def agent(self, company, name):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        result = self.api.call(
            "POST",
            f"/api/companies/{company}/agents",
            {
                "name": name,
                "role": "ceo",
                "adapterType": "process",
                "runner": "legacy",
                "adapterConfig": {
                    "command": sys.executable,
                    "args": ["-m", "integrations.paperclip.agent"],
                    "cwd": str(REPO),
                    "timeoutSec": 600,
                    "env": {"PYTHONPATH": str(REPO), "STRATA_ACCEPTANCE_AGENT_DIR": str(directory)},
                },
                "runtimeConfig": {"heartbeat": {"enabled": False}},
            },
        )
        issue = self.api.call(
            "POST",
            f"/api/companies/{company}/issues",
            {"title": "Synthetic Strata acceptance " + name, "status": "backlog", "assigneeAgentId": result["id"]},
        )
        save(directory / "issue.json", {"id": issue["id"]})
        record = {"id": result["id"], "dir": directory, "company": company, "issue_id": issue["id"]}
        self.agents.append(record)
        return record

    def run(self, agent):
        started = self.api.call(
            "POST",
            f"/api/agents/{agent['id']}/heartbeat/invoke",
            {"forceFreshSession": True, "payload": {"issueId": agent["issue_id"]}},
        )

        if not started.get("id"):
            raise AcceptanceError("AGENT_RUN_NOT_STARTED")
        agent["run_id"] = started["id"]

        def ready():
            if (agent["dir"] / "failed.json").exists():
                raise AcceptanceError("AGENT_START_FAILED")
            return (agent["dir"] / "ready.json").exists()

        wait_for(ready, 60)
        record = json.loads((agent["dir"] / "ready.json").read_text())
        agent.update(record)
        return record

    def send(self, agent, operation="list", payload=None):
        sequence = str(uuid4())
        save(agent["dir"] / "command.json", {"sequence": sequence, "operation": operation, "payload": payload})

        def response():
            path = agent["dir"] / "result.json"
            if path.exists():
                value = json.loads(path.read_text())
                if value["sequence"] == sequence:
                    return value
            return None

        return wait_for(response, 75)

    def connect(self, company, name, agents):
        result = self.api.call(
            "POST",
            f"/api/companies/{company}/tools/apps/connect",
            {
                "link": f"http://127.0.0.1:{self.strata_port}/mcp",
                "name": "Strata synthetic " + name,
                "authMode": "bearer",
                "credentialValues": {"credentials.authorization": self.tokens[name]},
            },
        )
        connection = result["connectionId"]
        self.connections.append((company, connection))
        actions = result["actions"]["readOnly"] + result["actions"]["canMakeChanges"]
        entries = {a["toolName"]: a["catalogEntryId"] for a in actions}
        self.check("three_tools_discovered_" + name, set(entries) == {"strata_remember", "strata_recall", "strata_get"})
        self.finish(company, connection, entries, agents, write=False)
        return connection, entries

    def finish(self, company, connection, entries, agents, *, write):
        return self.api.call(
            "POST",
            f"/api/companies/{company}/tools/apps/{connection}/finish",
            {
                "enabledCatalogEntryIds": [v for k, v in entries.items() if write or k != "strata_remember"],
                "askFirstCatalogEntryIds": [entries["strata_remember"]] if write else [],
                "access": {"agentIds": [a["id"] for a in agents]},
            },
        )

    def tools(self, agent):
        response = self.send(agent)
        if "error" in response:
            raise AcceptanceError("AGENT_LIST_FAILED")
        value = response["value"]
        if not isinstance(value, list):
            raise AcceptanceError("GATEWAY_LIST_SHAPE")
        return {
            t.get("upstreamToolName") or t["name"]: t["name"]
            for t in value
            if t.get("connectionId") in {connection for _, connection in self.connections}
        }

    def pending(self, company):
        return self.api.call("GET", f"/api/companies/{company}/tools/action-requests")["actionRequests"]

    def approve_write(self, agent, tool, parameters, company, *, decline=False):
        before = self.count()
        self.send(agent, "call", {"tool": tool, "parameters": parameters})
        pending = wait_for(lambda: self.pending(company))
        if len(pending) != 1:
            raise AcceptanceError("UNEXPECTED_PENDING_APPROVALS")
        request = pending[0]["request"]["id"]
        self.check("no_write_before_approval", self.count() == before, action_request_id=request)
        formal = pending[0]["request"].get("approvalId")
        if formal and not decline:
            self.api.call(
                "POST", f"/api/approvals/{formal}/approve", {"decisionNote": "Synthetic local acceptance only"}
            )
        self.api.call(
            "POST",
            f"/api/tool-gateway/action-requests/{request}/" + ("decline" if decline else "approve"),
            {"companyId": company},
        )
        if decline:
            time.sleep(0.3)
            self.check("declined_write_has_no_effect", self.count() == before)
            return None

        # The fixed host executes signed arguments on approval. A second tool
        # call is not the execution path and may correctly report already used.
        def executed():
            rows = self.api.call("GET", f"/api/companies/{company}/tools/action-requests?status=executed")[
                "actionRequests"
            ]
            return any(row["request"]["id"] == request for row in rows)

        wait_for(executed, 30)
        self.check("approved_write_committed_once", self.count() == before + 1, action_request_id=request)
        with sqlite3.connect(self.root / "a/truth/strata.db") as conn:
            row = conn.execute("SELECT id FROM memories WHERE fact_claim=?", (parameters["fact_claim"],)).fetchone()
        if row is None:
            raise AcceptanceError("APPROVED_FACT_MISSING")
        mapping = self.tools(agent)
        response = self.send(agent, "call", {"tool": mapping["strata_get"], "parameters": {"memory_id": row[0]}})
        save(self.root / "last-approved-response.json", response)
        data = provider_data(response.get("value", {}))
        self.check(
            "approved_fact_read_through_gateway",
            data["fact_claim"] == parameters["fact_claim"],
            action_request_id=request,
            memory_id=data["memory_id"],
            verification_request_id=data["request_id"],
        )
        self.api.call("POST", f"/api/tool-gateway/action-requests/{request}/approve", {"companyId": company})
        self.check("approval_replay_no_duplicate", self.count() == before + 1)
        return data

    def execute(self):
        self.start()
        for name in ("a", "b"):
            self.companies[name] = self.api.call(
                "POST", "/api/companies", {"name": "Strata acceptance " + name + " " + str(uuid4())[:8]}
            )["id"]
        a, b = self.companies["a"], self.companies["b"]
        a1 = self.agent(a, "agent-a1")
        a2 = self.agent(a, "agent-a2")
        denied = self.agent(a, "agent-no-grant")
        b1 = self.agent(b, "agent-b")
        ca, entries = self.connect(a, "a", [a1, a2])
        cb, bentries = self.connect(b, "b", [b1])
        self.run(a1)
        self.run(denied)
        self.run(b1)
        self.check("ungranted_agent_has_no_strata_tools", not any("strata" in k for k in self.tools(denied)))
        initial = self.tools(a1)
        self.check("write_off_initially", "strata_remember" not in initial)
        self.finish(a, ca, entries, [a1, a2], write=True)
        mapping = self.tools(a1)
        self.check("granted_agent_has_three_tools", set(mapping) == {"strata_remember", "strata_recall", "strata_get"})
        rejected = self.send(denied, "call", {"tool": mapping["strata_get"], "parameters": {"memory_id": "synthetic"}})
        self.check(
            "ungranted_agent_direct_call_denied",
            rejected.get("error") == "HTTP_403"
            and rejected.get("reason") in {"deny_default", "deny_connection_not_installed"},
        )
        pointer = {
            "source_repo": str(REPO),
            "source_path": "integrations/paperclip/examples/synthetic-decisions.md",
            "source_rev": subprocess.check_output(["git", "rev-parse", "8c62820"], cwd=REPO, text=True).strip(),
        }
        payload = {
            "idempotency_key": "demo-sqlite",
            "memory_type": "decision_record",
            "fact_claim": "Synthetic demo selected SQLite for its first local release.",
            "reason": "A single local deployment needs no external database service.",
            "confidence_score": 0.95,
            "source": {"kind": "manual", "ref": "synthetic-acceptance"},
            "context_tags": ["database"],
            **pointer,
        }
        self.approve_write(
            a1, mapping["strata_remember"], {**payload, "idempotency_key": "demo-declined"}, a, decline=True
        )
        first = self.approve_write(a1, mapping["strata_remember"], payload, a)
        halt(self.strata)
        self.start_strata()
        self.run(a2)
        map2 = self.tools(a2)
        got = provider_data(
            self.send(a2, "call", {"tool": map2["strata_get"], "parameters": {"memory_id": first["memory_id"]}})[
                "value"
            ]
        )
        self.check(
            "new_agent_run_recovers_reason_after_restart", got["reason"] == payload["reason"], run_id=a2["run_id"]
        )
        recall = provider_data(
            self.send(a2, "call", {"tool": map2["strata_recall"], "parameters": {"query": "SQLite database"}})["value"]
        )
        self.check("new_agent_recalls_decision", first["memory_id"] in [m["memory_id"] for m in recall["memories"]])
        if self.local_e5_dir:
            # No lexical overlap with the English decision or its source pointer.
            translated = provider_data(
                self.send(
                    a2,
                    "call",
                    {
                        "tool": map2["strata_recall"],
                        "parameters": {"query": "首次本地发布选择了哪一种数据库？", "limit": 1},
                    },
                )["value"]
            )
            self.check(
                "new_agent_recovers_cross_language_decision_after_restart",
                [m["memory_id"] for m in translated["memories"]] == [first["memory_id"]]
                and translated["retrieval_mode"] == "hybrid_local_e5"
                and translated["semantic"]["state"] == "used"
                and translated["semantic"]["model"] == "strata/e5-small-761b726d-v3"
                and translated["semantic"]["sent_requests"] == 0,
            )
        new = {
            **payload,
            "idempotency_key": "demo-postgres",
            "fact_claim": "Synthetic demo selected PostgreSQL after adding multiple writers.",
            "reason": "Multiple writers require the approved shared database migration.",
            "supersedes_id": first["memory_id"],
            "source_anchor": "updated-decision",
        }
        second = self.approve_write(a1, mapping["strata_remember"], new, a)
        current = provider_data(
            self.send(a2, "call", {"tool": map2["strata_recall"], "parameters": {"query": "Synthetic demo database"}})[
                "value"
            ]
        )
        self.check(
            "only_current_decision_recalled", [m["memory_id"] for m in current["memories"]] == [second["memory_id"]]
        )
        old = provider_data(
            self.send(a2, "call", {"tool": map2["strata_get"], "parameters": {"memory_id": first["memory_id"]}})[
                "value"
            ]
        )
        self.check("history_chain_preserved", old["superseded_by"] == second["memory_id"])
        bm = self.tools(b1)
        br = provider_data(
            self.send(b1, "call", {"tool": bm["strata_recall"], "parameters": {"query": "SQLite PostgreSQL"}})["value"]
        )
        self.check("other_company_empty_recall", not br["memories"])
        foreign = self.send(b1, "call", {"tool": bm["strata_get"], "parameters": {"memory_id": first["memory_id"]}})
        save(self.root / "foreign-response.json", foreign)
        self.check(
            "other_company_id_denied",
            provider_error(foreign, "NOT_FOUND_OR_FORBIDDEN"),
        )
        override = self.send(
            b1, "call", {"tool": bm["strata_get"], "parameters": {"memory_id": first["memory_id"], "project_id": "a"}}
        )
        save(self.root / "override-response.json", override)
        self.check("scope_override_denied", provider_error(override, "INVALID_ARGUMENT"))
        self.finish(b, cb, bentries, [b1], write=True)
        bm = self.tools(b1)
        self.send(b1, "call", {"tool": bm["strata_remember"], "parameters": {**new, "idempotency_key": "cross-scope"}})
        pending = wait_for(lambda: self.pending(b))
        request = pending[0]["request"]
        if request.get("approvalId"):
            self.api.call(
                "POST", f"/api/approvals/{request['approvalId']}/approve", {"decisionNote": "Synthetic rejection check"}
            )
        resolution = self.api.call(
            "POST", f"/api/tool-gateway/action-requests/{request['id']}/approve", {"companyId": b}
        )
        save(self.root / "cross-scope-resolution.json", resolution)
        self.check(
            "cross_scope_supersede_denied",
            resolution.get("status") == "failed"
            and parse_provider_error(resolution.get("error")) == "NOT_FOUND_OR_FORBIDDEN",
        )
        with sqlite3.connect(self.root / "b/truth/strata.db") as conn:
            self.check("cross_scope_has_no_write", conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0)
        self.api.call("POST", f"/api/tool-connections/{ca}/catalog/refresh", {})
        self.check("refresh_does_not_expand_tools", set(self.tools(a2)) == set(map2))
        self.approve_write(
            a1, mapping["strata_remember"], {**payload, "idempotency_key": "refresh-probe"}, a, decline=True
        )
        self.check("refresh_preserves_ask_first")
        halt(self.strata)
        self.check("paperclip_health_survives_memory_outage", self.api.call("GET", "/api/health")["status"] == "ok")
        self.check(
            "paperclip_run_query_survives_outage",
            self.api.call("GET", f"/api/heartbeat-runs/{a2['run_id']}")["id"] == a2["run_id"],
        )
        outage = self.send(a2, "call", {"tool": map2["strata_get"], "parameters": {"memory_id": second["memory_id"]}})
        self.check(
            "agent_reports_memory_unavailable",
            outage.get("error") == "HTTP_502" and outage.get("reason") == "mcp_remote_fetch_failed",
        )
        self.start_strata()
        restored = provider_data(
            self.send(a2, "call", {"tool": map2["strata_get"], "parameters": {"memory_id": second["memory_id"]}}).get(
                "value", {}
            )
        )
        self.check("restored_service_reads_existing_fact", restored["memory_id"] == second["memory_id"])
        self.registry.revoke(self.tokens["a"])
        revoked = self.send(a2, "call", {"tool": map2["strata_get"], "parameters": {"memory_id": second["memory_id"]}})
        save(self.root / "revoked-response.json", revoked)
        self.check(
            "provider_revocation_blocks_gateway",
            credential_rejected(revoked),
        )

    def cleanup(self):
        errors = []

        def attempt(label, fn):
            try:
                fn()
            except Exception:
                errors.append(label)

        for _, connection in self.connections:
            attempt(
                "disable_connection",
                lambda: self.api.call("PATCH", f"/api/tool-connections/{connection}", {"status": "disabled"}),
            )
        for agent in self.agents:
            attempt("stop_agent", lambda: (agent["dir"] / "stop").touch())
        for token in self.tokens.values():
            attempt("revoke_provider", lambda: self.registry.revoke(token))
        time.sleep(0.5)
        for agent in self.agents:
            if agent.get("session_id"):
                attempt(
                    "revoke_session",
                    lambda: self.api.call(
                        "POST",
                        f"/api/tool-gateway/sessions/{agent['session_id']}/revoke",
                        {"companyId": agent["company"]},
                    ),
                )
            if agent.get("run_id"):
                # Completed runs need not be cancelled; no run ID is inferred.
                def cancel():
                    run = self.api.call("GET", f"/api/heartbeat-runs/{agent['run_id']}")
                    if run["status"] in {"running", "queued"}:
                        self.api.call("POST", f"/api/heartbeat-runs/{agent['run_id']}/cancel", {})

                attempt("cancel_run", cancel)
        attempt("stop_strata", lambda: halt(self.strata))
        attempt("stop_paperclip", lambda: halt(self.paper))
        for log in self.files:
            attempt("close_log", log.close)
        attempt("close_client", self.api.client.close)
        self.evidence["cleanup"] = {"passed": not errors, "failed_steps": errors}
        if errors:
            self.evidence["status"] = "failed"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--local-e5-dir", type=Path)
    args = parser.parse_args()
    suite = Acceptance(args.checkout.resolve(), args.state_root.resolve())
    suite.local_e5_dir = args.local_e5_dir.resolve() if args.local_e5_dir else None
    try:
        suite.execute()
        suite.evidence["status"] = "passed"
    except Exception as exc:
        suite.evidence["status"] = "failed"
        suite.evidence["failure"] = str(exc) if isinstance(exc, AcceptanceError) else type(exc).__name__
        if isinstance(exc, AcceptanceError):
            suite.evidence["reason"] = exc.reason
        print("FAIL " + suite.evidence["failure"], flush=True)
    finally:
        suite.cleanup()
        save(suite.root / "evidence.json", suite.evidence)
    raise SystemExit(0 if suite.evidence["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
