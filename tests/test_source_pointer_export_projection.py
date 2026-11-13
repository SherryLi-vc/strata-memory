"""Export pointer fields, projection groups, and forget regression (draft §9.2.4–9.2.6)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from strata_memory.config import Config, ensure_palace, save_config, truth_db_path
from strata_memory.ops.projection import dump_markdown_projection
from strata_memory.pipeline.commit import commit_memory
from strata_memory.pipeline.export_json import EXPORT_FORMAT, export_memories
from strata_memory.pipeline.forget import forget_memories
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore

REV_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
REV_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CLAIM = "On 2026-08-10 the team adopted SQLite as the memory source of truth."


@pytest.fixture
def env(tmp_path: Path):
    palace = tmp_path / "palace"
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace),
        mode="personal",
        version="2.2.1",
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
    )
    save_config(cfg)
    store = TruthStore(truth_db_path(palace))
    chroma = SqliteVectorStore(palace / "l2_vector")
    return cfg, store, palace, chroma


def _commit(cfg, store, **kwargs):
    kwargs.setdefault("confidence_score", 0.95)
    kwargs.setdefault("user_id", "user_a")
    return asyncio.run(
        commit_memory(config=cfg, store=store, embed_provider=None, chroma=None, **kwargs)
    )


def test_export_defaults_exclude_archived_and_lists_pointer_fields(env):
    cfg, store, _, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM,
        source_repo="https://example.com/strata-memory",
        source_path="docs/design/decision.md",
        source_rev=REV_A,
        source_anchor="ttl",
        source_kind="design",
        source_logic_key="sot",
    )
    second = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-20 the team restated SQLite as the memory source of truth.",
        source_repo="https://example.com/strata-memory",
        source_path="docs/design/decision.md",
        source_rev=REV_B,
        source_logic_key="sot",
        supersedes_id=first["memory_id"],
    )
    assert store.get_by_id(first["memory_id"])["status"] == "archived"
    assert second["status"] == "ok"

    exported = export_memories(store=store, user_id="user_a")
    assert exported["format"] == EXPORT_FORMAT
    assert exported["scope"]["include_archived"] is False
    assert exported["count"] == 1
    item = exported["memories"][0]
    assert item["id"] == second["memory_id"]
    assert item["source_repo"] == "https://example.com/strata-memory"
    assert item["source_path"] == "docs/design/decision.md"
    assert item["source_rev"] == REV_B
    assert item["source_logic_key"] == "sot"
    assert "provenance" in item
    assert item["provenance"]["source_rev"] == REV_B

    with_archived = export_memories(store=store, user_id="user_a", include_archived=True)
    ids = {row["id"] for row in with_archived["memories"]}
    assert first["memory_id"] in ids
    assert second["memory_id"] in ids


def test_projection_includes_decision_record_and_is_readonly(env):
    cfg, store, palace, _ = env
    written = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM,
        source_repo="https://example.com/strata-memory",
        source_path="docs/design/decision.md",
        source_rev=REV_A,
        source_anchor="ttl",
        source_kind="design",
        source_logic_key="sot",
    )
    before = store.get_by_id(written["memory_id"])
    before_prov = before["provenance"]
    out = dump_markdown_projection(store, palace, user_id="user_a")
    assert out["status"] == "ok"
    decision = palace / "projection" / "users" / "user_a" / "decision_record.md"
    assert decision.is_file()
    text = decision.read_text(encoding="utf-8")
    assert "read_only: true" in text
    assert "source_repo: https://example.com/strata-memory" in text
    assert "source_path: docs/design/decision.md" in text
    assert f"source_rev: {REV_A}" in text
    assert "source_logic_key: sot" in text
    assert CLAIM in text
    after = store.get_by_id(written["memory_id"])
    assert after["provenance"] == before_prov
    assert after["status"] == before["status"]
    assert after["fact_claim"] == before["fact_claim"]
    assert after["updated_at"] == before["updated_at"]


def test_forget_memory_defaults_to_hard_delete_with_include_chain(env):
    cfg, store, _, chroma = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM,
        source_repo="https://example.com/strata-memory",
        source_path="docs/design/decision.md",
        source_rev=REV_A,
        source_logic_key="sot",
    )
    second = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-20 the team restated SQLite as the memory source of truth.",
        source_repo="https://example.com/strata-memory",
        source_path="docs/design/decision.md",
        source_rev=REV_B,
        source_logic_key="sot",
        supersedes_id=first["memory_id"],
    )
    result = forget_memories(store=store, chroma=chroma, user_id="user_a", memory_id=second["memory_id"])
    assert result["status"] == "ok"
    assert result["include_chain"] is True
    assert first["memory_id"] in result["deleted_ids"]
    assert second["memory_id"] in result["deleted_ids"]
    assert store.get_by_id(first["memory_id"]) is None
    assert store.get_by_id(second["memory_id"]) is None

    from strata_memory.server import handle_list_tools

    tools = asyncio.run(handle_list_tools())
    forget = next(tool for tool in tools if tool.name == "forget_memory")
    assert forget.inputSchema["properties"]["include_chain"]["default"] is True
