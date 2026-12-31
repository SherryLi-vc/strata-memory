"""Opt-in loopback text Decisions. Deployment trust and accounting belong to the host."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from ...algorithms import decision_contracts as d
from ...governance.secrets import contains_secret
from .openrouter_jev import _answer_values, _identity, _load_payload, _token

_LIMIT = 262144


def _require(ok):
    if not ok:
        raise ValueError("INVALID_SYSTEMONE")


@dataclass(frozen=True, slots=True)
class Deployment:
    model: str
    revision: str
    calibration: str
    port: int = 23333

    def __post_init__(self):
        _require(
            type(self.model) is str
            and self.model in ("Intern-Decision-0.8B", "Intern-Decision-2B", "Intern-Decision-4B")
        )
        _require(_identity(self.revision) and _identity(self.calibration))
        _require(type(self.port) is int and 1024 <= self.port <= 65535)


def encode(request):
    questions = {}
    for q in request.questions:
        item = {"type": q.type, "instructions": q.instructions}
        if q.type == "choice":
            item["criteria"] = {c.label: c.description for c in q.criteria}
        elif q.type == "score":
            item["criteria"] = list(q.criteria)
        questions[q.id] = item
    body = json.dumps(
        {"model": request.model.requested_model, "state": request.state, "questions": questions},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    data = body.encode()
    _require(len(data) <= _LIMIT and not contains_secret(body))
    return data


def parse(request, deployment, data):
    obj = _load_payload(data)
    _require(type(obj) is dict and set(obj) == {"model", "answers", "usage"})
    _require(
        request.model.gateway == "systemone"
        and _identity(obj["model"]) == deployment.model == request.model.requested_model
    )
    usage = obj["usage"]
    _require(type(usage) is dict and set(usage) == {"input_tokens", "output_tokens"})
    counts = [_token(usage[k]) for k in ("input_tokens", "output_tokens")]
    _require(None not in counts)
    raw = obj["answers"]
    _require(type(raw) is dict and set(raw) == {q.id for q in request.questions})
    answers = []
    for q in request.questions:
        ans = raw[q.id]
        _require(type(ans) is dict and (q.type != "score" or "legend" in ans))
        keys = {"type", q.type}
        labels = ()
        if q.type != "noul":
            keys.update(("confidence", "probabilities"))
            labels = (
                tuple(c.label for c in q.criteria) if q.type == "choice" else tuple(map(str, range(len(q.criteria))))
            )
        if q.type == "score":
            keys.add("legend")
            legend = ans["legend"]
            if type(legend) is dict:
                _require(set(legend) == set(labels))
                legend = [legend[k] for k in labels]
            _require(type(legend) is list and all(type(x) is str for x in legend) and tuple(legend) == q.criteria)
        _require(set(ans) == keys and None not in ans.values())
        fields = _answer_values(q.type, labels, ans)
        _require(fields is not None)
        if labels:
            fields["probabilities"] = tuple(d.Probability(k, v) for k, v in fields["probabilities"])
        cls = {"choice": d.ChoiceAnswer, "score": d.ScoreAnswer, "noul": d.NoulAnswer}[q.type]
        answers.append(cls(id=q.id, type=q.type, **fields))
    identity = d.ModelIdentity(
        "systemone", deployment.model, deployment.model, "systemone", deployment.revision, deployment.calibration
    )
    return d.DecisionResponse(
        request.contract_version,
        request.request_id,
        "ok",
        None,
        tuple(answers),
        identity,
        d.Usage(*counts, None),
        datetime.now(timezone.utc),
        request,
        "generic",
    )


@dataclass(frozen=True, slots=True)
class _Local:
    deployment: Deployment
    approve: object

    async def decide(self, payload):
        raise PermissionError("LOCAL_ROUTE_REQUIRED")

    def allowed(self, request):
        return self.approve(self.deployment, request) is True

    async def _send(self, bound, timely):
        import httpx

        body = encode(bound)
        url = f"http://127.0.0.1:{self.deployment.port}/v1/systemone"

        async def check(_):
            _require(bound.reservation_id and self.allowed(bound) and timely())

        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, event_hooks={"request": [check]}
        ) as client:
            async with client.stream(
                "POST", url, content=body, headers={"Content-Type": "application/json", "Accept-Encoding": "identity"}
            ) as response:
                _require(
                    response.status_code == 200 and response.headers.get("content-encoding", "identity") == "identity"
                )
                _require(response.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json")
                buf = bytearray()
                async for block in response.aiter_raw():
                    _require(len(buf) + len(block) <= _LIMIT)
                    buf.extend(block)
        return parse(bound, self.deployment, bytes(buf))


def register_systemone(registry, deployment, approve):
    _require(type(deployment) is Deployment and callable(approve))

    def build(config):
        _require(
            config.model == deployment.model
            and (not config.revision or config.revision == deployment.revision)
            and not config.endpoint
        )
        return _Local(deployment, approve)

    # Trusted deployment metadata for offline inspection, never authorization.
    build._systemone_deployment = (deployment.model, deployment.revision)
    registry.register("decision", "systemone", build)
