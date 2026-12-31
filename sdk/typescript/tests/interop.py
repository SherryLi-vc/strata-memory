"""Run with the Strata Python remote extra and a built JS package, localhost only."""

import argparse
import asyncio
import json
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import uvicorn

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.client import StrataClient
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.remote.server import RemoteSettings, create_app


async def exercise(root, model_dir=None, require_top_one=False):
    registry = ProjectAccessRegistry(root / "access.db")
    tokens = {}
    for name in ("a", "b"):
        ops = ["remember", "recall", "get", "forget"]
        registry.register(
            binding_id=name,
            project_id=name,
            memory_space_id="shared",
            tenant_id="t",
            user_id="u",
            palace=root / name,
            allowed_ops=ops,
            expires_at=time.time() + 300,
        )
        tokens[name] = registry.issue_credential(name, allowed_ops=ops, expires_at=time.time() + 300)
    read = registry.issue_credential("a", allowed_ops=["recall", "get"], expires_at=time.time() + 300)
    host = "127.0.0.1"
    with socket.socket() as sock:
        sock.bind((host, 0))
        address = f"{host}:{sock.getsockname()[1]}"
        url = f"http://{address}/mcp"
        encoder = None
        if model_dir is not None:
            from strata_memory.embedding.e5 import SYMMETRIC, LocalProjectEncoder

            encoder = LocalProjectEncoder(model_dir, model=SYMMETRIC)
        app = create_app(registry, RemoteSettings(allowed_hosts=(address,)), local_semantic=encoder)
        server = uvicorn.Server(
            uvicorn.Config(app, host=host, port=sock.getsockname()[1], access_log=False, log_level="critical")
        )

        key = secrets.token_hex(32)

        def js(action, token, other=None):
            payload = json.dumps(dict(url=url, token=token, action=action, otherId=other, key=key)).encode()
            result = subprocess.run(
                ["node", str(Path(__file__).with_suffix(".mjs"))],
                input=payload,
                stdout=subprocess.PIPE,
                timeout=20,
                check=True,
            )
            print(action, "pass", flush=True)
            return json.loads(result.stdout)

        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            source = js("write", tokens["a"])
            mid = source["id"]
            js("resume", read, source)
            js("transfer-blocked", tokens["b"], source)
            async with StrataClient(url, read) as py:
                assert (await py.get(mid))["source"]["ref"] == "issue:42"
                assert (await py.recall("amber"))["memories"][0]["memory_id"] == mid
            async with StrataClient(url, tokens["a"]) as py:
                new = await py.remember(
                    idempotency_key="indigo-key",
                    fact_claim="The gateway uses indigo deployment configuration on port 9012.",
                    memory_type="factual_truth",
                    confidence_score=0.95,
                )
            if encoder is not None:
                rank = js("referenced", read, new["memory_id"])
                print("unassisted rank", rank["rank"], flush=True)
                if require_top_one:
                    js("cross-language", read, new["memory_id"])
                js("empty-project", tokens["b"])
            js("read", read, new["memory_id"])
            js("isolated", tokens["b"], mid)
            ProjectMemoryService(registry).forget(tokens["a"], dict(memory_id=mid))
            js("deleted", tokens["a"], dict(mid=mid, survivor=new["memory_id"]))
            js("transfer-blocked", read, source)
            registry.revoke(read)
            js("revoked", read)
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-e5-dir", type=Path)
    parser.add_argument("--require-top-one", action="store_true")
    args = parser.parse_args()
    if args.require_top_one and not args.local_e5_dir:
        parser.error("--require-top-one requires --local-e5-dir")
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(exercise(Path(folder), args.local_e5_dir, args.require_top_one))
