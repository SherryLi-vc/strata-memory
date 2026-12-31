import asyncio
import json
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import sleep

import pytest

from strata_memory.algorithms import budget_contracts as b
from strata_memory.algorithms import decision_contracts as d
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.local_budget import LocalBudget
from strata_memory.intelligence.local_route import decide_local
from strata_memory.intelligence.providers.systemone import Deployment, parse, register_systemone
from strata_memory.intelligence.registry import ProviderRegistry

MODEL = "Intern-Decision-0.8B"
SCOPE = b.BudgetScope("", "user", "bind", "project", "memory", None)
BUDGET = b.ReservationRequest(
    "strata.budget/1",
    b.BudgetBinding("one", "day", "test", SCOPE, "principal", 1, 1, b.BudgetModel("systemone", MODEL)),
    "0.1",
)
QUERY = d.DecisionRequest(
    "strata.decision/1",
    "one",
    "shadow",
    "test",
    (
        d.NoulQuestion("a", "noul", "yes?"),
        d.ChoiceQuestion("b", "choice", "select", (d.ChoiceCriterion("Z", "last"), d.ChoiceCriterion("A", "first"))),
        d.ScoreQuestion("c", "score", "rate", ("1", "2")),
    ),
    d.RequestedModel("systemone", MODEL),
    d.DecisionScope(**asdict(SCOPE)),
    "private-ref",
    None,
)
BODY = {
    "model": MODEL,
    "usage": {"input_tokens": 20, "output_tokens": 10},
    "answers": {
        "a": {"type": "noul", "noul": 0.7},
        "b": {"type": "choice", "choice": "A", "probabilities": {"A": 0.8, "Z": 0.2}, "confidence": 0.6},
        "c": {
            "type": "score",
            "score": 0.75,
            "legend": ["1", "2"],
            "probabilities": {"0": 0.25, "1": 0.75},
            "confidence": 0.5,
        },
    },
}
DATA = json.dumps(BODY).encode()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"0.75", b"0.76"),
        (b'"1", "2"', b'"2", "1"'),
        (b"0.8B", b"2B"),
        (b"20", b"true"),
        (b"0.7}", b"NaN}"),
        (b'"usage":', b'"usage":{}, "usage":'),
        (b'"A": 0.8', b'"A": 0.1'),
        (b'"noul": 0.7', b'"noul": "0.7"'),
    ],
)
def test_reject(old, new):
    dep = Deployment(MODEL, "rev", "cal")
    assert parse(QUERY, dep, DATA).status == "ok"
    with pytest.raises(ValueError):
        parse(QUERY, dep, DATA.replace(old, new, 1))


@pytest.mark.parametrize(
    "mode", ["ok", "timeout", "malformed", "redirect", "limit", "revoke", "denied", "uncertain", "pre", "disabled"]
)
def test_route(tmp_path, mode, monkeypatch):
    seen = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["content-length"])))))
            self.send_response(307 if mode == "redirect" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Location", "/again")
            self.end_headers()
            if mode == "timeout":
                sleep(0.6)
            else:
                self.wfile.write({"limit": DATA + b" " * 262144, "malformed": b"{}"}.get(mode, DATA))

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            reg = ProviderRegistry()
            dep = Deployment(MODEL, "rev", "cal", server.server_port)

            def approve(deployment, req):
                assert deployment == dep
                return (
                    mode != "denied" and not (mode == "pre" and req.reservation_id) and not (mode == "revoke" and seen)
                )

            register_systemone(reg, dep, approve)
            db = LocalBudget.create(tmp_path / "ledger", "0.10", {"test": "0.10"}, {"day": "0.10"})
            config = CapabilityConfig(mode != "disabled", "systemone", MODEL)

            def observe(row, out):
                if mode == "uncertain":
                    return None
                return b.Settlement(
                    row.reservation_id,
                    "one",
                    "0",
                    b.UsageSource("receipt", "provider_usage", MODEL, "systemone", "rev"),
                    "cost_confirmed",
                )

            def run():
                return asyncio.run(
                    decide_local(
                        QUERY,
                        BUDGET,
                        config,
                        registry=reg,
                        ledger=db,
                        permit=lambda *_: True,
                        accountant=lambda *_: True,
                        observe=observe,
                        prove=lambda *_: True,
                        timeout_ms=300 if mode == "timeout" else 2000,
                    )
                )

            result = run()
            if mode == "ok":
                assert result.status == "ok", result
                assert result.answers[1].choice == "A" and result.answers[2].score == 0.75
                assert result.model.model_revision == "rev" and result.usage.cost is None
            else:
                assert result.status != "ok"
            assert run().status != "ok"
            if mode in ("disabled", "pre", "denied"):
                assert not seen
                return
            assert len(seen) == 1
            path, body = seen[0]
            assert path == "/v1/systemone" and set(body) == {"state", "model", "questions"}
            assert list(body["questions"]["b"]["criteria"]) == ["Z", "A"]
            assert body["questions"]["c"]["criteria"] == ["1", "2"]
            assert db.apply(BUDGET, authorize=lambda *_: True).reservation.state == (
                "uncertain" if mode == "uncertain" else "settled"
            )
        finally:
            server.shutdown()
            thread.join()
