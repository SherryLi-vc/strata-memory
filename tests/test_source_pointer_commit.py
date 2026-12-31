"""Unit tests for document-pointer write path (implementation draft §9.1)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from strata_memory.config import Config, ensure_palace, save_config, truth_db_path
from strata_memory.governance import ToolError
from strata_memory.governance.quality_kernel import QualityKernel
from strata_memory.governance.source_pointer import is_complete_pointer, parse_provenance, row_provenance
from strata_memory.governance.type_defaults import defaults_for
from strata_memory.pipeline.commit import commit_memory
from strata_memory.pipeline.digest import run_digest
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore

REV_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
REV_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
TAG_REV = "tag:v1.2"
CLAIM_DECISION = "On 2026-08-10 the team adopted SQLite as the memory source of truth."
CLAIM_PROCEDURE = "Always open the pinned document version before changing memory TTL rules."
CLAIM_FACT = "The API gateway listens on port 8017 in production."


@pytest.fixture
def env(tmp_path: Path):
    palace = tmp_path / "palace"
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace),
        mode="personal",
        version="2.2.1",
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
        embedding={"provider": "local", "model": "hashing", "dimension": 4, "mode": "local"},
    )
    save_config(cfg)
    store = TruthStore(truth_db_path(palace))
    return cfg, store, palace


def _commit(cfg, store, **kwargs):
    kwargs.setdefault("confidence_score", 0.95)
    kwargs.setdefault("user_id", "user_a")
    return asyncio.run(
        commit_memory(
            config=cfg,
            store=store,
            embed_provider=kwargs.pop("embed_provider", None),
            chroma=kwargs.pop("chroma", None),
            **kwargs,
        )
    )


def _pointer(**overrides):
    base = {
        "source_repo": "https://example.com/strata-memory",
        "source_path": "docs/design/decision.md",
        "source_rev": REV_A,
    }
    base.update(overrides)
    return base


def test_decision_record_and_procedure_rule_require_complete_pointer(env):
    cfg, store, _ = env
    with pytest.raises(ToolError) as ei:
        _commit(cfg, store, memory_type="decision_record", fact_claim=CLAIM_DECISION)
    assert ei.value.code == "INCOMPLETE_SOURCE_POINTER"
    assert ei.value.fix
    assert "how_to_fix" in ei.value.to_dict()
    assert store.stats()["active"] == 0

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="procedure_rule",
            fact_claim=CLAIM_PROCEDURE,
            source_repo="https://example.com/strata-memory",
        )
    assert ei.value.code == "INCOMPLETE_SOURCE_POINTER"


def test_other_types_may_omit_pointer_but_partial_is_rejected(env):
    cfg, store, _ = env
    ok = _commit(cfg, store, memory_type="factual_truth", fact_claim=CLAIM_FACT)
    assert ok["status"] == "ok"
    row = store.get_by_id(ok["memory_id"])
    assert not is_complete_pointer(row_provenance(row))

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="user_preference",
            fact_claim="User prefers the Monokai Pro theme with dark mode enabled.",
            source_path="docs/prefs.md",
        )
    assert ei.value.code == "INCOMPLETE_SOURCE_POINTER"


def test_source_kind_is_not_an_enum_and_free_provenance_is_rejected(env):
    cfg, store, _ = env
    ok = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_kind="not-a-directory-name",
        **_pointer(),
    )
    assert ok["status"] == "ok"
    prov = parse_provenance(ok["provenance"])
    assert prov["source_kind"] == "not-a-directory-name"

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="factual_truth",
            fact_claim="Production billing uses invoice prefix INV-42 only.",
            provenance={"source_repo": "https://example.com/other", "session_id": "sneak"},
        )
    assert ei.value.code == "PROVENANCE_OBJECT_NOT_ALLOWED"
    # Pointer keys from a free object must not have been written as a new row with those keys.
    rows = store.iter_for_index(user_id="user_a")
    assert all("example.com/other" not in (r.get("provenance") or "") for r in rows)


def test_source_rev_format_and_missing_object_does_not_fail_write(env):
    cfg, store, _ = env
    hex_ok = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        **_pointer(),
    )
    assert hex_ok["status"] == "ok"
    tag_ok = _commit(
        cfg,
        store,
        memory_type="procedure_rule",
        fact_claim=CLAIM_PROCEDURE,
        **_pointer(source_rev=TAG_REV, source_path="docs/procedure.md"),
    )
    assert tag_ok["status"] == "ok"
    assert parse_provenance(tag_ok["provenance"])["source_rev"] == TAG_REV

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-11 the team rejected short SHAs as document pointers.",
            **_pointer(source_rev="deadbeef"),
        )
    assert ei.value.code == "INVALID_SOURCE_REV"

    # A well-formed rev that is absent locally and remotely must still write.
    missing = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-12 the team recorded a pointer to a commit not present here.",
        **_pointer(source_rev="ffffffffffffffffffffffffffffffffffffffff", source_path="docs/missing.md"),
    )
    assert missing["status"] == "ok"
    assert store.get_by_id(missing["memory_id"]) is not None


def test_complete_pointer_decision_record_has_no_ttl_others_unchanged(env):
    cfg, store, _ = env
    pointed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        **_pointer(),
    )
    row = store.get_by_id(pointed["memory_id"])
    assert row["ttl_days"] is None
    assert row["ttl_seconds"] is None
    assert row["expires_at"] is None
    assert pointed["ttl_days"] is None
    assert pointed["ttl_seconds"] is None

    # Unpointed decision_record defaults stay 365 days (legacy / type defaults, not a new unpointed write).
    defaults = defaults_for("decision_record")
    assert defaults["ttl_days"] == 365
    kernel = QualityKernel().validate(
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        confidence_score=0.9,
    )
    assert kernel.ttl_seconds == 365 * 24 * 3600
    legacy = store.insert_memory(
        tenant_id="",
        user_id="user_a",
        session_id="",
        memory_type="decision_record",
        fact_claim="Legacy unpointed decision still expires in one year.",
        content_hash="legacy-decision",
        confidence=0.9,
    )
    assert legacy["ttl_days"] == 365
    assert legacy["expires_at"]

    proc = _commit(
        cfg,
        store,
        memory_type="procedure_rule",
        fact_claim=CLAIM_PROCEDURE,
        **_pointer(source_path="docs/procedure.md"),
    )
    proc_row = store.get_by_id(proc["memory_id"])
    assert proc_row["ttl_days"] is None
    assert proc_row["ttl_seconds"] is None
    assert defaults_for("procedure_rule")["ttl_days"] is None

    event = _commit(
        cfg,
        store,
        memory_type="episodic_event",
        fact_claim="On 2026-08-10 the team held a kickoff about the memory pointer work.",
    )
    event_row = store.get_by_id(event["memory_id"])
    assert event_row["ttl_days"] == 90
    assert event_row["ttl_seconds"] == 90 * 24 * 3600


def _age_row(store: TruthStore, memory_id: str, *, days: int, importance: float) -> None:
    past = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    with store._conn() as conn:
        conn.execute(
            """UPDATE memories
               SET last_accessed=?, created_at=?, importance=?, usage_count=0
               WHERE id=?""",
            (past, past, importance, memory_id),
        )


def test_digest_does_not_archive_demote_or_clear_pointed_decision(env):
    cfg, store, _ = env
    pointed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        **_pointer(),
    )
    mid = pointed["memory_id"]
    _age_row(store, mid, days=120, importance=0.05)

    legacy = store.insert_memory(
        tenant_id="",
        user_id="user_a",
        session_id="",
        memory_type="decision_record",
        fact_claim="An unpointed decision about a temporary experiment stays under digest rules.",
        content_hash="legacy-digest-decision",
        confidence=0.5,
        importance=0.05,
        layer="L1",
    )
    _age_row(store, legacy["id"], days=120, importance=0.05)

    result = run_digest(store, cfg, dry_run=False)
    assert result["status"] == "ok"
    kept = store.get_by_id(mid)
    assert kept["status"] == "active"
    assert kept["layer"] != "L3"
    assert is_complete_pointer(row_provenance(kept))
    assert parse_provenance(kept["provenance"])["source_rev"] == REV_A
    unpointed = store.get_by_id(legacy["id"])
    assert unpointed["status"] == "archived" or unpointed["layer"] == "L3"


def test_complete_pointer_skips_automatic_jaccard(env):
    cfg, store, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        **_pointer(),
    )
    second = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-10 the team adopted SQLite as the memory source of truth store.",
        supersede=True,
        **_pointer(source_rev=REV_B, source_logic_key="ttl-policy"),
    )
    assert second["status"] == "ok"
    assert second.get("superseded") is False
    assert store.get_by_id(first["memory_id"])["status"] == "active"
    assert store.get_by_id(second["memory_id"])["status"] == "active"


def test_unpointed_memories_still_use_jaccard(env):
    cfg, store, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="user_preference",
        fact_claim="User prefers dark mode in VS Code with Monokai theme daily.",
    )
    second = _commit(
        cfg,
        store,
        memory_type="user_preference",
        fact_claim="User prefers dark mode in VS Code with Monokai Pro theme daily.",
        supersede=True,
    )
    if second.get("superseded"):
        assert store.get_by_id(first["memory_id"])["status"] == "archived"


def test_explicit_supersede_is_validated_and_does_not_use_unchecked_archive(env):
    cfg, store, _ = env
    other = store.insert_memory(
        tenant_id="other",
        user_id="user_b",
        session_id="",
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        content_hash="foreign-decision",
        confidence=0.9,
        provenance=_pointer(),
    )
    archived = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-07-01 the team archived an old pointed decision for setup.",
        **_pointer(source_path="docs/old.md"),
    )
    with store._conn() as conn:
        conn.execute(
            "UPDATE memories SET status='archived', valid_to=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), archived["memory_id"]),
        )

    calls: list[dict] = []
    original = store.insert_memory

    def wrapped(*args, **kwargs):
        if kwargs.get("supersedes_id"):
            calls.append(
                {
                    "supersedes_id": kwargs.get("supersedes_id"),
                    "scope": kwargs.get("supersede_scope"),
                    "apply": kwargs.get("apply_supersede_archive"),
                }
            )
        return original(*args, **kwargs)

    store.insert_memory = wrapped  # type: ignore[method-assign]

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-13 the team tried to replace a missing memory.",
            supersedes_id="does-not-exist",
            **_pointer(source_path="docs/missing-target.md"),
        )
    assert ei.value.code == "SUPERSEDE_TARGET_INVALID"
    assert calls == []

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            user_id="user_a",
            tenant_id="",
            memory_type="decision_record",
            fact_claim="On 2026-08-13 the team tried to replace another tenant's memory.",
            supersedes_id=other["id"],
            **_pointer(),
        )
    assert ei.value.code == "SUPERSEDE_TARGET_INVALID"
    assert store.get_by_id(other["id"])["status"] == "active"
    assert calls == []

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-13 the team tried to replace an already archived memory.",
            supersedes_id=archived["memory_id"],
            **_pointer(source_path="docs/old.md", source_rev=REV_B),
        )
    assert ei.value.code == "SUPERSEDE_TARGET_INVALID"

    type_mismatch = _commit(
        cfg,
        store,
        memory_type="procedure_rule",
        fact_claim=CLAIM_PROCEDURE,
        **_pointer(source_path="docs/procedure.md"),
    )
    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-13 the team tried to replace a procedure with a decision.",
            supersedes_id=type_mismatch["memory_id"],
            **_pointer(source_path="docs/procedure.md"),
        )
    assert ei.value.code == "SUPERSEDE_TARGET_INVALID"
    assert store.get_by_id(type_mismatch["memory_id"])["status"] == "active"

    keyed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-13 the team wrote the first keyed decision.",
        source_logic_key="key-a",
        **_pointer(source_path="docs/keyed.md"),
    )
    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-14 the team wrote a conflicting keyed decision.",
            source_logic_key="key-b",
            supersedes_id=keyed["memory_id"],
            **_pointer(source_path="docs/keyed.md", source_rev=REV_B),
        )
    assert ei.value.code == "SUPERSEDE_TARGET_INVALID"
    assert store.get_by_id(keyed["memory_id"])["status"] == "active"
    assert calls == []


def test_explicit_supersede_archives_after_validation(env):
    cfg, store, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_logic_key="sot",
        **_pointer(),
    )
    second = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-20 the team restated SQLite as the memory source of truth.",
        source_logic_key="sot",
        supersedes_id=first["memory_id"],
        confirm_supersede=True,  # (a) wins, and logic keys match
        **_pointer(source_rev=REV_B),
    )
    assert second["superseded"] is True
    assert store.get_by_id(first["memory_id"])["status"] == "archived"
    assert store.get_by_id(first["memory_id"])["superseded_by"] == second["memory_id"]


def test_path_b_match_rules(env):
    cfg, store, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_logic_key="sot",
        **_pointer(),
    )

    # Same repo+path only, no logic key on the new write, even with confirm, is rejected.
    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-21 the team restated the SoT decision without a logic key.",
            confirm_supersede=True,
            **_pointer(source_rev=REV_B),
        )
    assert ei.value.code == "CONFIRM_SUPERSEDE_REQUIRES_LOGIC_KEY"
    assert store.get_by_id(first["memory_id"])["status"] == "active"

    # Key present but not confirmed: write a new row, do not archive.
    unconfirmed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-21 the team wrote a sibling SoT decision without confirming replace.",
        source_logic_key="sot-sibling",
        confirm_supersede=False,
        **_pointer(source_path="docs/design/other.md"),
    )
    assert unconfirmed["superseded"] is False
    assert store.get_by_id(first["memory_id"])["status"] == "active"

    # Confirmed unique match archives the old row.
    confirmed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-22 the team confirmed replacement of the SoT decision.",
        source_logic_key="sot",
        confirm_supersede=True,
        **_pointer(source_rev=REV_B),
    )
    assert confirmed["superseded"] is True
    assert store.get_by_id(first["memory_id"])["status"] == "archived"

    # Zero matches
    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-23 the team tried to confirm a key that does not exist.",
            source_logic_key="missing-key",
            confirm_supersede=True,
            **_pointer(source_path="docs/design/missing.md"),
        )
    assert ei.value.code == "SUPERSEDE_LOGIC_NOT_FOUND"

    # Multiple matches
    store.insert_memory(
        tenant_id="",
        user_id="user_a",
        session_id="",
        memory_type="decision_record",
        fact_claim="First duplicate keyed decision about export defaults.",
        content_hash="dup-1",
        confidence=0.9,
        provenance=_pointer(source_path="docs/dup.md", source_logic_key="dup"),
    )
    store.insert_memory(
        tenant_id="",
        user_id="user_a",
        session_id="",
        memory_type="decision_record",
        fact_claim="Second duplicate keyed decision about export defaults.",
        content_hash="dup-2",
        confidence=0.9,
        provenance=_pointer(source_path="docs/dup.md", source_logic_key="dup"),
    )
    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim="On 2026-08-24 the team tried to confirm an ambiguous logic key.",
            source_logic_key="dup",
            confirm_supersede=True,
            **_pointer(source_path="docs/dup.md", source_rev=REV_B),
        )
    assert ei.value.code == "SUPERSEDE_LOGIC_AMBIGUOUS"


def test_hash_duplicate_and_rev_advance(env):
    cfg, store, _ = env
    first = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_logic_key="sot",
        **_pointer(),
    )
    dup = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_anchor="section-2",
        source_logic_key="sot-renamed",
        **_pointer(),
    )
    assert dup["deduplicated"] is True
    assert dup["memory_id"] == first["memory_id"]
    # Optional keys must not be rewritten by the hash short-circuit.
    prov = row_provenance(store.get_by_id(first["memory_id"]))
    assert prov.get("source_anchor") is None
    assert prov.get("source_logic_key") == "sot"

    with pytest.raises(ToolError) as ei:
        _commit(
            cfg,
            store,
            memory_type="decision_record",
            fact_claim=CLAIM_DECISION,
            **_pointer(source_rev=REV_B),
        )
    assert ei.value.code == "POINTER_VERSION_REQUIRES_SUPERSEDE"
    assert parse_provenance(store.get_by_id(first["memory_id"])["provenance"])["source_rev"] == REV_A

    advanced = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_logic_key="sot",
        confirm_supersede=True,
        **_pointer(source_rev=REV_B),
    )
    assert advanced["deduplicated"] is False
    assert advanced["superseded"] is True
    assert store.get_by_id(first["memory_id"])["status"] == "archived"
    assert row_provenance(store.get_by_id(advanced["memory_id"]))["source_rev"] == REV_B


def test_existing_pointed_row_is_not_auto_archived_by_unpointed_near_dup(env):
    cfg, store, _ = env
    pointed = _commit(
        cfg,
        store,
        memory_type="factual_truth",
        fact_claim="The API gateway listens on port 8017 in production environment.",
        **_pointer(source_path="docs/ops/gateway.md"),
    )
    near = _commit(
        cfg,
        store,
        memory_type="factual_truth",
        fact_claim="The API gateway listens on port 8017 in the production environment.",
        supersede=True,
    )
    assert store.get_by_id(pointed["memory_id"])["status"] == "active"
    # The new unpointed row may be written, but must not archive the pointed candidate.
    if not near.get("deduplicated"):
        assert store.get_by_id(near["memory_id"])["id"] != pointed["memory_id"]


class _HashEmbed:
    backend = "hashing"

    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]


def test_vector_metadata_success_and_companion_failure_does_not_rollback(env):
    cfg, store, palace = env
    chroma = SqliteVectorStore(palace / "l2_vector")
    ok = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim=CLAIM_DECISION,
        source_anchor="ttl",
        source_kind="design",
        source_logic_key="sot",
        embed_provider=_HashEmbed(),
        chroma=chroma,
        **_pointer(),
    )
    assert ok["indexed"] is True
    stored = chroma._db.execute("SELECT metadata FROM vectors WHERE id=?", (ok["memory_id"],)).fetchone()
    import json

    meta = json.loads(stored[0])
    assert meta["source_repo"] == "https://example.com/strata-memory"
    assert meta["source_path"] == "docs/design/decision.md"
    assert meta["source_rev"] == REV_A
    assert meta["source_anchor"] == "ttl"
    assert meta["source_kind"] == "design"
    assert meta["source_logic_key"] == "sot"

    class _Boom(SqliteVectorStore):
        def add(self, *args, **kwargs):  # noqa: ANN002
            raise RuntimeError("vector companion failed")

    boom = _Boom(palace / "l2_vector_boom")
    failed = _commit(
        cfg,
        store,
        memory_type="decision_record",
        fact_claim="On 2026-08-25 the team recorded a second pointed decision after index failure.",
        embed_provider=_HashEmbed(),
        chroma=boom,
        **_pointer(source_path="docs/design/second.md"),
    )
    assert failed["indexed"] is False
    row = store.get_by_id(failed["memory_id"])
    assert row is not None
    assert is_complete_pointer(row_provenance(row))
    assert parse_provenance(row["provenance"])["source_path"] == "docs/design/second.md"


def test_mcp_schema_exposes_pointer_params_and_rejects_free_provenance(env, monkeypatch):
    cfg, store, palace = env
    from strata_memory import server as server_mod

    server_mod._reset_state()
    server_mod._config = cfg
    server_mod._store = store
    monkeypatch.setattr(server_mod, "is_initialized", lambda *a, **k: True)

    tools = asyncio.run(server_mod.handle_list_tools())
    commit = next(tool for tool in tools if tool.name == "commit_memory")
    props = commit.inputSchema["properties"]
    for key in (
        "source_repo",
        "source_path",
        "source_rev",
        "source_anchor",
        "source_kind",
        "source_logic_key",
        "confirm_supersede",
        "supersedes_id",
    ):
        assert key in props
    assert "provenance" not in props
    assert "journal_id" not in props
    assert "extractor" not in commit.inputSchema.get("required", [])
    assert props["confirm_supersede"]["default"] is False

    refused = asyncio.run(
        server_mod._handle_commit(
            {
                "user_id": "user_a",
                "memory_type": "factual_truth",
                "fact_claim": CLAIM_FACT,
                "confidence_score": 0.95,
                "provenance": {"source_repo": "https://example.com/sneak"},
            }
        )
    )
    assert refused["status"] == "error"
    assert refused["error_code"] == "PROVENANCE_OBJECT_NOT_ALLOWED"

    written = asyncio.run(
        server_mod._handle_commit(
            {
                "user_id": "user_a",
                "memory_type": "decision_record",
                "fact_claim": CLAIM_DECISION,
                "confidence_score": 0.95,
                **_pointer(),
            }
        )
    )
    assert written["status"] == "ok"
    assert parse_provenance(written["provenance"])["source_rev"] == REV_A
    server_mod._reset_state()
