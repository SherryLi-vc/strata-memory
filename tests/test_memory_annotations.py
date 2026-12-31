"""Structured reasons are atomic, private, and compatible with old replay keys."""

import hashlib
import json
import sqlite3

import pytest

from strata_memory.application.project_memory import _remember_args
from strata_memory.governance import ToolError
from strata_memory.storage.truth_store import TruthStore
from tests.test_project_memory import env as env
from tests.test_project_memory import payload, store

META = dict(
    reason="Deployment must avoid the legacy listener.",
    source={"kind": "issue_comment", "ref": "issue:42"},
    context_tags=["gateway"],
)


async def test_metadata_roundtrip_dedup_conflict_and_delete(env):
    service, _, tokens, _ = env
    request = payload(**META)
    first = await service.remember(tokens["a"], request)
    detail = service.get(tokens["a"], {"memory_id": first["memory_id"]})
    for key, value in META.items():
        assert detail[key] == value
    assert detail["status"] == "active"
    assert detail["updated_at"]
    assert await service.remember(tokens["a"], request) == first
    assert (await service.remember(tokens["a"], payload("second", **META)))["deduplicated"]
    before = store(env).get_by_id(first["memory_id"])
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("conflict", **dict(META, reason="Changed rationale.")))
    assert exc.value.code == "CONFLICT_REQUIRES_REVIEW"
    assert store(env).get_by_id(first["memory_id"]) == before
    service.forget(tokens["a"], {"memory_id": first["memory_id"]})
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memory_annotations").fetchone()[0] == 0
        assert META["reason"] not in str([tuple(r) for r in conn.execute("SELECT * FROM idempotency_ledger")])


async def test_metadata_failure_rolls_back_all(env, monkeypatch):
    from strata_memory.storage import project_state

    service, _, tokens, _ = env

    def fail(*args):
        raise RuntimeError("injected ledger failure")

    monkeypatch.setattr(project_state, "record_request", fail)
    with pytest.raises(RuntimeError):
        await service.remember(tokens["a"], payload(**META))
    with store(env)._conn() as conn:
        for table in ("memories", "memory_annotations", "audit_log", "idempotency_ledger"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


async def test_old_request_hash_compatible_and_missing_annotations_conflict(env):
    service, _, tokens, _ = env
    original = _remember_args(payload())
    args = dict(
        memory_type="factual_truth",
        fact_claim=payload()["fact_claim"],
        confidence_score=0.95,
        source_repo=None,
        source_path=None,
        source_rev=None,
        source_anchor=None,
        source_hash=None,
        source_doc_id=None,
        supersedes_id=None,
    )
    # Freeze the actual previous-version canonical keys rather than deriving new metadata defaults.
    from strata_memory.governance.source_pointer import ALL_POINTER_KEYS

    args = {
        k: v
        for k, v in args.items()
        if k in {"memory_type", "fact_claim", "confidence_score", "supersedes_id"} | set(ALL_POINTER_KEYS)
    }
    for field in ALL_POINTER_KEYS:
        args[field] = None
    assert (
        original[1]
        == hashlib.sha256(
            json.dumps(args, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
    )
    first = await service.remember(tokens["a"], payload())
    assert await service.remember(tokens["a"], payload()) == first
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("new-metadata", **META))
    assert exc.value.code == "CONFLICT_REQUIRES_REVIEW"


@pytest.mark.parametrize(
    "metadata",
    [
        dict(reason=""),
        dict(source={"kind": "unknown", "ref": "x"}),
        dict(context_tags=["x"] * 11),
        dict(reason="sk-" + "abcdef1234567890" * 3),
    ],
)
async def test_invalid_metadata_cannot_write(env, metadata):
    service, _, tokens, _ = env
    with pytest.raises(ToolError):
        await service.remember(tokens["a"], payload(**metadata))
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0


def test_schema4_upgrade_preserves_old_fact(tmp_path):
    from tests.test_project_transactions import legacy_db

    path = tmp_path / "v4.db"
    legacy_db(path, version=4)
    upgraded = TruthStore(path)
    assert upgraded.get_by_id("old")["fact_claim"] == "Original amber fact"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "5"
        assert conn.execute("SELECT count(*) FROM memory_annotations").fetchone()[0] == 0


def test_legacy_annotation_reopen_supports_missing_and_nullable_rows(tmp_path):
    from strata_memory.storage.project_state import annotations

    path = tmp_path / "legacy-annotations.db"
    original = TruthStore(path)
    memories = {}
    for label in ("absent", "sql-null", "json-null", "valid-source"):
        memories[label] = original.insert_memory(
            tenant_id="t",
            user_id="u",
            session_id="",
            confidence=0.9,
            memory_type="factual_truth",
            fact_claim=f"Synthetic legacy fact: {label}",
            content_hash=label,
        )["id"]
    with original._conn() as conn:
        conn.execute("INSERT INTO memory_annotations VALUES (?,?,?)", (memories["sql-null"], None, None))
        conn.execute(
            "INSERT INTO memory_annotations VALUES (?,?,?)",
            (memories["json-null"], "  Preserve this reason.\n", "null"),
        )
        conn.execute(
            "INSERT INTO memory_annotations VALUES (?,?,?)",
            (
                memories["valid-source"],
                None,
                json.dumps({"kind": "manual", "ref": "  docs/原始说明.md  "}, ensure_ascii=False),
            ),
        )

    reopened = TruthStore(path)
    assert annotations(reopened, "missing-memory") is None
    assert annotations(reopened, memories["absent"]) is None
    assert annotations(reopened, memories["sql-null"]) == {"reason": None, "source": None}
    assert annotations(reopened, memories["json-null"]) == {"reason": "  Preserve this reason.\n", "source": None}
    assert annotations(reopened, memories["valid-source"]) == {
        "reason": None,
        "source": {"kind": "manual", "ref": "  docs/原始说明.md  "},
    }


@pytest.mark.parametrize(
    "source_json",
    [
        "",
        "   ",
        "{",
        "[]",
        '"null"',
        "0",
        "NaN",
        "Infinity",
        "-Infinity",
        '{"kind":"manual","ref":1e400}',
        '{"kind":"manual","kind":"other","ref":"private-duplicate"}',
        r'{"kind":"manual","kind":"other","ref":"private-escaped-duplicate"}',
        r'{"kind":"manual","ref":"first","ref":"private-last-value"}',
        '{"kind":"unknown","ref":"private-kind"}',
        '{"kind":"manual","ref":"x","trusted":true}',
        '{"kind":"manual","ref":"x","nested":{"ref":"one","ref":"two"}}',
        '{"kind":"manual"}',
        '{"ref":"x"}',
        '{"kind":null,"ref":"x"}',
        '{"kind":"manual","ref":null}',
        '{"kind":"manual","ref":"  \t\n"}',
        json.dumps({"kind": "manual", "ref": "x" * 513}),
        r'{"kind":"manual","ref":"\ud800"}',
        sqlite3.Binary(b'{"kind":"manual","ref":"private-blob"}'),
        sqlite3.Binary(b"\xff"),
    ],
)
def test_malformed_persisted_source_is_constant_and_read_only(tmp_path, source_json):
    from strata_memory.storage.project_state import annotations

    path = tmp_path / "malformed-source.db"
    store = TruthStore(path)
    memory_id = store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        confidence=0.9,
        memory_type="factual_truth",
        fact_claim="Synthetic malformed annotation fixture",
        content_hash="malformed-source",
    )["id"]
    with store._conn() as conn:
        conn.execute(
            "INSERT INTO memory_annotations VALUES (?,?,?)",
            (memory_id, "Persisted private reason", source_json),
        )
        before = tuple(
            conn.execute(
                """SELECT typeof(reason),hex(reason),typeof(source_json),hex(source_json)
                FROM memory_annotations WHERE memory_id=?""",
                (memory_id,),
            ).fetchone()
        )

    reopened = TruthStore(path)
    for _ in range(2):
        with pytest.raises(ValueError) as exc:
            annotations(reopened, memory_id)
        assert str(exc.value) == "INVALID_ANNOTATION"
        assert exc.value.__cause__ is None
        assert exc.value.__suppress_context__
        assert "private" not in str(exc.value)
    with sqlite3.connect(path) as conn:
        after = conn.execute(
            """SELECT typeof(reason),hex(reason),typeof(source_json),hex(source_json)
            FROM memory_annotations WHERE memory_id=?""",
            (memory_id,),
        ).fetchone()
    assert tuple(after) == before


@pytest.mark.parametrize(
    "reason",
    ["", " \t\n", "x" * 4001, sqlite3.Binary(b"private-reason-blob")],
)
def test_malformed_persisted_reason_is_constant_and_read_only(tmp_path, reason):
    from strata_memory.storage.project_state import annotations

    path = tmp_path / "malformed-reason.db"
    store = TruthStore(path)
    memory_id = store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        confidence=0.9,
        memory_type="factual_truth",
        fact_claim="Synthetic malformed reason fixture",
        content_hash="malformed-reason",
    )["id"]
    with store._conn() as conn:
        conn.execute("INSERT INTO memory_annotations VALUES (?,?,'null')", (memory_id, reason))
        before = tuple(
            conn.execute(
                "SELECT typeof(reason),hex(reason),hex(source_json) FROM memory_annotations WHERE memory_id=?",
                (memory_id,),
            ).fetchone()
        )

    reopened = TruthStore(path)
    for _ in range(2):
        with pytest.raises(ValueError) as exc:
            annotations(reopened, memory_id)
        assert str(exc.value) == "INVALID_ANNOTATION"
        assert exc.value.__cause__ is None
        assert exc.value.__suppress_context__
        assert "private" not in str(exc.value)
    with sqlite3.connect(path) as conn:
        after = conn.execute(
            "SELECT typeof(reason),hex(reason),hex(source_json) FROM memory_annotations WHERE memory_id=?",
            (memory_id,),
        ).fetchone()
    assert tuple(after) == before


@pytest.mark.parametrize("column", ["reason", "source_json"])
def test_invalid_utf8_annotation_text_is_constant_and_read_only(tmp_path, column):
    from strata_memory.storage.project_state import annotations

    path = tmp_path / "invalid-utf8.db"
    store = TruthStore(path)
    memory_id = store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        confidence=0.9,
        memory_type="factual_truth",
        fact_claim="Synthetic invalid UTF-8 fixture",
        content_hash="invalid-utf8",
    )["id"]
    with store._conn() as conn:
        if column == "reason":
            conn.execute(
                "INSERT INTO memory_annotations VALUES (?,CAST(X'FF' AS TEXT),'null')",
                (memory_id,),
            )
        else:
            conn.execute(
                "INSERT INTO memory_annotations VALUES (?,'Persisted private reason',CAST(X'FF' AS TEXT))",
                (memory_id,),
            )
        before = tuple(
            conn.execute(
                "SELECT typeof(reason),hex(reason),typeof(source_json),hex(source_json) FROM memory_annotations"
            ).fetchone()
        )

    reopened = TruthStore(path)
    for _ in range(2):
        with pytest.raises(ValueError) as exc:
            annotations(reopened, memory_id)
        assert str(exc.value) == "INVALID_ANNOTATION"
        assert exc.value.__cause__ is None
        assert exc.value.__suppress_context__
        assert "private" not in str(exc.value)
    with sqlite3.connect(path) as conn:
        after = conn.execute(
            "SELECT typeof(reason),hex(reason),typeof(source_json),hex(source_json) FROM memory_annotations"
        ).fetchone()
    assert tuple(after) == before
