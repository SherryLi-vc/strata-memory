import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from strata_memory.ops.ingest import main
from tests.test_local_reports import MODEL, answer
from tests.test_selector_settings import cfg, write


@pytest.mark.parametrize("mode", ["default", "off", "off_full", "invalid", "enabled"])
def test_static(mode, tmp_path, capsys):
    args = ["check-selector"]
    if mode != "default":
        data = cfg(model=MODEL, enabled=mode != "off_full")
        if mode == "off":
            data["llm"] = {"enabled": False}
        if mode == "invalid":
            data["llm"]["endpoint"] = "https://example.com"
        args += ["--selector-settings", str(write(tmp_path / "cfg", data))]
    if mode == "invalid":
        with pytest.raises(SystemExit) as e:
            main(args)
        assert e.value.code == 1
        assert json.loads(capsys.readouterr().out) == {"status": "unavailable"}
        return
    main(args)
    assert json.loads(capsys.readouterr().out) == dict(
        status="configured" if mode == "enabled" else "disabled", tested=False
    )


@pytest.mark.parametrize(
    "params",
    [
        ["--approve", "test"],
        ["--registry", "test"],
        ["--selector-socket", "/tmp/x"],
        ["--approve-local-selection"],
        ["--selector-socket", "/tmp/x", "--approve-local-selection"],
    ],
)
def test_args(params, capsys):
    with pytest.raises(SystemExit) as e:
        main(["check-selector", *params])
    assert e.value.code == 2 and not capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "off", "mutated", "bad", "slow"])
async def test_uds_probe(mode):
    from strata_memory.ops.ingest import _probe

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp).resolve()
        settings = write(root / "cfg", cfg(enabled=mode != "off", model=MODEL, timeout_ms=200))
        sock = root / "local.sock"
        calls = []
        ended = asyncio.Event()

        async def serve(reader, writer):
            try:
                h = await reader.readuntil(b"\r\n\r\n")
                size = int(next(v.split(b":")[1] for v in h.splitlines() if v.lower().startswith(b"content-length")))
                body = json.loads(await reader.readexactly(size))
                calls.append(json.loads(body["messages"][1]["content"]))
                if mode == "mutated":
                    settings.chmod(0o644)
                if mode == "slow":
                    await reader.read()
                    return
                raw = json.dumps(answer('{"selected":["unknown"]}' if mode == "bad" else '{"selected":[]}')).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n" + raw)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                ended.set()

        async with await asyncio.start_unix_server(serve, path=str(sock)):
            sock.chmod(0o600)
            if mode in ("ok", "off"):
                result = await _probe(settings, sock)
                assert result == dict(status="disabled" if mode == "off" else "schema_verified", tested=mode == "ok")
            else:
                with pytest.raises((ValueError, TimeoutError)):
                    await _probe(settings, sock)
            if mode == "off":
                assert calls == []
            else:
                await asyncio.wait_for(ended.wait(), 1)
                assert calls == [[{"id": "probe", "text": "This project uses pytest for tests."}]]


def test_off_is_not_a_foreign_config(tmp_path, capsys):
    path = write(tmp_path / "cfg", cfg(enabled=False, endpoint="https://example.com"))
    args = ["check-selector", "--selector-settings", str(path)]
    for options, expected in [(args, 1), (args + ["--selector-settings=/tmp/x"], 2)]:
        with pytest.raises(SystemExit) as e:
            main(options)
        assert e.value.code == expected
        assert "example.com" not in capsys.readouterr().out
