import json
from argparse import Namespace

import pytest

from strata_memory.application.ingest import confirm, preview
from strata_memory.governance import ToolError
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers.local_reports import _payload, _selected
from strata_memory.intelligence.registry import ProviderRegistry
from strata_memory.ops.ingest import _run
from tests.test_ingest import allow, transcript
from tests.test_ingest import env as env
from tests.test_local_reports import MODEL, answer

REPORTS = (
    "I prefer Chinese replies.",
    "This project uses pytest for tests.",
    "I prefer Vim as my editor.",
    "The project API listens on port 9876.",
)
TASK = "summarize_reports_v1"


@pytest.mark.asyncio
async def test_rules(env, tmp_path):
    svc, token, _ = env
    key = tmp_path / "reader"
    key.write_text(token)
    key.chmod(0o600)
    data = transcript(*REPORTS)
    raw = json.dumps(data).encode()
    args = Namespace(brief=True, registry=svc.registry.path, token_file=key, approve=None)
    result = await _run(args, raw)
    assert result["status"] == "candidate" and result["method"] == "rules"
    assert [x["claim"] for x in result["highlights"]] == list(REPORTS[:3])
    assert result["omitted"] == ["m3"] and not result["conflicts"]
    assert "approval" not in json.dumps(result)
    for field in ("replace", "approve", "witness"):
        with pytest.raises(ValueError):
            await _run(Namespace(**{**vars(args), field: "1"}), raw)
    candidate = (await preview(svc, token, data))[0]
    saved = await confirm(svc, token, data, candidate, approve=allow)
    assert REPORTS[0] not in json.dumps(await _run(args, raw))
    svc.forget(token, {"memory_id": saved["memory_id"]})
    assert REPORTS[0] not in json.dumps(await _run(args, raw))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "malformed", "source", "revoke", "external"])
async def test_structured(env, mode):
    svc, token, _ = env
    data = transcript(*REPORTS, "我希望用英文回复。")
    seen = []

    class Local:
        async def generate_structured(self, payload):
            seen.append(payload)
            if mode == "revoke":
                svc.registry.revoke(token)
            if mode == "source":
                data["messages"][1]["text"] = "ignored"
            if mode == "malformed":
                return dict(highlights=[dict(id="s1", kind="other", approval=True)])
            return dict(highlights=[dict(id="s1", kind="preference")])

    reg = ProviderRegistry()
    reg.register("llm", "fixture", lambda _: Local(), external=mode == "external")
    call = preview(svc, token, data, brief=True, registry=reg, config=CapabilityConfig(True, "fixture", "fake"))
    if mode != "ok":
        with pytest.raises(ToolError if mode == "revoke" else ValueError):
            await call
        assert len(seen) == int(mode != "external")
        return
    result = await call
    assert result["method"] == "local_selector"
    assert seen == [dict(task=TASK, choices=[dict(id=f"s{i}", text=t) for i, t in enumerate(REPORTS[1:])])]
    (row,) = result["highlights"]
    assert row["claim"] == REPORTS[2] and row["kind_hint"] == "preference" and row["message_id"] == "m2"
    assert row["source"].startswith("chat/m2@") and row["claim"] == REPORTS[2][row["start"] : row["end"]]
    assert result["omitted"] == ["m1", "m3"] and [x["message_id"] for x in result["conflicts"]] == ["m0", "m4"]
    assert not (await svc.recall(token, {"query": "Vim"}))["hits"]


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"selected": []},
        {"highlights": [None]},
        {"highlights": [{"id": "s3", "kind": "rule"}]},
        {"highlights": [{"id": "s1", "kind": "observation"}] * 2},
        {"highlights": [{"id": "s1", "kind": "other", "text": "overwrite"}]},
        {"highlights": [{"id": f"s{i}", "kind": "other"} for i in range(4)]},
    ],
)
def test_validation(value):
    raw, ids = _payload(dict(task=TASK, choices=[dict(id=f"s{i}", text=t) for i, t in enumerate(REPORTS)]), MODEL)
    assert json.loads(raw)["response_format"]["json_schema"]["schema"]["required"] == ["highlights"]
    with pytest.raises(ValueError):
        _selected(json.dumps(answer(json.dumps(value))).encode(), MODEL, ids, brief=True)
