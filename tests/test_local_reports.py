import asyncio
import json
import tempfile
from argparse import Namespace
from pathlib import Path

import pytest

from strata_memory.intelligence.providers.local_reports import _selected
from strata_memory.ops.ingest import _run
from tests.test_ingest import env as env
from tests.test_ingest import transcript

MODEL = "local/selector-v1"
TEXT = "The billing cache caused a duplicate checkout request."


def answer(data):
    return dict(model=MODEL, choices=[dict(finish_reason="stop", message=dict(role="assistant", content=data))])


@pytest.mark.parametrize(
    "bad",
    [
        '{"selected":["m1","m1"]}',
        '{"selected":["wrong"]}',
        '{"selected":[],"selected":[]}',
        '{"selected":[],"write":true}',
        '{"selected":[true]}',
        '{"selected":NaN}',
        '{"selected":[1e400]}',
        "[]",
    ],
)
def test_malformed(bad):
    with pytest.raises(ValueError):
        _selected(json.dumps(answer(bad)).encode(), MODEL, ["m0", "m1"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["ok", "revoked", "redirect", "oversized", "tool", "model", "deny", "timeout", "replaced"]
)
async def test_wire(mode, env, tmp_path, monkeypatch):
    service, token, _ = env
    key = tmp_path / "token"
    key.write_text(token)
    key.chmod(0o600)
    calls = []
    done = asyncio.Event()

    async def serve(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            size = int(next(h.split(b":")[1] for h in headers.lower().splitlines() if h.startswith(b"content-length:")))
            body = await reader.readexactly(size)
            calls.append((headers, body))
            response = answer('{"selected":["m0"]}')
            if mode == "revoked":
                service.registry.revoke(token)
            if mode == "replaced":
                socket.rename(socket.with_suffix(".old"))
            if mode == "timeout":
                await reader.read()
                return
            if mode == "tool":
                response["choices"][0]["message"]["tool_calls"] = [{}]
            if mode == "model":
                response["model"] = "unapproved"
            data = json.dumps(response).encode() + (b" " * 65536 if mode == "oversized" else b"")
            status = "302 Found\r\nLocation: /other" if mode == "redirect" else "200 OK"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            done.set()

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        socket = Path(folder).resolve() / "selector"
        server = await asyncio.start_unix_server(serve, path=str(socket))
        socket.chmod(0o600)
        args = Namespace(
            token_file=key,
            registry=service.registry.path,
            approve=None,
            engineering_topic="billing",
            selector_socket=socket,
            selector_model=MODEL,
            approve_local_selection=mode != "deny",
        )
        raw = json.dumps(transcript(TEXT, "private unrelated message")).encode()
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        async with server:
            if mode == "ok":
                (row,) = (await _run(args, raw))["candidates"]
                args.approve = row["approval"]
                with pytest.raises(ValueError):
                    await _run(args, raw)
                args.approve_local_selection = False
                args.selector_model = args.selector_socket = None
                saved = await _run(args, raw)
                assert (await _run(args, raw))["memory_id"] == saved["memory_id"]
            else:
                with pytest.raises(ValueError):
                    await _run(args, raw)
            if mode == "deny":
                assert not calls
                return
            await asyncio.wait_for(done.wait(), 2)
        ((headers, body),) = calls
        assert headers.startswith(b"POST /v1/chat/completions HTTP/1.1")
        assert token.encode() not in headers + body and b"unrelated" not in body and b"tenant_id" not in body
        assert json.loads(json.loads(body)["messages"][1]["content"]) == [dict(id="m0", text=TEXT)]
