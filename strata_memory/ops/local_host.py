"""Explicit, trusted personal stdio. No changes to global host configuration."""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

from ..embedder_stamp import write_stamp
from ..embedding.e5 import PROFILES, SYMMETRIC, LocalProjectEncoder

SETTINGS = dict(provider="local", model=SYMMETRIC, dimension=384)
STAMP = dict(**SETTINGS, backend=PROFILES[SYMMETRIC])


def probe(directory, model):
    vectors = LocalProjectEncoder(directory, model=model).vectors(["local diagnostic"], query=True)
    if len(vectors) != 1 or len(vectors[0]) != 384:
        raise ValueError


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        return json.loads(raw)


def _existing(root):
    if not any(root.iterdir()):
        return False
    data = _read(root / "config.json")
    emb = data["embedding"]
    if (
        data["mode"] != "personal"
        or data.get("tenant_id")
        or data.get("storage_backend") != "sqlite"
        or any(emb[k] != v for k, v in SETTINGS.items())
        or emb.get("base_url")
        or emb.get("api_key")
    ):
        raise ValueError
    index = root / "l2_vector"
    if index.is_symlink():
        raise ValueError
    if index.exists() and any(index.iterdir()) and _read(index / "embedder.json") != STAMP:
        raise ValueError
    return True


def _paths(palace, assets):
    for value in (sys.executable, palace, assets):
        if not Path(value).is_absolute() or not value.isprintable() or "$" in value:
            raise ValueError
    root, directory = Path(palace), Path(assets)
    if any(p.is_symlink() or not p.is_dir() for p in (root, directory)):
        raise ValueError
    root, directory = root.resolve(strict=True), directory.resolve(strict=True)
    if any(not str(p).isprintable() or "$" in str(p) for p in (root, directory)):
        raise ValueError
    if root.is_relative_to(directory) or directory.is_relative_to(root):
        raise ValueError
    return root, directory


def render(host, palace, assets, check):
    root, directory = _paths(palace, assets)
    _existing(root)
    if check:
        probe(directory, SYMMETRIC)
        return json.dumps(dict(status="ready", host=host, **SETTINGS))
    # Keep the venv interpreter path, even when it links to system Python.
    launch = dict(command=sys.executable, args=["-I", "-m", "strata_memory.ops.local_host", str(root), str(directory)])
    if host == "claude-code":
        return json.dumps({"mcpServers": {"strata-memory": launch}}, ensure_ascii=False)
    if host == "codex":
        return "[mcp_servers.strata-memory]\n" + "\n".join(
            f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in launch.items()
        )
    raise ValueError


# UX-INDEX-28: per-call offline index modes for the trusted personal SDK.
OFFLINE_MODES = ("lexical", "hash", "e5")
OFFLINE_QUERY_MAX = 2000
_OFFLINE_FALLBACKS = ("fallback_assets", "fallback_index", "fallback_vector")
# next_action for every non-success code the engine may return; success maps to "none".
_OFFLINE_NEXT_ACTION = {
    "rebuild_required": "rebuild",
    "fallback_index": "rebuild",
    "assets_unavailable": "check_assets",
    "fallback_assets": "check_assets",
    "fallback_vector": "check_vectors",
}


def _offline_unavailable(mode):
    """Fail closed: no payload, no error text, only the validated request mode."""
    return dict(
        status="unavailable",
        requested=mode,
        effective=None,
        semantic=False,
        reason="unavailable",
        next_action="recheck",
        result=None,
    )


def _offline_pair_valid(code, payload, *, mode, has_query, rebuild):
    """Boundary: accept only the exact (code, payload) pairs INDEX-LOCAL-28 defines.

    A query result must be the original recall dict with a list of hits and its
    code must agree with the requested mode (fallbacks are lexical-only and never
    produced for lexical mode). A diagnosis (no query) carries no payload: a
    rebuild answers rebuilt/assets_unavailable/rebuild_required, a plain diagnosis
    answers ready (or an asset/stamp problem for vector modes). Lexical never
    touches vectors, so it can only answer ready or lexical.
    """
    if type(code) is not str:
        return False
    if has_query:
        if type(payload) is not dict or type(payload.get("hits")) is not list:
            return False
        if code == mode:
            return code in OFFLINE_MODES
        return mode != "lexical" and code in _OFFLINE_FALLBACKS
    if payload is not None:
        return False
    if rebuild:
        return mode != "lexical" and code in ("rebuilt", "assets_unavailable", "rebuild_required")
    if mode == "lexical":
        return code == "ready"
    return code in ("ready", "assets_unavailable", "rebuild_required")


async def retrieve_offline(
    config,
    store,
    chroma,
    *,
    user_id,
    mode,
    query=None,
    limit=5,
    rebuild=False,
    confirm=False,
):
    """Retrieve or rebuild through one explicit per-call offline index mode.

    This is a trusted personal SDK entry point, not an MCP grant: the caller owns
    a private, offline palace and has exclusive access to it while using this
    function (no untrusted writers or files). It never edits global environment,
    persisted config, old MCP defaults, ACLs or ranking policy.

    Mode is chosen per call (lexical | hash | e5) and is only an index choice:
    it does not silently change the configuration of this or any other client.
    ``semantic`` is True only for a successful ``e5`` query; hash vectors are
    never semantic, even when they fused into the result.

    Destructive confirmation is explicit: ``rebuild=True`` requires
    ``confirm=True``, ``query=None`` and a vector mode (hash/e5). It replaces the
    normal ``l2_vector`` companion only; the truth store is never edited. An
    ordinary query or diagnosis must not pass ``confirm=True``.

    Invalid modes, flag combinations, user_id, query or limit raise a constant
    ValueError before the engine is called. Engine validation errors propagate;
    an engine ``OFFLINE_UNAVAILABLE`` or any response outside the exact
    code/payload contract becomes an ``unavailable`` dict without error details.
    Cancellation is preserved. The engine is looked up late so it can be
    replaced by a different offline implementation without touching this host.
    """
    if type(mode) is not str or mode not in OFFLINE_MODES:
        raise ValueError("OFFLINE_INVALID_MODE")
    if type(rebuild) is not bool or type(confirm) is not bool:
        raise ValueError("OFFLINE_INVALID_FLAGS")
    # Ordinary query and diagnosis never confirm; rebuild never runs a query.
    if confirm and not rebuild:
        raise ValueError("OFFLINE_INVALID_FLAGS")
    if rebuild and (not confirm or query is not None or mode == "lexical"):
        raise ValueError("OFFLINE_INVALID_FLAGS")
    if type(user_id) is not str or not user_id.strip():
        raise ValueError("OFFLINE_INVALID_USER_ID")
    if query is not None and (type(query) is not str or not query.strip() or len(query) > OFFLINE_QUERY_MAX):
        raise ValueError("OFFLINE_INVALID_QUERY")
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("OFFLINE_INVALID_LIMIT")

    from ..pipeline import recall as recall_module  # late lookup, replaced by the offline engine

    try:
        returned = await recall_module.offline_index(
            config=config,
            store=store,
            chroma=chroma,
            user_id=user_id,
            mode=mode,
            query=query,
            limit=limit,
            rebuild=rebuild,
            confirm=confirm,
        )
    except ValueError as exc:
        # Only the engine's constant "unexpected failure" fails closed. Other
        # ValueErrors are argument/identity validation and keep their constant cause.
        if str(exc) != "OFFLINE_UNAVAILABLE":
            raise
        return _offline_unavailable(mode)

    if type(returned) is not tuple or len(returned) != 2:
        return _offline_unavailable(mode)
    code, payload = returned
    if not _offline_pair_valid(code, payload, mode=mode, has_query=query is not None, rebuild=rebuild):
        return _offline_unavailable(mode)
    next_action = _OFFLINE_NEXT_ACTION.get(code, "none")
    if query is None:
        status = "ready" if code == "ready" else "rebuilt" if code == "rebuilt" else "unavailable"
        return dict(
            status=status,
            requested=mode,
            effective=None,
            semantic=False,
            reason=code,
            next_action=next_action,
            result=None,
        )
    return dict(
        status="degraded" if code in _OFFLINE_FALLBACKS else "ready",
        requested=mode,
        effective="lexical" if code in _OFFLINE_FALLBACKS else code,
        semantic=code == "e5",
        reason=code,
        next_action=next_action,
        result=payload,
    )


async def serve(palace, assets):
    import fcntl

    os.umask(0o077)
    root, directory = _paths(palace, assets)
    for key in list(os.environ):
        if key.startswith(("STRATA_", "OPENAI_", "SILICONFLOW_", "ANTHROPIC_", "HF_")):
            del os.environ[key]
    os.environ.update(
        STRATA_PALACE=str(root),
        STRATA_E5_DIR=str(directory),
        STRATA_EMBEDDING_PROVIDER="local",
        STRATA_EMBEDDING_MODEL=SYMMETRIC,
        STRATA_EMBEDDING_DIMENSION="384",
        HF_HUB_OFFLINE="1",
    )
    from .. import server

    probe(directory, SYMMETRIC)
    # Serialize first use across both clients. Never adopt an unmarked populated index.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not _existing(root):
            if (await server._handle_init({}))["status"] != "ok":
                raise ValueError
        index = root / "l2_vector"
        if not index.exists() or not any(index.iterdir()):
            write_stamp(index, STAMP)
    finally:
        os.close(fd)
    server._fixed_local_model = SYMMETRIC
    await server.run()


if __name__ == "__main__":
    try:
        asyncio.run(serve(*sys.argv[1:]))
    except Exception:
        sys.exit("LOCAL_HOST_UNAVAILABLE")
