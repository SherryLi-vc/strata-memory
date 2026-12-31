"""Exercise the installed distribution from outside the repository, without network."""

import argparse
import asyncio
import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TOOLS = [
    "strata_init",
    "commit_memory",
    "promote_session",
    "recall_context",
    "expand_memory_detail",
    "forget_memory",
    "export_memories",
    "strata_doctor",
    "strata_rebuild_index",
    "strata_stats",
    "strata_project",
    "strata_digest",
    "strata_hygiene",
]
WRAPPER = (
    "import sys,runpy; assert 'network_guard' in sys.modules; sys.argv=sys.argv[1:]; "
    "runpy.run_path(sys.argv[0],run_name='__main__')"
)


MODEL_RUNTIMES = {"torch", "tensorflow", "onnxruntime", "fastembed", "sentence_transformers", "chromadb"}


def prerequisites(parser, profile):
    if os.environ.get("STRATA_LOCAL_EMBED_BACKEND", "").strip().lower() not in {"hash", "hashing"}:
        parser.error("E03_HASH_REQUIRED: explicit hashing backend required")
    if os.environ.get("STRATA_EMBEDDING_PROVIDER", "").strip().lower() != "local":
        parser.error("E03_LOCAL_REQUIRED: local provider required")
    # Do not import semantic runtimes: even their module initialization can have side effects.
    names = {d.metadata["Name"].lower().replace("-", "_") for d in metadata.distributions() if d.metadata["Name"]}
    if names & MODEL_RUNTIMES or any(importlib.util.find_spec(name) is not None for name in sorted(MODEL_RUNTIMES)):
        parser.error("E03_MODEL_RUNTIME_PRESENT: use a clean base or remote environment")
    try:
        for name in ("mcp", "pydantic", "httpx", "pyyaml", "python-frontmatter", "psutil", "strata-memory-mcp"):
            metadata.version(name)
        if profile == "remote":
            for name, version in {
                "mcp": "1.27.2",
                "uvicorn": "0.49.0",
                "starlette": "1.2.1",
                "jsonschema": "4.26.0",
            }.items():
                if metadata.version(name) != version:
                    parser.error("E03_DEPENDENCY_INVALID: remote dependency version mismatch")
    except metadata.PackageNotFoundError:
        parser.error("E03_DEPENDENCY_INVALID: required dependency missing")
    spec = importlib.util.find_spec("strata_memory")
    if (
        spec is None
        or spec.origin is None
        or not Path(spec.origin).resolve().is_relative_to(Path(sys.prefix).resolve())
    ):
        parser.error("E03_WHEEL_REQUIRED: package must come from this virtual environment")
    os.environ["STRATA_LOCAL_EMBED_BACKEND"] = "hash"
    os.environ["STRATA_EMBEDDING_PROVIDER"] = "local"
    return {
        "installed-wheel": {
            "status": "pass",
            "detail": {"path": spec.origin, "version": metadata.version("strata-memory-mcp")},
        },
        "dependencies": {"status": "pass", "detail": sorted(names)},
        "hash-prerequisite": {"status": "pass"},
    }


def tree_snapshot(root):
    return {
        str(p.relative_to(root)): {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "mtime_ns": p.stat().st_mtime_ns,
        }
        if p.is_file()
        else None
        for p in sorted(root.rglob("*"))
    }


def dry_run_cli(executable, env, palace):
    drawer = palace / "wings/users/synthetic/general/2026-12-08.md"
    drawer.parent.mkdir(parents=True)
    drawer.write_text("---\ncategory: fact\n---\nSynthetic violet endpoint uses port 9019.\n")
    before = tree_snapshot(palace)
    argv = [sys.executable, "-c", WRAPPER, str(executable), "--palace", str(palace)]
    started = datetime.now(timezone.utc)
    cp = None
    try:
        cp = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        code, stdout, stderr = cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired as exc:
        code = 124
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        stdout = stdout.decode(errors="replace") if isinstance(stdout, bytes) else stdout
        stderr = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
    except OSError as exc:
        code, stdout, stderr = 127, "", type(exc).__name__
    after = tree_snapshot(palace)
    ended = datetime.now(timezone.utc)
    # Save child evidence before assertions: a contract violation must not erase
    # the exact successful child output that revealed it. This file is outside palace.
    evidence = {
        "argv": argv,
        "exit_code": code,
        "stdout": stdout,
        "stderr": stderr,
        "before": before,
        "after": after,
        "started_at_utc": started.isoformat(),
        "finished_at_utc": ended.isoformat(),
        "started_at_shanghai": started.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "finished_at_shanghai": ended.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
    }
    (palace.parent / "dry-run-command.json").write_text(json.dumps(evidence, indent=2) + "\n")
    assert code == 0, stderr + stdout
    assert cp is not None

    assert cp.returncode == 0, cp.stderr + cp.stdout
    data, _ = json.JSONDecoder().raw_decode(cp.stdout.lstrip())
    assert data["dry_run"] is True and data["imported"] == 1 and data["errors"] == 0, cp.stdout
    assert before == after, "E03_DRY_RUN_MUTATED: " + ", ".join(sorted(set(before) ^ set(after)))
    assert not (palace / "truth/strata.db").exists()
    return {"exit_code": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr, "input_fingerprint": before}


async def stdio(executable, env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-c", WRAPPER, str(executable)], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            names = [tool.name for tool in (await session.list_tools()).tools]
            assert names == TOOLS, names
            return {"version": initialized.serverInfo.version, "tools": names, "transport": "real-stdio"}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--palace", required=True, type=Path)
    parser.add_argument("--profile", choices=["base", "remote"], default="base")
    args = parser.parse_args()
    # Fail before filesystem or model activity when invoked outside the guarded runner.
    if "network_guard" not in sys.modules or os.environ.get("E03_GUARD_ACTIVE") != "1":
        parser.error("E03_GUARD_REQUIRED: invoke through accept_install/run.py")
    preflight = prerequisites(parser, args.profile)
    import strata_memory

    if metadata.version("strata-memory-mcp") != strata_memory.__version__:
        parser.error("E03_WHEEL_REQUIRED: installed package version mismatch")
    # No product/model activity or palace writes occur until every prerequisite passes.
    args.palace.mkdir(exist_ok=False)
    result = {"checks": preflight, "profile": args.profile, "backend": None}

    def check(name, fn):
        try:
            detail = fn()
            result["checks"][name] = {"status": "pass", "detail": detail}
        except Exception as exc:
            result["checks"][name] = {"status": "fail", "error": type(exc).__name__ + ": " + str(exc)}

    from strata_memory.config import load_config

    def configurations():
        # Config compatibility is read-only: remove probe provider override temporarily.
        inherited = os.environ.pop("STRATA_EMBEDDING_PROVIDER", None)
        try:
            folder = args.palace / "config-fixtures"
            folder.mkdir()
            assert load_config(str(folder)).embedding.provider == "local"
            (folder / "config.json").write_text('{"version":"0.2.0","mode":"personal"}')
            assert load_config(str(folder)).embedding.provider == "siliconflow"
            (folder / "config.json").write_text(
                json.dumps(
                    {
                        "embedding": {
                            "provider": "openai_compatible",
                            "base_url": "http://127.0.0.1:9999/v1",
                            "model": "synthetic",
                        }
                    }
                )
            )
            cfg = load_config(str(folder))
            assert (cfg.embedding.provider, cfg.embedding.base_url, cfg.embedding.model) == (
                "openai_compatible",
                "http://127.0.0.1:9999/v1",
                "synthetic",
            )
            return ["missing-local", "legacy-siliconflow", "explicit-preserved"]
        finally:
            if inherited is not None:
                os.environ["STRATA_EMBEDDING_PROVIDER"] = inherited

    check("old-config", configurations)
    from strata_memory.embedding.local import LocalEmbeddingProvider

    provider = LocalEmbeddingProvider(model="hashing", dimension=384)
    try:
        vector = await provider.embed("Synthetic violet endpoint uses port 9019.")
        assert len(vector) == 384 and any(vector)
        assert provider.backend == "hashing"
        result["backend"] = provider.backend
        result["checks"]["hash-embedding"] = {"status": "pass"}
    except Exception as exc:
        result["checks"]["hash-embedding"] = {"status": "fail", "error": str(exc)}
    executable = Path(sys.executable).parent / "strata-memory-mcp"
    env = dict(os.environ, STRATA_PALACE=str(args.palace / "runtime"))

    def cli(command, arguments=(), input_text=None):
        cp = subprocess.run(
            [sys.executable, "-c", WRAPPER, str(executable), command, *arguments],
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert cp.returncode == 0, cp.stderr + cp.stdout
        if command == "doctor":
            assert json.loads(cp.stdout)["healthy"] is True, cp.stdout
        if command == "export":
            assert json.loads(cp.stdout)["count"] == 0
        return {"exit_code": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}

    for cmd, args_, inp in [
        ("--help", (), None),
        ("init", (), "\n\n"),
        ("doctor", (), None),
        ("stats", (), None),
        ("export", ("--user", "synthetic"), None),
    ]:
        check("cli-" + cmd, lambda cmd=cmd, args_=args_, inp=inp: cli(cmd, args_, inp))
    check(
        "cli-migrate-dry-run",
        lambda: dry_run_cli(executable.with_name("strata-memory-migrate"), env, args.palace / "legacy-dry-run"),
    )
    if args.profile == "remote":

        def remote_help():
            cp = subprocess.run(
                [sys.executable, "-c", WRAPPER, str(executable.with_name("strata-memory-remote")), "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert cp.returncode == 0, cp.stderr
            return cp.stdout

        check("remote-help", remote_help)
    try:
        result["checks"]["stdio"] = {"status": "pass", "detail": await asyncio.wait_for(stdio(executable, env), 30)}
    except Exception as exc:
        result["checks"]["stdio"] = {"status": "fail", "error": type(exc).__name__ + ": " + str(exc)}
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    return 1 if any(c["status"] == "fail" for c in result["checks"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
