import json
import os
from argparse import Namespace

import pytest

from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers import local_reports
from strata_memory.intelligence.registry import ProviderRegistry
from strata_memory.ops.ingest import _run, _selector_settings
from tests.test_ingest import env as env
from tests.test_ingest import transcript


def cfg(**updates):
    llm = dict(enabled=True, provider="local-report-selector", model="fixture", timeout_ms=415)
    return dict(schema_version=1, config_revision="local-v1", llm={**llm, **updates})


def write(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "data",
    [
        cfg(enabled=False),
        cfg(endpoint="https://example.com"),
        cfg(timeout_ms=True),
        cfg(timeout_ms=30001),
        cfg(max_inflight=2),
        cfg(provider="other"),
        cfg(secret_ref=dict(kind="env", locator="SECRET")),
        cfg(revision="v0"),
        cfg(budget_ref="local"),
        {**cfg(), "decision": {}},
        {**cfg(), "config_revision": " "},
        cfg(model=""),
    ],
)
def test_invalid(data, tmp_path):
    with pytest.raises(ValueError):
        _selector_settings(write(tmp_path / "cfg", data))


def test_pinned(tmp_path):
    path = write(tmp_path / "cfg", cfg())
    model, timeout, identity = _selector_settings(path)
    assert (model, timeout) == ("fixture", 415)
    assert _selector_settings(path)[2] == identity
    write(tmp_path / "new", cfg()).replace(path)
    assert _selector_settings(path)[2] != identity
    path.chmod(0o644)
    with pytest.raises(ValueError):
        _selector_settings(path)
    path.chmod(0o600)
    for bad in ['{"llm":{},' + json.dumps(cfg())[1:], " " * 8200 + json.dumps(cfg())]:
        path.write_text(bad)
        with pytest.raises(ValueError):
            _selector_settings(path)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        _selector_settings(fifo)
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(ValueError):
        _selector_settings(alias)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "mutate", "unapproved", "both"])
async def test_preview(mode, tmp_path, env, monkeypatch):
    srv, token, _ = env
    key = tmp_path / "token"
    key.write_text(token)
    key.chmod(0o600)
    path = write(tmp_path / "cfg", cfg())
    calls = []

    def fake(socket, model, *, authorize):
        assert authorize()
        reg = ProviderRegistry()

        class Selector:
            async def generate_structured(self, request):
                calls.append(model)
                if mode == "mutate":
                    write(path, cfg(timeout_ms=2000))
                return dict(selected=["m0"])

        reg.register("llm", "fake", lambda c: Selector())
        return dict(registry=reg, config=CapabilityConfig(True, "fake", model), timeout_ms=1)

    monkeypatch.setattr(local_reports, "local_selector", fake)
    args = Namespace(
        token_file=key,
        registry=srv.registry.path,
        approve=None,
        selector_settings=path,
        selector_socket=tmp_path / "sock",
        approve_local_selection=mode != "unapproved",
        selector_model="other" if mode == "both" else None,
    )
    raw = json.dumps(transcript("I prefer English replies.")).encode()
    if mode == "ok":
        assert (await _run(args, raw))["candidates"][0]["approval"]
    else:
        with pytest.raises(ValueError):
            await _run(args, raw)
    assert calls == (["fixture"] if mode in ("ok", "mutate") else [])
