"""Embedding provider selection: SiliconFlow, OpenAI-compatible, local."""

from __future__ import annotations

import builtins
import json

import httpx
import pytest

from strata_memory.config import (
    EmbeddingConfig,
    embedding_requires_api_key,
    resolve_embedding_settings,
)
from strata_memory.embedding.base import EmbeddingProvider
from strata_memory.embedding.bge3_siliconflow import BGE3SiliconFlowProvider
from strata_memory.embedding.local import LocalEmbeddingProvider
from strata_memory.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider

_EMBED_ENV = (
    "STRATA_EMBEDDING_PROVIDER",
    "STRATA_EMBEDDING_BASE_URL",
    "STRATA_EMBEDDING_MODEL",
    "STRATA_EMBEDDING_DIMENSION",
    "STRATA_EMBEDDING_TRUNCATE",
    "STRATA_EMBEDDING_ALLOW_EMPTY_KEY",
    "STRATA_EMBEDDING_API_KEY",
    "STRATA_API_KEY",
    "SILICONFLOW_API_KEY",
    "OPENAI_API_KEY",
    "STRATA_LOCAL_EMBED_BACKEND",
    "STRATA_EMBEDDING_HASH_FALLBACK",
)


@pytest.fixture
def clean_embed_env(monkeypatch):
    for name in _EMBED_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_are_local(clean_embed_env):
    settings = resolve_embedding_settings(EmbeddingConfig())
    assert settings.provider == "local"
    assert settings.model == "sentence-transformers/all-MiniLM-L6-v2"
    assert settings.base_url == ""
    assert settings.dimension == 384
    assert not embedding_requires_api_key(settings.provider, settings.base_url)


def test_provider_only_saved_config_uses_that_providers_defaults(tmp_path, clean_embed_env):
    from strata_memory.config import load_config

    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "config.json").write_text(
        json.dumps({"version": "2.1.0", "embedding": {"provider": "siliconflow"}}),
        encoding="utf-8",
    )
    cfg = load_config(str(palace))
    assert cfg.embedding.provider == "siliconflow"
    assert cfg.embedding.model == "BAAI/bge-m3"
    assert cfg.embedding.base_url == "https://api.siliconflow.cn/v1"
    assert cfg.embedding.dimension == 384


def test_palace_without_embedding_block_stays_on_siliconflow(tmp_path, clean_embed_env):
    from strata_memory.config import load_config

    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "config.json").write_text(json.dumps({"version": "2.1.0", "mode": "personal"}), encoding="utf-8")
    cfg = load_config(str(palace))
    assert cfg.embedding.provider == "siliconflow"
    assert cfg.embedding.model == "BAAI/bge-m3"


def test_missing_config_file_defaults_to_local(tmp_path, clean_embed_env):
    from strata_memory.config import load_config

    cfg = load_config(str(tmp_path / "new-palace"))
    assert cfg.embedding.provider == "local"
    assert cfg.embedding.model == "sentence-transformers/all-MiniLM-L6-v2"


def test_env_can_still_select_siliconflow(clean_embed_env):
    clean_embed_env.setenv("STRATA_EMBEDDING_PROVIDER", "siliconflow")
    settings = resolve_embedding_settings(EmbeddingConfig())
    assert settings.provider == "siliconflow"
    assert settings.model == "BAAI/bge-m3"
    assert settings.base_url == "https://api.siliconflow.cn/v1"
    assert embedding_requires_api_key(settings.provider, settings.base_url)


def test_env_overrides_saved_endpoint(clean_embed_env):
    clean_embed_env.setenv("STRATA_EMBEDDING_BASE_URL", "https://embed.example/v1/")
    clean_embed_env.setenv("STRATA_EMBEDDING_MODEL", "custom-embed")
    clean_embed_env.setenv("STRATA_EMBEDDING_DIMENSION", "768")
    saved = EmbeddingConfig(provider="siliconflow", model="BAAI/bge-m3", dimension=384)
    settings = resolve_embedding_settings(saved)
    assert settings.provider == "siliconflow"
    assert settings.model == "custom-embed"
    assert settings.base_url == "https://embed.example/v1"
    assert settings.dimension == 768


def test_provider_switch_uses_that_providers_defaults(clean_embed_env):
    clean_embed_env.setenv("STRATA_EMBEDDING_PROVIDER", "openai")
    settings = resolve_embedding_settings(EmbeddingConfig())
    assert settings.provider == "openai"
    assert settings.model == "text-embedding-3-small"
    assert settings.base_url == "https://api.openai.com/v1"
    assert settings.dimension == 1536
    assert embedding_requires_api_key(settings.provider, settings.base_url)


def test_explicit_override_beats_env(clean_embed_env):
    clean_embed_env.setenv("STRATA_EMBEDDING_PROVIDER", "openai")
    clean_embed_env.setenv("STRATA_EMBEDDING_MODEL", "from-env")
    settings = resolve_embedding_settings(
        EmbeddingConfig(),
        overrides={"provider": "local", "model": "from-arg"},
    )
    assert settings.provider == "local"
    assert settings.model == "from-arg"
    assert settings.base_url == ""
    assert settings.dimension == 384
    assert not embedding_requires_api_key(settings.provider, settings.base_url)


def test_loopback_endpoint_does_not_require_a_key(clean_embed_env):
    assert not embedding_requires_api_key("openai_compatible", "http://127.0.0.1:11434/v1")
    assert not embedding_requires_api_key("openai_compatible", "http://localhost:8080/v1")
    assert embedding_requires_api_key("openai_compatible", "https://api.openai.com/v1")


def test_provider_specific_key_order(clean_embed_env):
    clean_embed_env.setenv("OPENAI_API_KEY", "sk-openaiopenaiopenaiopenaiopenai")
    clean_embed_env.setenv("SILICONFLOW_API_KEY", "sk-siliconflowsiliconflowsiliconflow")
    silicon = resolve_embedding_settings(EmbeddingConfig(), overrides={"provider": "siliconflow"})
    openai = resolve_embedding_settings(EmbeddingConfig(), overrides={"provider": "openai"})
    assert silicon.api_key.startswith("sk-silicon")
    assert openai.api_key.startswith("sk-openai")


def test_embedding_api_key_beats_strata_api_key(clean_embed_env):
    clean_embed_env.setenv("STRATA_EMBEDDING_API_KEY", "sk-embeddingspecificembeddingspecific")
    clean_embed_env.setenv("STRATA_API_KEY", "sk-genericgenericgenericgeneric")
    settings = resolve_embedding_settings(EmbeddingConfig())
    assert settings.api_key.startswith("sk-embedding")


@pytest.mark.asyncio
async def test_openai_compatible_posts_memory_text(clean_embed_env):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.25, 0.5, 0.75]}]},
        )

    provider = OpenAICompatibleEmbeddingProvider(
        model="my-embed",
        base_url="https://embed.example/v1",
        api_key="sk-abcdefghijklmnopqrstuvwxyz012345",
        dimension=3,
        truncate=False,
        transport=httpx.MockTransport(handler),
    )
    vec = await provider.embed("memory text leaves the machine")
    assert vec == [0.25, 0.5, 0.75]
    assert seen["url"] == "https://embed.example/v1/embeddings"
    assert seen["body"]["model"] == "my-embed"
    assert seen["body"]["input"] == ["memory text leaves the machine"]
    assert seen["auth"] == "Bearer sk-abcdefghijklmnopqrstuvwxyz012345"
    await provider.close()


@pytest.mark.asyncio
async def test_siliconflow_truncates_bge_m3(clean_embed_env):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [float(i) for i in range(8)]}]},
        )

    provider = BGE3SiliconFlowProvider(
        model="BAAI/bge-m3",
        base_url="https://api.siliconflow.cn/v1",
        api_key="sk-abcdefghijklmnopqrstuvwxyz012345",
        dimension=4,
        transport=httpx.MockTransport(handler),
    )
    assert await provider.embed("fact") == [0.0, 1.0, 2.0, 3.0]
    await provider.close()


@pytest.mark.asyncio
async def test_non_mrl_model_rejects_dimension_mismatch(clean_embed_env):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
        )

    provider = OpenAICompatibleEmbeddingProvider(
        model="text-embedding-3-small",
        base_url="https://api.openai.com/v1",
        api_key="sk-abcdefghijklmnopqrstuvwxyz012345",
        dimension=3,
        truncate=False,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(RuntimeError, match="STRATA_EMBEDDING_DIMENSION"):
        await provider.embed("fact")
    await provider.close()


def test_factory_routes_providers(clean_embed_env):
    local = EmbeddingProvider.create("local", "sentence-transformers/all-MiniLM-L6-v2", "", "", 384)
    assert isinstance(local, LocalEmbeddingProvider)
    silicon = EmbeddingProvider.create(
        "siliconflow",
        "BAAI/bge-m3",
        "https://api.siliconflow.cn/v1",
        "sk-abcdefghijklmnopqrstuvwxyz012345",
        384,
    )
    assert isinstance(silicon, BGE3SiliconFlowProvider)
    other = EmbeddingProvider.create(
        "openai_compatible",
        "text-embedding-3-small",
        "https://api.openai.com/v1",
        "sk-abcdefghijklmnopqrstuvwxyz012345",
        1536,
    )
    assert isinstance(other, OpenAICompatibleEmbeddingProvider)
    assert not isinstance(other, BGE3SiliconFlowProvider)


def test_semantic_load_failure_names_the_hash_opt_in(clean_embed_env):
    provider = LocalEmbeddingProvider(model="sentence-transformers/all-MiniLM-L6-v2", dimension=384)
    with pytest.raises(RuntimeError, match="STRATA_LOCAL_EMBED_BACKEND=hash"):
        provider._semantic_failed(TimeoutError("download timed out"), "fastembed")


@pytest.mark.asyncio
async def test_hash_backend_env_skips_semantic_load(clean_embed_env):
    clean_embed_env.setenv("STRATA_LOCAL_EMBED_BACKEND", "hash")
    provider = LocalEmbeddingProvider(model="sentence-transformers/all-MiniLM-L6-v2", dimension=384)
    vec = await provider.embed("offline")
    assert provider.backend == "hashing"
    assert len(vec) == 384
    await provider.close()


@pytest.mark.asyncio
async def test_local_without_extra_uses_hashing_embedder(clean_embed_env):
    original_import = builtins.__import__

    def import_without_local_extras(name, *args, **kwargs):
        if name in {"fastembed", "sentence_transformers"}:
            raise ImportError(f"simulated missing optional dependency: {name}")
        return original_import(name, *args, **kwargs)

    clean_embed_env.setattr(builtins, "__import__", import_without_local_extras)
    provider = LocalEmbeddingProvider(model="sentence-transformers/all-MiniLM-L6-v2", dimension=384)
    vec = await provider.embed("stays on device")
    assert provider._backend == "hashing"
    assert len(vec) == 384
    assert abs(sum(v * v for v in vec) - 1.0) < 1e-6
    assert vec == await provider.embed("stays on device")
    assert "uv sync --extra local" in provider.install_hint
    await provider.close()


def test_create_config_publishes_private_config_and_allows_later_updates(tmp_path, clean_embed_env):
    import stat

    from strata_memory.config import Config, create_config, load_config, save_config

    palace = tmp_path / "palace"
    key = "sk-explicitkeyexplicitkeyexplicitkey"
    cfg = Config(
        palace_path=str(palace),
        embedding=EmbeddingConfig(
            provider="siliconflow",
            model="BAAI/bge-m3",
            api_key=key,
            dimension=384,
        ),
    )
    assert create_config(cfg) is None

    cfg_file = palace / "config.json"
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert raw["embedding"]["api_key"] == ""
    assert "api_key_prefix" not in raw["embedding"]
    assert cfg.embedding.api_key == key
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    loaded = load_config(str(palace))
    assert loaded.embedding.provider == "siliconflow"
    loaded.tenant_id = "updated-tenant"
    assert save_config(loaded) is None
    updated = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert updated["tenant_id"] == "updated-tenant"
    assert updated["embedding"]["api_key"] == ""
    assert "api_key_prefix" not in updated["embedding"]
    assert load_config(str(palace)).tenant_id == "updated-tenant"
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600


def test_create_config_concurrent_publish_has_exactly_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from strata_memory.config import Config, create_config

    palace = tmp_path / "palace"

    def publish(index):
        cfg = Config(palace_path=str(palace), tenant_id=f"tenant-{index}")
        try:
            create_config(cfg)
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(publish, range(16)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 15
    cfg_file = palace / "config.json"
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert raw["tenant_id"] in {f"tenant-{index}" for index in range(16)}
    assert list(palace.iterdir()) == [cfg_file]


def test_create_config_refuses_every_existing_target_without_touching_it(tmp_path):
    from strata_memory.config import Config, create_config

    for kind in ("regular", "symlink", "broken_symlink", "directory"):
        palace = tmp_path / kind
        palace.mkdir()
        cfg_file = palace / "config.json"
        target = tmp_path / f"{kind}-target.json"
        if kind == "regular":
            cfg_file.write_bytes(b"original config bytes")
        elif kind == "symlink":
            target.write_bytes(b"linked original")
            cfg_file.symlink_to(target)
        elif kind == "broken_symlink":
            cfg_file.symlink_to(target)
        else:
            cfg_file.mkdir()

        with pytest.raises(FileExistsError):
            create_config(Config(palace_path=str(palace), tenant_id="replacement"))

        if kind == "regular":
            assert cfg_file.read_bytes() == b"original config bytes"
        elif kind == "symlink":
            assert cfg_file.is_symlink()
            assert target.read_bytes() == b"linked original"
        elif kind == "broken_symlink":
            assert cfg_file.is_symlink()
            assert not target.exists()
        else:
            assert cfg_file.is_dir()


def test_save_config_interrupted_replace_preserves_old_bytes_and_cleans_temp(tmp_path, monkeypatch):
    import os
    import stat

    from strata_memory.config import Config, save_config

    palace = tmp_path / "palace"
    save_config(Config(palace_path=str(palace), tenant_id="original"))
    cfg_file = palace / "config.json"
    original_bytes = cfg_file.read_bytes()
    observed = {}

    def interrupt_replace(source, target):
        observed["source"] = source
        observed["target"] = target
        observed["mode"] = stat.S_IMODE(os.stat(source).st_mode)
        assert cfg_file.read_bytes() == original_bytes
        raise OSError("simulated publication interruption")

    monkeypatch.setattr("strata_memory.config.os.replace", interrupt_replace)
    with pytest.raises(OSError, match="simulated publication interruption"):
        save_config(Config(palace_path=str(palace), tenant_id="replacement"))

    assert observed["target"] == cfg_file
    assert observed["mode"] == 0o600
    assert cfg_file.read_bytes() == original_bytes
    assert list(palace.iterdir()) == [cfg_file]


def test_save_config_rejects_symlinks_and_nonregular_targets(tmp_path):
    from strata_memory.config import Config, save_config

    palace = tmp_path / "palace"
    palace.mkdir()
    cfg_file = palace / "config.json"
    target = tmp_path / "target.json"
    target.write_bytes(b"target must survive")
    cfg_file.symlink_to(target)

    with pytest.raises(OSError, match="non-regular config"):
        save_config(Config(palace_path=str(palace), tenant_id="replacement"))
    assert cfg_file.is_symlink()
    assert target.read_bytes() == b"target must survive"

    cfg_file.unlink()
    cfg_file.symlink_to(tmp_path / "missing-target")
    with pytest.raises(OSError, match="non-regular config"):
        save_config(Config(palace_path=str(palace)))
    assert cfg_file.is_symlink()

    cfg_file.unlink()
    cfg_file.mkdir()
    with pytest.raises(OSError, match="non-regular config"):
        save_config(Config(palace_path=str(palace)))
    assert cfg_file.is_dir()
    assert list(cfg_file.iterdir()) == []


def test_save_config_does_not_persist_environment_key_or_change_legacy_provider(tmp_path, clean_embed_env):
    from strata_memory.config import load_config, save_config

    palace = tmp_path / "palace"
    palace.mkdir()
    cfg_file = palace / "config.json"
    cfg_file.write_text(json.dumps({"version": "2.1.0", "mode": "personal"}), encoding="utf-8")
    key = "sk-environmentkeyenvironmentkey"
    clean_embed_env.setenv("STRATA_API_KEY", key)

    cfg = load_config(str(palace))
    assert cfg.embedding.provider == "siliconflow"
    assert cfg.embedding.api_key == key
    save_config(cfg)

    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert raw["embedding"]["provider"] == "siliconflow"
    assert raw["embedding"]["api_key"] == ""
    assert "api_key_prefix" not in raw["embedding"]
    assert cfg.embedding.api_key == key

    clean_embed_env.delenv("STRATA_API_KEY")
    reloaded = load_config(str(palace))
    assert reloaded.embedding.provider == "siliconflow"
    assert reloaded.embedding.model == "BAAI/bge-m3"
    assert reloaded.embedding.api_key == ""
