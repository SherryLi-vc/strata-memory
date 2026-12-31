import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.providers.local_rank import _parse, local_ranker

MODEL = "BAAI/bge-reranker-v2-m3"
CFG = CapabilityConfig(True, "local-rank", MODEL, "local-r1")
ROWS = [dict(candidate_id="private" + str(i), text=t) for i, t in enumerate(("banana", "apple", "apple"))]
IDS = tuple(r["candidate_id"] for r in ROWS)


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '{"results":[]}',
        '{"results":[],"results":[]}',
        '{"results":[{"index":0,"relevance_score":0,"relevance_score":1}]}',
        '{"results":[{"index":true,"relevance_score":0}]}',
        '{"results":[{"index":0,"relevance_score":1e500}]}',
        '{"results":[{"index":0,"relevance_score":NaN}]}',
        '{"results":[{"index":0,"relevance_score":true}]}',
        '{"results":[{"index":3,"relevance_score":1}]}',
        '{"results":[{"index":0,"relevance_score":-1}]}',
        '{"results":[{"index":0,"relevance_score":2}]}',
        '{"results":[{"index":0,"relevance_score":0,"text":"oops"}]}',
    ],
)
def test_malformed(raw):
    with pytest.raises(ValueError):
        _parse(raw.encode(), MODEL, IDS, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "duplicate",
        "model",
        "missing",
        "redirect",
        "timeout",
        "denied",
        "revoked",
        "revoked_failure",
        "replaced",
        "quota",
        "empty",
        "disabled",
        "cancel",
        "oversize",
        "mutate",
        "invalid",
        "meter",
        "429",
        "reauth",
        "oom",
    ],
)
async def test_local(mode):
    calls = []
    done = asyncio.Event()
    good = True

    async def serve(reader, writer):
        nonlocal good
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = int(
                next(h.split(b":")[1] for h in header.lower().splitlines() if h.startswith(b"content-length:"))
            )
            body = await reader.readexactly(length)
            calls.append((header, body))
            if mode in ("revoked", "revoked_failure"):
                good = False
            if mode == "replaced":
                path.rename(path.with_suffix(".old"))
            if mode in {"timeout", "cancel"}:
                await reader.read()
                return
            rows = [dict(index=i, relevance_score=0.75) for i in ([2, 2] if mode == "duplicate" else [2, 1])]
            if mode == "missing":
                rows.pop()
            data = json.dumps(
                dict(model=MODEL if mode != "model" else "other", results=rows, meta=dict(total_tokens=5))
            ).encode()
            if mode == "oversize":
                data += b" " * 65536
            status = {"revoked_failure": "503 Error", "redirect": "302 Found", "429": "429 Rate", "oom": "503 OOM"}.get(
                mode, "200 OK"
            )
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(data)}\r\n"
                "Content-Type: application/json\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            done.set()

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = Path(tmp).resolve() / "r"
        srv = await asyncio.start_unix_server(serve, str(path))
        path.chmod(0o600)
        async with srv:
            items = [dict(row) for row in ROWS]
            if mode == "invalid":
                items[1]["extra"] = 1
            checks = []

            def auth(q, pairs):
                checks.append(1)
                assert q == "apple" and tuple(i for i, t in pairs) == IDS
                if mode == "mutate":
                    items.clear()
                if mode == "reauth" and len(checks) > 1:
                    return False
                return good and mode != "denied"

            resolution = local_ranker(
                path,
                CFG if mode != "disabled" else CapabilityConfig(),
                authorize=auth,
                meter=lambda q, d: True if mode == "meter" else 10,
                token_limit=20 if mode == "quota" else 100,
                timeout_ms=200 if mode == "timeout" else 2000,
            )
            task = asyncio.create_task(resolution.provider.rerank("apple", [] if mode == "empty" else items, 2))
            if mode == "cancel":
                async with asyncio.timeout(2):
                    while not calls:
                        await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(done.wait(), 2)
                return
            result = await task
            if mode in {"disabled", "empty", "invalid", "denied", "quota", "meter", "reauth"}:
                assert not calls and not result.items
                assert result.status == {"empty": "empty", "disabled": "disabled"}.get(mode, "denied")
                return
            await asyncio.wait_for(done.wait(), 2)
            ((header, body),) = calls
            assert header.startswith(b"POST /v1/rerank ") and b"authorization:" not in header.lower()
            assert json.loads(body) == dict(
                query="apple", documents=["banana", "apple", "apple"], model=MODEL, top_n=2, return_documents=False
            )
            assert result.attempted
            if mode in {"ok", "mutate"}:
                assert (
                    result.items == ((IDS[1], 0.75), (IDS[2], 0.75))
                    and result.total_tokens == 5
                    and result.original == IDS
                )
            elif mode in ("revoked", "revoked_failure"):
                assert result.status == "denied" and not result.original and not result.items
            else:
                assert result.status == "degraded" and not result.items and result.original == IDS


@pytest.mark.parametrize("number", ["1.00000000000000000000001", "-1e-999", "1e-999"])
def test_score_boundary(number):
    with pytest.raises(ValueError):
        _parse(('{"results":[{"index":1,"relevance_score":' + number + "}]}").encode(), MODEL, IDS, 1)


def test_disabled_no_path():
    assert local_ranker(None, CapabilityConfig(), authorize=None, meter=None).status == "disabled"
