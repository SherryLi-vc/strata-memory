import json
import os
import sys
import tomllib

import pytest

from strata_memory.cli import cmd_setup
from strata_memory.config import Config, save_config, truth_db_path
from strata_memory.ops import local_host as host
from strata_memory.ops.doctor import strata_doctor
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def dirs(tmp_path):
    root, assets = tmp_path / '记忆 "test"', tmp_path / "assets"
    root.mkdir()
    assets.mkdir()
    return root, assets


def test_launch(dirs):
    root, assets = dirs
    cc = json.loads(host.render("claude-code", str(root), str(assets), False))
    cx = tomllib.loads(host.render("codex", str(root), str(assets), False))
    launch = cc["mcpServers"]["strata-memory"]
    assert launch == cx["mcp_servers"]["strata-memory"]
    assert launch["command"] == sys.executable
    assert launch["args"][-2:] == [str(root.resolve()), str(assets.resolve())]
    assert not list(root.iterdir())


@pytest.mark.parametrize(
    "extra", [["--verify-save"], ["--session", "/grant"], ["--purpose", "x"], ["--host", "cursor"], []]
)
def test_cli(dirs, monkeypatch, capsys, extra):
    root, assets = dirs
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli", "setup", "--host", "codex", "--palace", str(root), "--e5-dir", str(assets), "--check", *extra],
    )
    with pytest.raises(SystemExit) as err:
        cmd_setup()
    assert err.value.code == (2 if extra else 1)
    assert str(root) not in capsys.readouterr().err
    assert not list(root.iterdir())


def test_paths(dirs):
    root, assets = dirs
    for bad in ["relative", str(root), "/test\nname", "/test/${KEY}"]:
        with pytest.raises(ValueError):
            host.render("codex", str(root), bad, False)
    root.rmdir()
    root.symlink_to(assets)
    with pytest.raises(ValueError):
        host.render("codex", str(root), str(assets), False)


def test_config_and_stamp(dirs):
    root, assets = dirs

    def render():
        return host.render("codex", str(root), str(assets), False)

    cfg = root / "config.json"
    os.mkfifo(cfg)
    with pytest.raises(ValueError):
        render()
    cfg.unlink()
    cfg.symlink_to(assets)
    with pytest.raises(OSError):
        render()
    cfg.unlink()
    save_config(Config(palace_path=str(root)))
    with pytest.raises(ValueError):
        render()
    save_config(Config(palace_path=str(root), embedding=host.SETTINGS))
    render()
    index = root / "l2_vector"
    index.mkdir()
    (index / "vectors.sqlite3").touch()
    with pytest.raises(OSError):
        render()
    host.write_stamp(index, dict(host.STAMP, backend="hashing"))
    with pytest.raises(ValueError):
        render()
    host.write_stamp(index, host.STAMP)
    render()


@pytest.mark.parametrize("backend", ["hash", "auto"])
def test_doctor(dirs, monkeypatch, backend):
    root, assets = dirs
    monkeypatch.setenv("STRATA_LOCAL_EMBED_BACKEND", backend)
    monkeypatch.setenv("STRATA_E5_DIR", str(assets))
    monkeypatch.setenv("STRATA_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("STRATA_EMBEDDING_MODEL", host.SYMMETRIC)
    config = Config(palace_path=str(root), embedding=host.SETTINGS)
    save_config(config)
    result = strata_doctor(config=config, store=TruthStore(truth_db_path(root)))
    assert not result["healthy"]
    assert any(i["code"] == "LOCAL_E5_UNAVAILABLE" for i in result["issues"])


@pytest.mark.asyncio
async def test_fixed(monkeypatch):
    from strata_memory import server

    monkeypatch.setattr(server, "_fixed_local_model", host.SYMMETRIC)
    assert (await server._handle_init(host.SETTINGS))["status"] == "ok"
    for changes in [
        dict(provider="openai"),
        dict(model="hash"),
        dict(tenant_id="abc"),
        dict(mode="company"),
        dict(api_key="fake"),
        dict(base_url="http://localhost"),
    ]:
        assert (await server._handle_init(changes))["error_code"] == "LOCAL_PROFILE_FIXED"


# UX-INDEX-28: strict personal offline SDK wrapper. The upstream INDEX-LOCAL-28
# engine is absent in this solo phase, so each test replaces only the late lookup.
_OFFLINE28_HITS = {
    "status": "ok",
    "message": "Recall funnel returned 0 cards.",
    "query": "ide",
    "hits": [],
    "hit_count": 0,
}
_OFFLINE28_CLOSED = dict(
    status="unavailable",
    requested="e5",
    effective=None,
    semantic=False,
    reason="unavailable",
    next_action="recheck",
    result=None,
)


class _Offline28:
    """Records every dispatch and answers with one canned engine result or error."""

    def __init__(self, monkeypatch):
        from strata_memory.pipeline import recall as recall_module

        self.calls = []
        self.answer = None
        self.error = None

        async def offline_index(**kwargs):
            self.calls.append(kwargs)
            if self.error is not None:
                raise self.error
            return self.answer

        monkeypatch.setattr(recall_module, "offline_index", offline_index, raising=False)


@pytest.fixture
def offline28(monkeypatch):
    return _Offline28(monkeypatch)


def _offline28_expected(mode, code, *, status, effective, semantic, next_action, result=None):
    return dict(
        status=status,
        requested=mode,
        effective=effective,
        semantic=semantic,
        reason=code,
        next_action=next_action,
        result=result,
    )


@pytest.mark.asyncio
async def test_offline28_dispatches_exactly_once_with_synthetic_personal_store(tmp_path, offline28):
    from strata_memory.storage.sqlite_vectors import SqliteVectorStore

    root = tmp_path / "palace"
    config = Config(palace_path=str(root))
    store = TruthStore(truth_db_path(root))
    chroma = SqliteVectorStore(root / "l2_vector")
    index_before = sorted(p.name for p in (root / "l2_vector").iterdir())
    before_env = {k: v for k, v in os.environ.items() if k.startswith("STRATA_")}
    offline28.answer = ("lexical", _OFFLINE28_HITS)
    result = await host.retrieve_offline(config, store, chroma, user_id="u1", mode="lexical", query="ide", limit=3)
    assert result == _offline28_expected(
        "lexical",
        "lexical",
        status="ready",
        effective="lexical",
        semantic=False,
        next_action="none",
        result=_OFFLINE28_HITS,
    )
    assert type(result) is dict and list(result) == [
        "status",
        "requested",
        "effective",
        "semantic",
        "reason",
        "next_action",
        "result",
    ]
    # The original recall payload is kept as-is, with its own query; nothing echoes the query outside it.
    assert result["result"] is _OFFLINE28_HITS and result["result"]["query"] == "ide"
    assert "query" not in result
    call = offline28.calls
    assert len(call) == 1 and call[0] == dict(
        config=config,
        store=store,
        chroma=chroma,
        user_id="u1",
        mode="lexical",
        query="ide",
        limit=3,
        rebuild=False,
        confirm=False,
    )
    assert call[0]["config"] is config and call[0]["store"] is store and call[0]["chroma"] is chroma
    # No environment, persisted config or index change from the wrapper itself.
    assert {k: v for k, v in os.environ.items() if k.startswith("STRATA_")} == before_env
    assert not (root / "config.json").exists()
    assert sorted(p.name for p in (root / "l2_vector").iterdir()) == index_before
    # Default limit and a plain diagnosis use the same single late lookup.
    offline28.answer = ("ready", None)
    diagnosis = await host.retrieve_offline(config, store, chroma, user_id="u1", mode="e5")
    assert diagnosis == _offline28_expected(
        "e5", "ready", status="ready", effective=None, semantic=False, next_action="none"
    )
    assert len(offline28.calls) == 2 and offline28.calls[1]["limit"] == 5 and offline28.calls[1]["query"] is None
    chroma.close()


@pytest.mark.parametrize(
    "changes",
    [
        dict(mode="hashing"),
        dict(mode="E5"),
        dict(mode=None),
        dict(mode=b"e5"),
        dict(mode=""),
        dict(rebuild=True),
        dict(rebuild=True, confirm=True),
        dict(rebuild=True, confirm=True, query="x"),
        dict(confirm=True),
        dict(rebuild=True, confirm=True, mode="lexical"),
        dict(rebuild=1),
        dict(confirm="yes"),
        dict(user_id=""),
        dict(user_id="   "),
        dict(user_id=None),
        dict(user_id=7),
        dict(query=""),
        dict(query="  \n"),
        dict(query=3),
        dict(query="x" * 2001),
        dict(limit=0),
        dict(limit=21),
        dict(limit=True),
        dict(limit=5.0),
        dict(limit="5"),
    ],
)
@pytest.mark.asyncio
async def test_offline28_rejects_invalid_arguments_before_dispatch(offline28, changes):
    kwargs = dict(user_id="u1", mode="e5", query="ide")
    kwargs.update(changes)
    with pytest.raises(ValueError) as err:
        await host.retrieve_offline(object(), object(), object(), **kwargs)
    # Constant cause only: never the mode, user, query or limit that was rejected.
    assert str(err.value) in {
        "OFFLINE_INVALID_MODE",
        "OFFLINE_INVALID_FLAGS",
        "OFFLINE_INVALID_USER_ID",
        "OFFLINE_INVALID_QUERY",
        "OFFLINE_INVALID_LIMIT",
    }
    for value in changes.values():
        assert not (isinstance(value, str) and value.strip()) or value not in str(err.value)
    assert not offline28.calls


@pytest.mark.parametrize(
    "asked,code,payload,expected",
    [
        (
            dict(mode="e5", rebuild=True, confirm=True),
            "rebuilt",
            None,
            _offline28_expected("e5", "rebuilt", status="rebuilt", effective=None, semantic=False, next_action="none"),
        ),
        (
            dict(mode="hash", rebuild=True, confirm=True),
            "assets_unavailable",
            None,
            _offline28_expected(
                "hash",
                "assets_unavailable",
                status="unavailable",
                effective=None,
                semantic=False,
                next_action="check_assets",
            ),
        ),
        (
            dict(mode="e5", rebuild=True, confirm=True),
            "rebuild_required",
            None,
            _offline28_expected(
                "e5", "rebuild_required", status="unavailable", effective=None, semantic=False, next_action="rebuild"
            ),
        ),
        (
            dict(mode="e5"),
            "ready",
            None,
            _offline28_expected("e5", "ready", status="ready", effective=None, semantic=False, next_action="none"),
        ),
        (
            dict(mode="lexical"),
            "ready",
            None,
            _offline28_expected("lexical", "ready", status="ready", effective=None, semantic=False, next_action="none"),
        ),
        (
            dict(mode="e5", query="ide"),
            "e5",
            _OFFLINE28_HITS,
            _offline28_expected(
                "e5", "e5", status="ready", effective="e5", semantic=True, next_action="none", result=_OFFLINE28_HITS
            ),
        ),
        (
            dict(mode="hash", query="ide"),
            "hash",
            _OFFLINE28_HITS,
            _offline28_expected(
                "hash",
                "hash",
                status="ready",
                effective="hash",
                semantic=False,
                next_action="none",
                result=_OFFLINE28_HITS,
            ),
        ),
        (
            dict(mode="e5", query="ide"),
            "fallback_assets",
            _OFFLINE28_HITS,
            _offline28_expected(
                "e5",
                "fallback_assets",
                status="degraded",
                effective="lexical",
                semantic=False,
                next_action="check_assets",
                result=_OFFLINE28_HITS,
            ),
        ),
        (
            dict(mode="hash", query="ide"),
            "fallback_index",
            _OFFLINE28_HITS,
            _offline28_expected(
                "hash",
                "fallback_index",
                status="degraded",
                effective="lexical",
                semantic=False,
                next_action="rebuild",
                result=_OFFLINE28_HITS,
            ),
        ),
        (
            dict(mode="e5", query="ide"),
            "fallback_vector",
            _OFFLINE28_HITS,
            _offline28_expected(
                "e5",
                "fallback_vector",
                status="degraded",
                effective="lexical",
                semantic=False,
                next_action="check_vectors",
                result=_OFFLINE28_HITS,
            ),
        ),
    ],
)
@pytest.mark.asyncio
async def test_offline28_translates_exact_code_payload_pairs(offline28, asked, code, payload, expected):
    offline28.answer = (code, payload)
    kwargs = dict(user_id="u1", **asked)
    result = await host.retrieve_offline(object(), object(), object(), **kwargs)
    assert result == expected
    assert result["result"] is payload
    assert result["semantic"] is (code == "e5")
    assert len(offline28.calls) == 1
    for key in ("rebuild", "confirm"):
        assert offline28.calls[0][key] is asked.get(key, False)


@pytest.mark.parametrize(
    "returned",
    [
        None,
        "e5",
        ["e5", _OFFLINE28_HITS],
        ("e5",),
        ("e5", _OFFLINE28_HITS, None),
        ("e5", None),
        ("e5", {"hits": None}),
        ("e5", {"hits": "secret"}),
        ("e5", {"hits": ()}),
        ("e5", [_OFFLINE28_HITS]),
        ("e5", "secret"),
        ("lexical", _OFFLINE28_HITS),
        ("hash", _OFFLINE28_HITS),
        ("ready", _OFFLINE28_HITS),
        ("rebuilt", _OFFLINE28_HITS),
        ("rebuild_required", _OFFLINE28_HITS),
        ("fallback_semantic", _OFFLINE28_HITS),
        ("fallback_vector", None),
        ("", _OFFLINE28_HITS),
        ("E5", _OFFLINE28_HITS),
        (b"e5", _OFFLINE28_HITS),
        (None, _OFFLINE28_HITS),
        ("e5-secret", _OFFLINE28_HITS),
    ],
)
@pytest.mark.asyncio
async def test_offline28_query_fails_closed_on_invalid_engine_response(offline28, returned):
    offline28.answer = returned
    result = await host.retrieve_offline(object(), object(), object(), user_id="u1", mode="e5", query="secret query")
    assert result == _OFFLINE28_CLOSED
    assert result["result"] is None and result["semantic"] is False
    assert json.dumps(result).count("secret") == 0
    assert len(offline28.calls) == 1


@pytest.mark.parametrize(
    "asked,returned",
    [
        (dict(mode="e5"), ("lexical", _OFFLINE28_HITS)),
        (dict(mode="e5"), ("e5", None)),
        (dict(mode="e5"), ("hash", None)),
        (dict(mode="e5"), ("rebuilt", None)),
        (dict(mode="e5"), ("fallback_index", None)),
        (dict(mode="e5"), ("fallback_vector", _OFFLINE28_HITS)),
        (dict(mode="e5"), ("ready", {"hits": []})),
        (dict(mode="lexical"), ("rebuild_required", None)),
        (dict(mode="lexical"), ("assets_unavailable", None)),
        (dict(mode="lexical"), ("lexical", None)),
        (dict(mode="lexical"), ("rebuilt", None)),
        (dict(mode="hash", rebuild=True, confirm=True), ("ready", None)),
        (dict(mode="hash", rebuild=True, confirm=True), ("hash", None)),
        (dict(mode="hash", rebuild=True, confirm=True), ("fallback_index", None)),
        (dict(mode="hash", rebuild=True, confirm=True), ("rebuilt", "secret")),
    ],
)
@pytest.mark.asyncio
async def test_offline28_diagnosis_fails_closed_on_invalid_engine_response(offline28, asked, returned):
    offline28.answer = returned
    result = await host.retrieve_offline(object(), object(), object(), user_id="u1", **asked)
    expected = dict(_OFFLINE28_CLOSED, requested=asked["mode"])
    assert result == expected
    assert len(offline28.calls) == 1


@pytest.mark.parametrize("mode", ["lexical", "hash", "e5"])
@pytest.mark.parametrize("query", [None, "ide"])
@pytest.mark.asyncio
async def test_offline28_engine_unavailable_fails_closed_without_cause(offline28, mode, query):
    offline28.error = ValueError("OFFLINE_UNAVAILABLE")
    kwargs = dict(user_id="u1", mode=mode, query=query)
    # A lexical diagnosis never rebuilds; vector modes exercise both plain and confirmed paths.
    if query is None and mode != "lexical":
        kwargs.update(rebuild=True, confirm=True)
    result = await host.retrieve_offline(object(), object(), object(), **kwargs)
    assert result == dict(_OFFLINE28_CLOSED, requested=mode)
    assert "OFFLINE_UNAVAILABLE" not in json.dumps(result)
    assert len(offline28.calls) == 1


@pytest.mark.asyncio
async def test_offline28_engine_validation_errors_and_cancellation_propagate(offline28):
    import asyncio

    offline28.error = ValueError("OFFLINE_INVALID_STORE")
    with pytest.raises(ValueError):
        await host.retrieve_offline(object(), object(), object(), user_id="u1", mode="e5", query="ide")
    offline28.error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await host.retrieve_offline(object(), object(), object(), user_id="u1", mode="e5", query="ide")
    assert len(offline28.calls) == 2


# JOIN-28: the real INDEX-LOCAL-28 engine behind the real UX-INDEX-28 wrapper,
# on the real legacy unstamped index. Nothing here patches the engine.
@pytest.mark.asyncio
async def test_join28_offline(tmp_path, monkeypatch):
    import json

    from strata_memory.embedder_stamp import identity_dict, read_stamp, stamp_path, write_stamp
    from strata_memory.ops import local_host as host
    from strata_memory.pipeline import recall as recall_module
    from tests.test_rebuild import _legacy_index

    # Control: without INDEX-LOCAL-28 this must fail by assertion, never by an import error.
    assert callable(getattr(recall_module, "offline_index", None)), "INDEX-LOCAL-28 engine missing"

    user_id = "user_a"
    claim = "Legacy memory created before embedder stamps were introduced."
    query = "legacy embedder stamps"
    hash_ident = identity_dict(provider="local", model="hashing", dimension=384, backend="hashing")
    cfg, store, chroma = _legacy_index(tmp_path)
    stamp = stamp_path(chroma.persist_dir)
    receipt = chroma.persist_dir / "offline_freshness.json"

    # JOIN-28 delta: the legacy factual_truth row defaults to L0 while the engine
    # recalls with include_l0=False. Promote the single synthetic row to L2 in this
    # temporary DB before the first SDK call so positive retrieval is eligible.
    with store._conn() as conn:
        changed = conn.execute("UPDATE memories SET layer='L2' WHERE user_id=?", (user_id,)).rowcount
        row_id = conn.execute("SELECT id FROM memories WHERE user_id=?", (user_id,)).fetchone()["id"]
    assert changed == 1

    def hit_ids(out):
        return [hit["id"] for hit in out["result"]["hits"]]

    def truth():
        with store._conn() as conn:
            return conn.execute("SELECT id, layer, user_id, fact_claim FROM memories").fetchall()

    def closed(requested, reason, next_action):
        return dict(
            status="unavailable",
            requested=requested,
            effective=None,
            semantic=False,
            reason=reason,
            next_action=next_action,
            result=None,
        )

    # 1. An explicitly confirmed hash rebuild replaces only the l2_vector companion.
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", rebuild=True, confirm=True)
    assert out["status"] == "rebuilt"
    assert out == dict(
        status="rebuilt",
        requested="hash",
        effective=None,
        semantic=False,
        reason="rebuilt",
        next_action="none",
        result=None,
    )
    assert chroma.count() == 1 and read_stamp(chroma.persist_dir) == hash_ident
    assert set(json.loads(receipt.read_text(encoding="utf-8"))) == {"version", "digest"}
    # Truth is never edited by a rebuild; the caller's config is not rewritten either.
    assert [(r["id"], r["layer"], r["user_id"], r["fact_claim"]) for r in truth()] == [(row_id, "L2", user_id, claim)]
    assert cfg.embedding.model == "hashing" and cfg.embedding.dimension == 4

    # 2. Real hash retrieval of the legacy memory; hash vectors are never semantic.
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=query)
    assert out["status"] == "ready" and out["reason"] == "hash"
    assert out["requested"] == "hash" and out["effective"] == "hash"
    assert out["semantic"] is False and out["next_action"] == "none"
    assert out["result"]["query"] == query and out["result"]["include_l0"] is False
    assert out["result"]["fusion"]["vector_hits"] == 1 and "vector_skipped" not in out["result"]["fusion"]
    assert hit_ids(out) == [row_id] and out["result"]["hits"][0]["layer"] == "L2"

    # 3. Lexical mode bypasses vectors and still retrieves the legacy memory.
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="lexical", query=query)
    assert out["status"] == "ready" and out["reason"] == "lexical"
    assert out["requested"] == "lexical" and out["effective"] == "lexical"
    assert out["semantic"] is False and out["next_action"] == "none"
    assert out["result"]["query"] == query and out["result"]["fusion"]["vector_hits"] == 0
    assert hit_ids(out) == [row_id]

    # 4. Missing E5 assets (only STRATA_E5_DIR is pointed at nothing): an explicit
    #    lexical-only fallback, never the old vectors, never semantic.
    monkeypatch.setenv("STRATA_E5_DIR", "")
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="e5", query=query)
    assert out["status"] == "degraded" and out["reason"] == "fallback_assets"
    assert out["requested"] == "e5" and out["effective"] == "lexical" and out["semantic"] is False
    assert out["next_action"] == "check_assets" and out["result"]["query"] == query and hit_ids(out) == [row_id]
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="e5")
    assert out == closed("e5", "assets_unavailable", "check_assets")
    old_stamp, old_receipt = stamp.read_bytes(), receipt.read_bytes()
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="e5", rebuild=True, confirm=True)
    assert out == closed("e5", "assets_unavailable", "check_assets")
    # A failed E5 rebuild preserves the published hash index and its receipt.
    assert chroma.count() == 1 and stamp.read_bytes() == old_stamp and receipt.read_bytes() == old_receipt
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash")
    assert out["status"] == "ready" and out["reason"] == "ready" and out["next_action"] == "none"

    # 5. A stale stamp (foreign embedder identity) is never read: lexical-only
    #    fallback with a rebuild action; nothing rebuilds without confirmation.
    stale = identity_dict(provider="local", model="hashing", dimension=384, backend="e5_onnx_v3")
    write_stamp(chroma.persist_dir, stale)
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=query)
    assert out["status"] == "degraded" and out["reason"] == "fallback_index"
    assert out["effective"] == "lexical" and out["semantic"] is False and out["next_action"] == "rebuild"
    assert out["result"]["query"] == query and hit_ids(out) == [row_id]
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash")
    assert out == closed("hash", "rebuild_required", "rebuild")
    assert read_stamp(chroma.persist_dir) == stale and chroma.count() == 1
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", rebuild=True, confirm=True)
    assert out["status"] == "rebuilt" and out["reason"] == "rebuilt" and out["next_action"] == "none"
    assert read_stamp(chroma.persist_dir) == hash_ident
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=query)
    assert out["status"] == "ready" and out["reason"] == "hash" and out["semantic"] is False

    # 6. Changed source data (truth edited outside the SDK) expires the receipt.
    with store._conn() as conn:
        conn.execute(
            "UPDATE memories SET fact_claim=? WHERE id=?", ("Legacy memory changed after the index was built.", row_id)
        )
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash")
    assert out == closed("hash", "rebuild_required", "rebuild")
    drifted = "legacy memory changed"
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=drifted)
    assert out["status"] == "degraded" and out["reason"] == "fallback_index" and out["next_action"] == "rebuild"
    assert out["effective"] == "lexical" and out["semantic"] is False
    assert out["result"]["query"] == drifted and hit_ids(out) == [row_id]
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", rebuild=True, confirm=True)
    assert out["status"] == "rebuilt"
    out = await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=drifted)
    assert out["status"] == "ready" and out["reason"] == "hash" and out["semantic"] is False
    assert hit_ids(out) == [row_id]

    # 7. Confirmation stays explicit; a foreign owner is rejected by the engine
    #    before destructive work and the SDK fails closed without the cause.
    before = (stamp.read_bytes(), receipt.read_bytes())
    with pytest.raises(ValueError):
        await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", rebuild=True)
    with pytest.raises(ValueError):
        await host.retrieve_offline(cfg, store, chroma, user_id=user_id, mode="hash", query=query, confirm=True)
    out = await host.retrieve_offline(cfg, store, chroma, user_id="other_user", mode="hash", rebuild=True, confirm=True)
    assert out == closed("hash", "unavailable", "recheck")
    assert (stamp.read_bytes(), receipt.read_bytes()) == before and chroma.count() == 1
    assert [(r["id"], r["layer"], r["user_id"]) for r in truth()] == [(row_id, "L2", user_id)]
