import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from strata_memory.intelligence.providers.local_reports import local_selector
from tests.test_local_reports import MODEL, answer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "complete", "fault"])
async def test_concurrent_selectors(mode):
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        path = Path(folder).resolve() / "inference"
        arrived = asyncio.Event()
        release = asyncio.Event()
        seen = []
        finished = asyncio.Event()

        async def serve(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                size = int(
                    next(h.split(b":")[1] for h in headers.splitlines() if h.lower().startswith(b"content-length"))
                )
                await reader.readexactly(size)
                seen.append(1)
                if len(seen) == 1:
                    arrived.set()
                    await release.wait()
                    if mode == "cancel":
                        return
                raw = json.dumps(answer('{"selected":["r1"]}')).encode()
                if mode == "fault" and len(seen) == 1:
                    raw = b"{}"
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(raw)).encode()
                    + b"\r\n\r\n"
                    + raw
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        async def select():
            opts = local_selector(path, MODEL, authorize=lambda: True)
            p = opts["registry"].resolve("llm", opts["config"]).provider
            return await p.generate_structured(
                dict(task="select_durable_reports_v1", choices=[dict(id="r1", text="data")])
            )

        async with await asyncio.start_unix_server(serve, path=str(path)):
            path.chmod(0o600)
            first = asyncio.create_task(select())
            try:
                await asyncio.wait_for(arrived.wait(), 1)
                with pytest.raises(ValueError, match="SELECTION_UNAVAILABLE"):
                    await asyncio.wait_for(select(), 1)
                assert len(seen) == 1
            finally:
                if mode == "cancel":
                    first.cancel()
                release.set()
                (result,) = await asyncio.gather(first, return_exceptions=True)
                await asyncio.wait_for(finished.wait(), 1)
            if mode == "cancel":
                assert isinstance(result, asyncio.CancelledError)
            elif mode == "fault":
                assert isinstance(result, ValueError)
            else:
                assert result == {"selected": ["r1"]}
            assert await select() == {"selected": ["r1"]}
            assert len(seen) == 2
            assert list(path.parent.iterdir()) == [path]
