"""Recall cards, expand fields, and pointer staleness (implementation draft §9.2.1–9.2.3)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from strata_memory import server as server_mod
from strata_memory.config import Config, ensure_palace, save_config, truth_db_path
from strata_memory.governance.source_pointer import COMPLETE_POINTER_WARNING, detect_pointer_staleness
from strata_memory.pipeline.commit import commit_memory
from strata_memory.pipeline.recall import recall_context
from strata_memory.storage.truth_store import TruthStore

REV_GHOST = "cccccccccccccccccccccccccccccccccccccccc"
CLAIM_POINTED = "On 2026-08-10 the team adopted SQLite as the memory source of truth."
CLAIM_UNPOINTED = "The API gateway listens on port 8017 in production."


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
    return cfg, TruthStore(truth_db_path(palace)), tmp_path


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**dict(**{k: v for k, v in __import__("os").environ.items()}), **env},
    )


def _init_repo(root: Path) -> Path:
    repo = root / "doc-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    docs = repo / "docs"
    docs.mkdir()
    (docs / "keep.md").write_text("keep v1\n", encoding="utf-8")
    _git(repo, "add", "docs/keep.md")
    _git(repo, "commit", "-m", "keep v1")
    return repo


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _commit(cfg, store, **kwargs):
    kwargs.setdefault("confidence_score", 0.95)
    kwargs.setdefault("user_id", "user_a")
    return asyncio.run(
        commit_memory(config=cfg, store=store, embed_provider=None, chroma=None, **kwargs)
    )


def _recall(cfg, store, query: str):
    return asyncio.run(
        recall_context(
            config=cfg,
            store=store,
            embed_provider=None,
            chroma=None,
            user_id="user_a",
            query=query,
            limit=8,
        )
    )


def test_mcp_commit_recall_expand_shows_pointer_and_missing_marker(env, monkeypatch):
    cfg, store, _ = env
    server_mod._reset_state()
    server_mod._config = cfg
    server_mod._store = store
    monkeypatch.setattr(server_mod, "is_initialized", lambda *a, **k: True)

    tools = asyncio.run(server_mod.handle_list_tools())
    commit_tool = next(tool for tool in tools if tool.name == "commit_memory")
    assert "source_repo" in commit_tool.inputSchema["properties"]
    assert "provenance" not in commit_tool.inputSchema["properties"]

    pointed = asyncio.run(
        server_mod._handle_commit(
            {
                "user_id": "user_a",
                "memory_type": "decision_record",
                "fact_claim": CLAIM_POINTED,
                "confidence_score": 0.95,
                "source_repo": "https://example.com/strata-memory",
                "source_path": "docs/design/decision.md",
                "source_rev": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
        )
    )
    assert pointed["status"] == "ok"
    unpointed = asyncio.run(
        server_mod._handle_commit(
            {
                "user_id": "user_a",
                "memory_type": "factual_truth",
                "fact_claim": CLAIM_UNPOINTED,
                "confidence_score": 0.95,
            }
        )
    )
    assert unpointed["status"] == "ok"

    recall = asyncio.run(
        server_mod._handle_recall(
            {"user_id": "user_a", "query": "SQLite memory source of truth", "limit": 8}
        )
    )
    assert recall["status"] == "ok"
    pointed_card = next(hit for hit in recall["hits"] if hit["id"] == pointed["memory_id"])
    assert pointed_card["source_path"] == "docs/design/decision.md"
    assert pointed_card["source_rev_short"] == "aaaaaaa"
    assert pointed_card["pointer_missing"] is False
    assert "source_rev" not in pointed_card or pointed_card.get("source_rev") != pointed_card["source_rev_short"]

    gateway = asyncio.run(
        server_mod._handle_recall({"user_id": "user_a", "query": "API gateway port 8017", "limit": 8})
    )
    unpointed_card = next(hit for hit in gateway["hits"] if hit["id"] == unpointed["memory_id"])
    assert unpointed_card["pointer_missing"] is True

    detail = server_mod._handle_expand({"user_id": "user_a", "memory_id": pointed["memory_id"]})
    assert detail["status"] == "ok"
    assert detail["source_repo"] == "https://example.com/strata-memory"
    assert detail["source_rev"] == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert detail["source_rev"] != detail.get("source_rev_short")
    assert detail["source_path"] == "docs/design/decision.md"
    # Short form on the card must not replace the full repo/rev in expand.
    assert len(detail["source_rev"]) == 40
    server_mod._reset_state()


def test_stale_path_warns_but_still_returns(env):
    cfg, store, tmp = env
    repo = _init_repo(tmp)
    rev = _head(repo)
    written = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_POINTED,
        source_repo=str(repo),
        source_path="docs/missing.md",
        source_rev=rev,
    )
    out = _recall(cfg, store, "SQLite memory source of truth")
    card = next(hit for hit in out["hits"] if hit["id"] == written["memory_id"])
    assert card["pointer_warning"] == COMPLETE_POINTER_WARNING
    assert out["status"] == "ok"
    assert card["source_rev_short"] == rev[:7]


def test_missing_local_object_does_not_warn(env):
    cfg, store, tmp = env
    repo = _init_repo(tmp)
    written = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_POINTED,
        source_repo=str(repo),
        source_path="docs/keep.md",
        source_rev=REV_GHOST,
    )
    out = _recall(cfg, store, "SQLite memory source of truth")
    card = next(hit for hit in out["hits"] if hit["id"] == written["memory_id"])
    assert "pointer_warning" not in card
    assert card.get("pointer_warning") != "已过期"
    assert detect_pointer_staleness(
        source_repo=str(repo), source_path="docs/keep.md", source_rev=REV_GHOST
    ) is None


def test_tip_ahead_with_historical_path_does_not_warn(env):
    cfg, store, tmp = env
    repo = _init_repo(tmp)
    historical = _head(repo)
    (repo / "docs" / "keep.md").write_text("keep v2 tip\n", encoding="utf-8")
    (repo / "docs" / "extra.md").write_text("tip only\n", encoding="utf-8")
    _git(repo, "add", "docs/keep.md", "docs/extra.md")
    _git(repo, "commit", "-m", "advance tip")
    tip = _head(repo)
    assert tip != historical
    written = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_POINTED,
        source_repo=str(repo),
        source_path="docs/keep.md",
        source_rev=historical,
    )
    out = _recall(cfg, store, "SQLite memory source of truth")
    card = next(hit for hit in out["hits"] if hit["id"] == written["memory_id"])
    assert "pointer_warning" not in card
    assert card["source_rev_short"] == historical[:7]
    assert card["source_rev_short"] != tip[:7]


def test_detection_failure_does_not_fail_recall(env, monkeypatch):
    cfg, store, tmp = env
    repo = _init_repo(tmp)
    rev = _head(repo)
    written = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_POINTED,
        source_repo=str(repo),
        source_path="docs/keep.md",
        source_rev=rev,
    )

    def boom(**kwargs):  # noqa: ANN003
        raise RuntimeError("git exploded")

    monkeypatch.setattr("strata_memory.pipeline.recall.detect_pointer_staleness", boom)
    out = _recall(cfg, store, "SQLite memory source of truth")
    assert out["status"] == "ok"
    card = next(hit for hit in out["hits"] if hit["id"] == written["memory_id"])
    assert "pointer_warning" not in card
    assert card["pointer_missing"] is False
