import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from strata_memory.algorithms import budget_contracts as b
from strata_memory.application import assessment as a
from strata_memory.application.host_pack import compose
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers.systemone import Deployment, register_systemone
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_duplicate_review import populate
from tests.test_forget_export import env as env
from tests.test_host_background import setup as setup
from tests.test_host_shadow import compare, ready
from tests.test_local_assessment import run
from tests.test_local_budget import allow, request
from tests.test_local_budget import db as db

MODEL = "Intern-Decision-2B"
PROJECT = b.BudgetScope("tenant", "user", "project", "project", "shared", "checkout")


@pytest.fixture
def service(db):
    received = []
    prompts = []
    actions = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(body)
            if actions:
                actions[0]()
            answers = {}
            for key, q in body["questions"].items():
                label = {
                    "relation": "supersedes",
                    "kind": "fact",
                    "importance": "high",
                    "novelty": "normal",
                    "duplicate": "no",
                    "needs_review": "no",
                    "c0": "irrelevant",
                }.get(key, "unknown")
                answers[key] = {
                    "type": "choice",
                    "choice": label,
                    "probabilities": {k: int(k == label) for k in q["criteria"]},
                    "confidence": 1,
                }
            data = json.dumps(
                dict(model=MODEL, answers=answers, usage=dict(input_tokens=100, output_tokens=25))
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:

            def factory(scope, revision="r1"):
                reg = ProviderRegistry()
                register_systemone(reg, Deployment(MODEL, "r1", "cal", server.server_port), allow)
                budget = request()
                budget = replace(
                    budget, binding=replace(budget.binding, scope=scope, model=b.BudgetModel("systemone", MODEL))
                )

                def observe(row, out):
                    return b.Settlement(
                        row.reservation_id,
                        "one",
                        "0",
                        b.UsageSource("receipt", "provider_usage", MODEL, "systemone", "r1"),
                        "cost_confirmed",
                    )

                def permit(binding, query):
                    prompts.append(query)
                    return binding.scope == scope

                return a.LocalRoute(
                    budget,
                    CapabilityConfig(True, "systemone", MODEL, revision),
                    reg,
                    db,
                    permit,
                    allow,
                    observe,
                    allow,
                    4000,
                )

            yield factory, received, prompts, actions
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("purpose", ["salience", "decision"])
def test_personal(purpose, service, env):
    factory, received, prompts, _ = service
    old, mid = populate(env, "Use 15 seconds", "Use 30 seconds")
    kwargs = {}
    if purpose == "decision":
        with env[1]._conn() as conn:
            conn.execute("UPDATE memories SET memory_type='decision_record'")
        kwargs["prior"] = old
    before = run(env, mid, **kwargs)
    route = factory(a.local_scope(env[0], "person", ""))
    result = run(env, mid, route=route, **kwargs)
    assert len(received) == 1 and prompts[-1].purpose == purpose
    assert result["model_suggestion"] == ("retain" if purpose == "salience" else "supersedes")
    assert result["requires_review"] and not result["calibrated"]
    assert result["rule"] == before["rule"] and run(env, mid, **kwargs) == before
    assert not env[1].get_by_id(mid)["supersedes_id"]
    assert "seconds" not in json.dumps(result)


@pytest.mark.parametrize("mode", ["ok", "scope", "revoke", "revision", "budget", "broken", "disabled"])
def test_project(mode, service, setup):
    factory, received, prompts, actions = service
    path = ready(setup)
    before = compose(path, "handoff", 8192, 128, len)
    base = compare(path)
    route = factory(
        replace(PROJECT, module_id=None) if mode == "scope" else PROJECT, "old" if mode == "revision" else "r1"
    )
    if mode == "revoke":
        actions.append(lambda: setup[4].revoke(setup[3]))
        with pytest.raises(ValueError):
            compare(path, decision_route=route)
        assert len(received) == 1
        return
    options = {"budget": 1} if mode == "budget" else {"model_dir": "/bad"} if mode == "broken" else {}
    report = compare(path, decision_route=None if mode == "disabled" else route, **options)
    if mode == "ok":
        assert len(received) == 1 and prompts[-1].purpose == "retrieval"
        assert report["jev"] == "measured" and report["sent_requests"] == 1
        assert report["relevance"][0]["relevance"] == "irrelevant"
        assert report["task"] == base["task"] and report["baseline"] == base["baseline"]
        state = json.loads(received[0]["state"])
        assert set(state) == {"task", "candidates"}
        assert state["candidates"]["c0"] == setup[7] and setup[7] not in json.dumps(report)
        assert "unrelated" not in str(state) and "restricted" not in str(state)
        again = compare(path, decision_route=route)
        assert again["jev"] == "unavailable" and len(received) == 1
    else:
        assert not received and "relevance" not in report
        assert report["jev"] == {
            "budget": "no_candidates",
            "broken": "upstream_unavailable",
            "disabled": "disabled",
        }.get(mode, "unavailable")
    assert before == compose(path, "handoff", 8192, 128, len)
