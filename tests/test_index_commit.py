"""INDEX-COMMIT regression tests using disposable SQLite stores."""

import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from strata_memory.config import CBTConfig, Config, EmbeddingConfig
from strata_memory.governance import ToolError
from strata_memory.pipeline.commit import commit_memory, promote_session
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore

# The solo branch deliberately has no INDEX-GUARD module. Install its reviewed
# contract only for tests; integration with the real module takes precedence.
try:
    import strata_memory.storage.index_guard  # noqa: F401
except ModuleNotFoundError:
    _guard = types.ModuleType("strata_memory.storage.index_guard")

    class SourceChanged(ValueError):
        def __init__(self):
            super().__init__("INDEX_SOURCE_CHANGED")

    @contextmanager
    def current_rows(store, rows, *, visible):
        fields = (
            "id",
            "tenant_id",
            "user_id",
            "content_hash",
            "fact_claim",
            "created_at",
            "memory_type",
            "session_id",
            "room",
            "layer",
            "provenance",
            "status",
            "valid_to",
            "expires_at",
            "is_negative_schema",
            "is_scratch",
        )
        with store._conn() as conn:
            if conn.in_transaction:
                raise SourceChanged()
            conn.execute("BEGIN IMMEDIATE")
            for snapshot in rows:
                if not isinstance(snapshot.get("id"), str) or not snapshot["id"]:
                    raise SourceChanged()
                found = conn.execute("SELECT * FROM memories WHERE id=?", (snapshot["id"],)).fetchone()
                if found is None:
                    raise SourceChanged()
                fresh = dict(found)
                if any(key not in snapshot or key not in fresh or snapshot[key] != fresh[key] for key in fields):
                    raise SourceChanged()
                expiry = fresh["expires_at"]
                try:
                    expires = datetime.fromisoformat(expiry) if expiry is not None else None
                except (TypeError, ValueError, OverflowError):
                    raise SourceChanged()
                if (
                    fresh["status"] != "active"
                    or fresh["valid_to"] is not None
                    or fresh["is_negative_schema"]
                    or fresh["is_scratch"]
                    or (
                        expires is not None
                        and (
                            expires.tzinfo is None
                            or expires.utcoffset() is None
                            or expires <= datetime.now(timezone.utc)
                        )
                    )
                    or not visible(conn, fresh)
                ):
                    raise SourceChanged()
            yield

    _guard.SourceChanged = SourceChanged
    _guard.current_rows = current_rows
    sys.modules[_guard.__name__] = _guard


class FakeEmbed:
    backend = "fake"

    def __init__(self, after_read=None, error=""):
        self.after_read = after_read
        self.error = error
        self.calls = 0

    async def embed(self, text):
        self.calls += 1
        if self.after_read is not None:
            self.after_read()
        if self.error:
            raise RuntimeError(self.error)
        return [0.25, 0.75]


class IndexCommitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.store = TruthStore(root / "truth.sqlite3")
        self.other = TruthStore(root / "truth.sqlite3")
        self.vectors = SqliteVectorStore(root / "vectors")
        self.config = Config(
            embedding=EmbeddingConfig(provider="openai", model="fake", dimension=2),
            cbt=CBTConfig(enabled=False),
        )
        self.deleted = []

    def tearDown(self):
        self.vectors.close()
        self.temp.cleanup()

    async def commit(self, embed, **overrides):
        args = {
            "config": self.config,
            "store": self.store,
            "embed_provider": embed,
            "chroma": self.vectors,
            "user_id": "user",
            "memory_type": "factual_truth",
            "fact_claim": "private race claim",
            "confidence_score": 0.9,
            "session_id": "session",
        }
        args.update(overrides)
        return await commit_memory(**args)

    def forget_current(self):
        rows = self.other.find_memories_for_forget(user_id="user", tenant_id="", memory_type="factual_truth")
        self.deleted = self.other.delete_ids([row["id"] for row in rows], user_id="user", tenant_id="")

    def audits(self):
        with self.store._conn() as conn:
            return [
                dict(row) for row in conn.execute("SELECT action,target,summary,after_snap FROM audit_log ORDER BY id")
            ]

    def assert_stale_error(self, caught, claim="private race claim"):
        self.assertEqual(caught.code, "INDEX_SOURCE_CHANGED")
        self.assertFalse(caught.retry_safe)
        self.assertEqual(caught.fields, {})
        payload = caught.to_dict()
        self.assertNotIn("memory_id", payload)
        self.assertNotIn("summary", payload)
        self.assertNotIn(claim, str(payload))

    async def test_healthy_commit_still_publishes_vector(self):
        result = await self.commit(FakeEmbed())
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["indexed"])
        mid = result["memory_id"]
        self.assertEqual(self.vectors.existing_ids([mid]), {mid})
        self.assertIn(
            "private race claim",
            self.vectors._db.execute("SELECT document FROM vectors WHERE id=?", (mid,)).fetchone()[0],
        )
        audits = self.audits()
        self.assertEqual([row["action"] for row in audits], ["commit_memory"])
        self.assertEqual(audits[0]["target"], mid)
        self.assertFalse(audits[0]["after_snap"])

    async def test_delete_during_embed_raises_and_never_reinserts_vector(self):
        with self.assertRaises(ToolError) as caught:
            await self.commit(FakeEmbed(after_read=self.forget_current))
        self.assert_stale_error(caught.exception)
        self.assertEqual(len(self.deleted), 1)
        self.assertIsNone(self.store.get_by_id(self.deleted[0]["id"]))
        self.assertEqual(self.vectors.count(), 0)
        self.assertEqual(self.audits(), [])

    async def test_delete_with_embed_error_is_not_error_fallback_success(self):
        secret_error = "embedding failed with private race claim"
        with self.assertRaises(ToolError) as caught:
            await self.commit(FakeEmbed(after_read=self.forget_current, error=secret_error))
        self.assert_stale_error(caught.exception)
        self.assertEqual(len(self.deleted), 1)
        self.assertEqual(self.vectors.count(), 0)
        audits = self.audits()
        self.assertEqual([row["action"] for row in audits], ["index_warning"])
        self.assertEqual(audits[0]["summary"], "Vector index failed (SoT intact)")
        self.assertNotIn(secret_error, str(audits))
        self.assertNotIn("private race claim", str(audits))

    async def test_healthy_vector_error_keeps_prior_fallback(self):
        secret_error = "private race claim in provider error"
        result = await self.commit(FakeEmbed(error=secret_error))
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["indexed"])
        self.assertIsNotNone(self.store.get_by_id(result["memory_id"]))
        self.assertEqual(self.vectors.count(), 0)
        audits = self.audits()
        self.assertEqual([row["action"] for row in audits], ["index_warning", "commit_memory"])
        self.assertNotIn(secret_error, str(audits))
        self.assertNotIn("private race claim", str(audits))

    async def test_scratch_commit_and_healthy_promotion(self):
        unused = FakeEmbed(after_read=lambda: self.fail("scratch commit embedded"))
        scratch = await self.commit(unused, is_scratch=True)
        self.assertEqual(unused.calls, 0)
        self.assertFalse(scratch["indexed"])
        self.assertEqual(self.vectors.count(), 0)

        promoted = await promote_session(
            store=self.store,
            config=self.config,
            embed_provider=FakeEmbed(),
            chroma=self.vectors,
            user_id="user",
            session_id="session",
        )
        self.assertEqual(promoted["count"], 1)
        self.assertEqual(promoted["indexed"], 1)
        self.assertEqual(self.vectors.existing_ids(promoted["promoted_ids"]), set(promoted["promoted_ids"]))

    async def test_scratch_promotion_skips_deleted_source(self):
        scratch = await self.commit(None, is_scratch=True)
        self.assertEqual(scratch["status"], "ok")
        promoted = await promote_session(
            store=self.store,
            config=self.config,
            embed_provider=FakeEmbed(after_read=self.forget_current),
            chroma=self.vectors,
            user_id="user",
            session_id="session",
        )
        self.assertEqual(promoted["status"], "ok")
        self.assertEqual(promoted["count"], 1)
        self.assertEqual(promoted["indexed"], 0)
        self.assertEqual(len(self.deleted), 1)
        self.assertEqual(self.vectors.count(), 0)
        self.assertIn("indexed=0", self.audits()[-1]["summary"])

    async def test_no_vector_commit_inside_existing_transaction(self):
        with self.store.transaction():
            result = await self.commit(None)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["indexed"])
        self.assertIsNotNone(self.store.get_by_id(result["memory_id"]))
        self.assertEqual(self.audits()[-1]["action"], "commit_memory")

    async def test_missing_insert_row_is_refused(self):
        self.store.insert_memory = lambda **kwargs: None
        with self.assertRaises(ToolError) as caught:
            await self.commit(None)
        self.assert_stale_error(caught.exception)


if __name__ == "__main__":
    unittest.main()
