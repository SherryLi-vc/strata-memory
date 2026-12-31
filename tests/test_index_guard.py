import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager

from strata_memory.storage.index_guard import SourceChanged, current_rows

FUTURE = "2099-01-01T00:00:00+00:00"
PAST = "2001-01-01T00:00:00+00:00"
COLUMNS = (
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
    "usage_count",
    "touch_count",
    "last_touched_at",
)


def make_snap(row_id="m1", **overrides):
    row = {
        "id": row_id,
        "tenant_id": "",
        "user_id": "u1",
        "content_hash": "hash-1",
        "fact_claim": "fact",
        "created_at": "2024-01-01T00:00:00+00:00",
        "memory_type": "semantic",
        "session_id": "s1",
        "room": "r1",
        "layer": "long",
        "provenance": "chat",
        "status": "active",
        "valid_to": None,
        "expires_at": None,
        "is_negative_schema": 0,
        "is_scratch": 0,
        "usage_count": 1,
        "touch_count": 1,
        "last_touched_at": "old",
    }
    row.update(overrides)
    return row


class Store:
    def __init__(self, path, timeout=5):
        self.path = path
        self.timeout = timeout
        self.enters = 0
        self.commits = 0
        self.rollbacks = 0

    @contextmanager
    def _conn(self):
        self.enters += 1
        conn = sqlite3.connect(self.path, timeout=self.timeout)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
            self.commits += 1
        except Exception:
            conn.rollback()
            self.rollbacks += 1
            raise
        finally:
            conn.close()


class TestIndexGuard(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(prefix="idxg-", suffix=".sqlite")
        os.close(handle)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def _create(self, sql=None):
        conn = sqlite3.connect(self.path)
        conn.execute(
            sql
            or """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                tenant_id TEXT,
                user_id TEXT,
                content_hash TEXT,
                fact_claim TEXT,
                created_at TEXT,
                memory_type TEXT,
                session_id TEXT,
                room TEXT,
                layer TEXT,
                provenance TEXT,
                status TEXT,
                valid_to TEXT,
                expires_at TEXT,
                is_negative_schema INTEGER,
                is_scratch INTEGER,
                usage_count INTEGER,
                touch_count INTEGER,
                last_touched_at TEXT
            )
            """
        )
        conn.commit()
        conn.close()

    def _insert(self, rows):
        conn = sqlite3.connect(self.path)
        marks = ",".join("?" for _ in COLUMNS)
        names = ",".join(COLUMNS)
        for row in rows:
            conn.execute(
                "INSERT INTO memories (%s) VALUES (%s)" % (names, marks),
                [row[name] for name in COLUMNS],
            )
        conn.commit()
        conn.close()

    def _update(self, sql, params=()):
        conn = sqlite3.connect(self.path)
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    def _reject(self, store, rows, visible=None):
        called = []

        def _visible(conn, row):
            called.append(row)
            return True

        with self.assertRaises(SourceChanged) as caught:
            with current_rows(store, rows, visible=visible or _visible):
                self.fail("yielded")
        self.assertEqual(str(caught.exception), "INDEX_SOURCE_CHANGED")
        self.assertEqual(caught.exception.args, ("INDEX_SOURCE_CHANGED",))
        return called

    def test_source_changed_message(self):
        err = SourceChanged()
        self.assertIsInstance(err, ValueError)
        self.assertEqual(str(err), "INDEX_SOURCE_CHANGED")

    def test_empty_tenant_and_ignored_counters(self):
        snap = make_snap(tenant_id="")
        stored = make_snap(tenant_id="", usage_count=9, touch_count=4, last_touched_at="new")
        self._create()
        self._insert([stored])
        store = Store(self.path)
        seen = {}

        def visible(conn, row):
            seen["conn"] = conn
            seen["row"] = row
            self.assertIs(type(row), dict)
            self.assertIsInstance(conn, sqlite3.Connection)
            self.assertEqual(conn.execute("SELECT 1").fetchone()[0], 1)
            return True

        with current_rows(store, [dict(snap)], visible=visible) as value:
            self.assertIsNone(value)
        self.assertEqual(store.enters, 1)
        self.assertEqual(store.commits, 1)
        self.assertEqual(store.rollbacks, 0)
        self.assertEqual(seen["row"]["tenant_id"], "")
        self.assertEqual(seen["row"]["usage_count"], 9)
        self.assertEqual(seen["row"]["touch_count"], 4)
        self.assertEqual(seen["row"]["last_touched_at"], "new")
        self.assertEqual(seen["row"]["fact_claim"], "fact")
        self.assertEqual(snap["usage_count"], 1)

    def test_false_flags_match_zero(self):
        snap = make_snap(is_negative_schema=False, is_scratch=False)
        stored = make_snap()
        self._create()
        self._insert([stored])
        with current_rows(Store(self.path), [snap], visible=lambda conn, row: True):
            pass

    def test_same_id_content_change(self):
        self._create()
        self._insert([make_snap()])
        self._update(
            "UPDATE memories SET content_hash = ?, fact_claim = ? WHERE id = ?",
            ("hash-2", "SENTINEL_FACT", "m1"),
        )
        store = Store(self.path)
        self._reject(store, [make_snap()])
        self.assertEqual(store.enters, 1)
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.rollbacks, 1)
        conn = sqlite3.connect(self.path, timeout=0)
        conn.execute("BEGIN IMMEDIATE")
        claim = conn.execute("SELECT fact_claim FROM memories WHERE id = ?", ("m1",)).fetchone()[0]
        conn.rollback()
        conn.close()
        self.assertEqual(claim, "SENTINEL_FACT")

    def test_empty_tenant_mismatch_and_null(self):
        self._create()
        self._insert([make_snap(tenant_id="")])
        self._update("UPDATE memories SET tenant_id = NULL WHERE id = ?", ("m1",))
        self._reject(Store(self.path), [make_snap(tenant_id="")])
        self._update("UPDATE memories SET tenant_id = ? WHERE id = ?", ("tenant-a", "m1"))
        self._reject(Store(self.path), [make_snap(tenant_id="")])

    def test_each_identity_field_mismatch(self):
        changes = {
            "id": "m2",
            "tenant_id": "tenant-b",
            "user_id": "u2",
            "content_hash": "hash-9",
            "fact_claim": "other-fact",
            "created_at": "2020-05-05T00:00:00+00:00",
            "memory_type": "episodic",
            "session_id": "s9",
            "room": "r9",
            "layer": "short",
            "provenance": "import",
            "status": "deleted",
            "valid_to": FUTURE,
            "expires_at": PAST,
            "is_negative_schema": 1,
            "is_scratch": 1,
        }
        self._create()
        for key, value in changes.items():
            with self.subTest(key=key):
                self._update("DELETE FROM memories")
                self._insert([make_snap()])
                self._update(
                    "UPDATE memories SET %s = ? WHERE id = ?" % key,
                    (value, "m1"),
                )
                caught = self._reject(Store(self.path), [make_snap()])
                self.assertEqual(caught, [])
                self.assertNotIn(str(value), "INDEX_SOURCE_CHANGED")

    def test_expired_and_invalid_rows(self):
        bad = [
            {"expires_at": PAST},
            {"expires_at": "2001-01-01T00:00:00Z"},
            {"expires_at": "2099-01-01T00:00:00"},
            {"expires_at": "nope"},
            {"expires_at": ""},
            {"expires_at": "2099-13-01T00:00:00+00:00"},
            {"status": "deleted"},
            {"status": "Active"},
            {"valid_to": FUTURE},
            {"is_negative_schema": 1},
            {"is_scratch": 1},
            {"is_negative_schema": None},
            {"is_scratch": None},
            {"is_negative_schema": True},
            {"is_scratch": True},
        ]
        self._create()
        for overrides in bad:
            with self.subTest(overrides=overrides):
                snap = make_snap(**overrides)
                self._update("DELETE FROM memories")
                self._insert([snap])
                self._reject(Store(self.path), [snap])

    def test_expiry_year_bounds_with_offset(self):
        self._create()
        expired = make_snap(expires_at="0001-01-01T00:00:00+01:00")
        self._insert([expired])
        self._reject(Store(self.path), [expired])
        far = make_snap(expires_at="9999-12-31T23:00:00-01:00")
        self._update("DELETE FROM memories")
        self._insert([far])
        with current_rows(Store(self.path), [far], visible=lambda conn, row: True):
            pass
        ahead = make_snap(expires_at="9999-06-01T00:00:00+01:00")
        self._update("DELETE FROM memories")
        self._insert([ahead])
        with current_rows(Store(self.path), [ahead], visible=lambda conn, row: True):
            pass

    def test_future_expiry_formats(self):
        good = [None, FUTURE, "2099-06-01T12:30:00Z", "2099-06-01T12:30:00+05:30"]
        self._create()
        for expires_at in good:
            with self.subTest(expires_at=expires_at):
                snap = make_snap(expires_at=expires_at)
                self._update("DELETE FROM memories")
                self._insert([snap])
                with current_rows(Store(self.path), [snap], visible=lambda conn, row: True):
                    pass

    def test_missing_row_or_keys(self):
        self._create()
        self._insert([make_snap()])
        self._update("DELETE FROM memories WHERE id = ?", ("m1",))
        self._reject(Store(self.path), [make_snap()])

        self._insert([make_snap()])
        incomplete = make_snap()
        del incomplete["room"]
        self._reject(Store(self.path), [incomplete])

        handle, thin = tempfile.mkstemp(prefix="idxg-thin-", suffix=".sqlite")
        os.close(handle)
        self.addCleanup(lambda: os.remove(thin))
        conn = sqlite3.connect(thin)
        conn.execute(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                tenant_id TEXT,
                user_id TEXT,
                content_hash TEXT,
                fact_claim TEXT,
                created_at TEXT,
                memory_type TEXT,
                session_id TEXT,
                room TEXT,
                status TEXT,
                valid_to TEXT,
                expires_at TEXT,
                is_negative_schema INTEGER,
                is_scratch INTEGER
            )
            """
        )
        snap = make_snap()
        names = (
            "id",
            "tenant_id",
            "user_id",
            "content_hash",
            "fact_claim",
            "created_at",
            "memory_type",
            "session_id",
            "room",
            "status",
            "valid_to",
            "expires_at",
            "is_negative_schema",
            "is_scratch",
        )
        conn.execute(
            "INSERT INTO memories (%s) VALUES (%s)" % (",".join(names), ",".join("?" for _ in names)),
            [snap[name] for name in names],
        )
        conn.commit()
        conn.close()
        self._reject(Store(thin), [snap])

    def test_preconditions(self):
        self._create()
        store = Store(self.path)
        samples = [
            [],
            None,
            (make_snap(),),
            [make_snap(), make_snap()],
            ["row"],
            [make_snap(row_id="")],
            [make_snap(row_id=1)],
            [make_snap(row_id=None)],
        ]
        for rows in samples:
            with self.subTest(rows=type(rows).__name__):
                self._reject(store, rows)
        many = [make_snap(row_id="id-%d" % i, content_hash="h%d" % i) for i in range(129)]
        self._reject(store, many)
        self.assertEqual(store.commits, 0)

    def test_batch_limit_and_rejection(self):
        snaps = [make_snap(row_id="id-%d" % i, content_hash="h%d" % i, fact_claim="f%d" % i) for i in range(128)]
        self._create()
        self._insert(snaps)
        seen = []

        def visible(conn, row):
            seen.append(row["id"])
            return True

        with current_rows(Store(self.path), [dict(row) for row in snaps], visible=visible):
            pass
        self.assertEqual(seen, [row["id"] for row in snaps])

        self._update(
            "UPDATE memories SET fact_claim = ? WHERE id = ?",
            ("changed", "id-1"),
        )
        seen = []
        entered = []
        with self.assertRaises(SourceChanged) as caught:
            with current_rows(Store(self.path), snaps, visible=visible):
                entered.append(True)
        self.assertEqual(entered, [])
        self.assertEqual(str(caught.exception), "INDEX_SOURCE_CHANGED")
        self.assertNotIn("changed", str(caught.exception))
        self.assertNotIn("id-1", str(caught.exception))

    def test_parameterized_id(self):
        self._create()
        self._insert([make_snap()])
        hostile = make_snap(row_id="m1' OR '1'='1")
        self._reject(Store(self.path), [hostile])
        conn = sqlite3.connect(self.path)
        count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)

    def test_visible_false_or_not_true(self):
        self._create()
        self._insert([make_snap()])
        for result in (False, None, 1, "yes"):
            with self.subTest(result=result):
                self._reject(Store(self.path), [make_snap()], visible=lambda conn, row, result=result: result)

    def test_visible_error_propagates(self):
        self._create()
        self._insert([make_snap()])

        def visible(conn, row):
            raise RuntimeError("vis-down")

        entered = []
        with self.assertRaises(RuntimeError) as caught:
            with current_rows(Store(self.path), [make_snap()], visible=visible):
                entered.append(True)
        self.assertEqual(entered, [])
        self.assertEqual(str(caught.exception), "vis-down")

    def test_database_error_propagates(self):
        store = Store(self.path)
        with self.assertRaises(sqlite3.OperationalError):
            with current_rows(store, [make_snap()], visible=lambda conn, row: True):
                self.fail("yielded")
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.rollbacks, 1)

    def test_locked_database_propagates(self):
        self._create()
        self._insert([make_snap()])
        locker = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                with current_rows(Store(self.path, timeout=0), [make_snap()], visible=lambda conn, row: True):
                    self.fail("yielded")
        finally:
            locker.rollback()
            locker.close()

    def test_nested_transaction_is_not_ended(self):
        self._create()
        self._insert([make_snap()])
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE memories SET touch_count = 4 WHERE id = ?", ("m1",))
        calls = []

        class Proxy:
            def execute(self, sql, params=()):
                calls.append(sql)
                return conn.execute(sql, params)

            def commit(self):
                calls.append("commit")
                return conn.commit()

            def rollback(self):
                calls.append("rollback")
                return conn.rollback()

            @property
            def in_transaction(self):
                return conn.in_transaction

            @property
            def row_factory(self):
                return conn.row_factory

            @row_factory.setter
            def row_factory(self, value):
                conn.row_factory = value

        @contextmanager
        def open_conn():
            yield Proxy()

        class Borrowed:
            def _conn(self):
                return open_conn()

        with self.assertRaises(SourceChanged) as caught:
            with current_rows(Borrowed(), [make_snap()], visible=lambda c, r: True):
                self.fail("yielded")
        self.assertEqual(str(caught.exception), "INDEX_SOURCE_CHANGED")
        self.assertEqual(calls, [])
        self.assertTrue(conn.in_transaction)
        self.assertEqual(conn.execute("SELECT touch_count FROM memories WHERE id = ?", ("m1",)).fetchone()[0], 4)
        other = sqlite3.connect(self.path, timeout=5)
        self.assertEqual(other.execute("SELECT touch_count FROM memories WHERE id = ?", ("m1",)).fetchone()[0], 1)
        other.close()
        conn.rollback()
        self.assertEqual(conn.execute("SELECT touch_count FROM memories WHERE id = ?", ("m1",)).fetchone()[0], 1)
        conn.close()

    def test_body_rollback_and_success_commit(self):
        self._create()
        self._insert([make_snap()])
        seen = {}

        def visible(conn, row):
            seen["conn"] = conn
            return True

        class Boom(Exception):
            pass

        store = Store(self.path)
        with self.assertRaises(Boom) as caught:
            with current_rows(store, [make_snap()], visible=visible):
                seen["conn"].execute(
                    "UPDATE memories SET fact_claim = ? WHERE id = ?",
                    ("mutated", "m1"),
                )
                raise Boom("body")
        self.assertEqual(str(caught.exception), "body")
        self.assertEqual(store.rollbacks, 1)
        self.assertEqual(store.commits, 0)
        conn = sqlite3.connect(self.path)
        self.assertEqual(conn.execute("SELECT fact_claim FROM memories WHERE id = ?", ("m1",)).fetchone()[0], "fact")
        conn.close()

        store = Store(self.path)
        with current_rows(store, [make_snap()], visible=visible):
            seen["conn"].execute("UPDATE memories SET usage_count = 42 WHERE id = ?", ("m1",))
        self.assertEqual(store.commits, 1)
        conn = sqlite3.connect(self.path)
        self.assertEqual(conn.execute("SELECT usage_count FROM memories WHERE id = ?", ("m1",)).fetchone()[0], 42)
        conn.close()
        follower = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        follower.execute("BEGIN IMMEDIATE")
        follower.rollback()
        follower.close()

    def test_concurrent_writer_blocks_until_exit(self):
        self._create()
        self._insert([make_snap()])
        store = Store(self.path)
        holding = threading.Event()
        release = threading.Event()
        attempting = threading.Event()
        finished = threading.Event()
        errors = []

        def hold():
            try:
                with current_rows(store, [make_snap()], visible=lambda conn, row: True):
                    holding.set()
                    if not release.wait(5):
                        errors.append("release timeout")
            except Exception as exc:
                errors.append(exc)
                holding.set()

        def write():
            conn = sqlite3.connect(self.path, timeout=5)
            try:
                attempting.set()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE memories SET usage_count = 7 WHERE id = ?", ("m1",))
                conn.commit()
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()
                finished.set()

        holder = threading.Thread(target=hold)
        writer = threading.Thread(target=write)
        holder.start()
        try:
            self.assertTrue(holding.wait(5))
            self.assertEqual(errors, [])
            writer.start()
            self.assertTrue(attempting.wait(5))
            time.sleep(0.3)
            self.assertFalse(finished.is_set())
            release.set()
            self.assertTrue(finished.wait(5))
        finally:
            release.set()
            holder.join(5)
            if writer.is_alive() or writer.ident:
                writer.join(5)
        self.assertEqual(errors, [])
        self.assertFalse(holder.is_alive())
        self.assertFalse(writer.is_alive())
        conn = sqlite3.connect(self.path)
        self.assertEqual(conn.execute("SELECT usage_count FROM memories WHERE id = ?", ("m1",)).fetchone()[0], 7)
        conn.close()


if __name__ == "__main__":
    unittest.main()
