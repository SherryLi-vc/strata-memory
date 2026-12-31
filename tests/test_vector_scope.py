"""Scope filters for SqliteVectorStore: siblings, tenants, and fail-closed clauses."""

import sqlite3
import unittest

from strata_memory.storage.sqlite_vectors import SqliteVectorStore


def _store():
    store = SqliteVectorStore.__new__(SqliteVectorStore)
    store._db = sqlite3.connect(":memory:")
    store._db.execute(
        "CREATE TABLE IF NOT EXISTS vectors ("
        "id TEXT PRIMARY KEY, document TEXT NOT NULL, "
        "metadata TEXT NOT NULL, embedding BLOB NOT NULL, dimension INTEGER NOT NULL)"
    )
    store._db.execute("CREATE INDEX IF NOT EXISTS vectors_tenant ON vectors(json_extract(metadata, '$.tenant_id'))")
    store._db.commit()
    return store


def _add(store, rows, embedding=None):
    documents = []
    metadatas = []
    ids = []
    embeddings = []
    for doc_id, metadata in rows:
        documents.append("doc " + doc_id)
        metadatas.append(metadata)
        ids.append(doc_id)
        embeddings.append([1.0, 0.0] if embedding is None else embedding)
    store.add(documents, metadatas, ids, embeddings)


def _ids(store, where=None, top_k=20):
    hits = store.query([1.0, 0.0], top_k=top_k, where=where)
    return [hit["id"] for hit in hits]


def _chain(depth):
    node = {"k": "v"}
    for _ in range(depth - 1):
        node = {"$and": [node]}
    return node


def _aliased(levels):
    node = {"flag": True}
    for _ in range(levels):
        node = {"$and": [node, node]}
    return node


class VectorScopeTests(unittest.TestCase):
    def setUp(self):
        self.store = _store()
        _add(
            self.store,
            [
                (
                    "acme-north",
                    {"tenant_id": "acme", "wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"},
                ),
                (
                    "other-north",
                    {"tenant_id": "other", "wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"},
                ),
                (
                    "acme-south",
                    {"tenant_id": "acme", "wing": "south", "room": "lab", "n": 2, "flag": False, "note": "ab"},
                ),
                (
                    "blank-tenant",
                    {"tenant_id": "", "wing": "north", "room": "lab", "n": 0, "flag": True, "note": "a b"},
                ),
                (
                    "space-tenant",
                    {"tenant_id": " ", "wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"},
                ),
                (
                    "padded-tenant",
                    {"tenant_id": "acme ", "wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"},
                ),
                ("missing-tenant", {"wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"}),
                (
                    "null-tenant",
                    {"tenant_id": None, "wing": "north", "room": "lab", "n": 1, "flag": True, "note": "a b"},
                ),
                ("nested-meta", {"tenant_id": "acme", "wing": "north", "cfg": {"mode": "x"}, "tags": ["a", "b"]}),
            ],
        )

    def test_flat_equality_and_scalars(self):
        self.assertEqual(_ids(self.store, {"wing": "south"}), ["acme-south"])
        self.assertEqual(_ids(self.store, {"n": 2}), ["acme-south"])
        self.assertEqual(_ids(self.store, {"n": 0}), ["blank-tenant"])
        self.assertEqual(_ids(self.store, {"flag": False}), ["acme-south"])
        self.assertEqual(_ids(self.store, {"flag": True, "tenant_id": "other"}), ["other-north"])
        self.assertEqual(_ids(self.store, {"cfg": {"mode": "x"}}), ["nested-meta"])
        self.assertEqual(_ids(self.store, {"tags": ["a", "b"]}), ["nested-meta"])
        self.assertEqual(_ids(self.store, {"tags": ["b", "a"]}), [])
        self.assertEqual(self.store.count_where({"wing": "south"}), 1)
        self.assertEqual(self.store.count_where({"tenant_id": "acme", "wing": "north"}), 2)

    def test_missing_key_does_not_match_none_and_strings_are_exact(self):
        self.assertEqual(_ids(self.store, {"tenant_id": None}), ["null-tenant"])
        self.assertEqual(_ids(self.store, {"tenant_id": ""}), ["blank-tenant"])
        self.assertEqual(_ids(self.store, {"tenant_id": " "}), ["space-tenant"])
        self.assertEqual(
            _ids(self.store, {"tenant_id": "acme"}),
            ["acme-north", "acme-south", "nested-meta"],
        )
        self.assertEqual(_ids(self.store, {"tenant_id": "acme "}), ["padded-tenant"])
        self.assertEqual(_ids(self.store, {"note": "a b", "tenant_id": ""}), ["blank-tenant"])
        self.assertEqual(_ids(self.store, {"note": "a b "}), [])
        self.assertEqual(_ids(self.store, {"absent": None}), [])
        self.assertEqual(self.store.count_where({"tenant_id": ""}), 1)
        self.assertEqual(self.store.count_where({"absent": None}), 0)

    def test_and_siblings_and_nested_clauses_all_hold(self):
        sibling = {"tenant_id": "acme", "$and": [{"wing": "north"}, {"room": "lab"}]}
        self.assertEqual(_ids(self.store, sibling), ["acme-north"])
        self.assertNotIn("other-north", _ids(self.store, sibling))
        self.assertNotIn("nested-meta", _ids(self.store, sibling))

        nested = {
            "tenant_id": "",
            "$and": [
                {"wing": "north", "note": "a b"},
                {"$and": [{"room": "lab"}, {"flag": True}]},
            ],
        }
        self.assertEqual(_ids(self.store, nested), ["blank-tenant"])

        only_and = {"$and": [{"tenant_id": "other"}, {"wing": "north"}]}
        self.assertEqual(_ids(self.store, only_and), ["other-north"])
        self.assertEqual(self.store.count_where(sibling), 1)

        repeated = {"flag": True}
        self.assertEqual(
            _ids(self.store, {"tenant_id": "other", "$and": [repeated, repeated]}),
            ["other-north"],
        )

    def test_unfiltered_query_and_count_keep_legacy_behavior(self):
        self.assertEqual(self.store.count_where({}), self.store.count())
        self.assertEqual(len(_ids(self.store, None)), self.store.count())
        self.assertEqual(len(_ids(self.store, {})), self.store.count())
        self.assertIn("missing-tenant", _ids(self.store, None))
        self.assertIn("blank-tenant", _ids(self.store, {}))

    def test_delete_where_selective_and_refuses_empty(self):
        self.assertEqual(self.store.delete_where(None), 0)
        self.assertEqual(self.store.delete_where({}), 0)
        self.assertEqual(self.store.count(), 9)

        removed = self.store.delete_where({"tenant_id": "other", "$and": [{"wing": "north"}]})
        self.assertEqual(removed, 1)
        self.assertEqual(self.store.count_where({"tenant_id": "other"}), 0)
        self.assertEqual(self.store.count_where({"tenant_id": "acme"}), 3)
        self.assertEqual(self.store.count(), 8)

    def test_malformed_matches_nothing_and_deletes_nothing(self):
        before = self.store.count()
        malformed = [
            {"$or": [{"wing": "north"}]},
            {"$eq": "acme"},
            {"$AND": [{"wing": "north"}]},
            {"$and": []},
            {"$and": {}},
            {"$and": "wing"},
            {"$and": [None]},
            {"$and": ["wing"]},
            {"$and": [123]},
            {"$and": [{}]},
            {"$and": [{"wing": "north"}, {}]},
            {"$and": [{"$and": [{}]}]},
            {"tenant_id": "acme", "$and": []},
            {"tenant_id": "acme", "$or": [{"wing": "north"}]},
            {"wing": "north", "$nin": ["south"]},
            {"$and": [{"$or": [{"wing": "north"}]}]},
            [],
            "tenant_id",
            1,
            {"$and": [{"wing": "north"}, []]},
            {"tenant_id": "acme", "$and": [()]},
        ]
        for where in malformed:
            with self.subTest(where=where):
                self.assertEqual(_ids(self.store, where), [])
                self.assertEqual(self.store.count_where(where), 0)
                self.assertEqual(self.store.delete_where(where), 0)
                self.assertEqual(self.store.count(), before)

    def test_depth_boundary_and_cycles_fail_closed(self):
        _add(self.store, [("deep", {"k": "v", "tenant_id": "acme"})])
        self.assertEqual(_ids(self.store, _chain(32)), ["deep"])
        self.assertEqual(self.store.count_where(_chain(32)), 1)
        self.assertEqual(_ids(self.store, _chain(33)), [])
        self.assertEqual(self.store.count_where(_chain(33)), 0)
        self.assertEqual(self.store.delete_where(_chain(33)), 0)

        cycle = {"tenant_id": "acme"}
        cycle["$and"] = [cycle]
        self.assertEqual(_ids(self.store, cycle), [])
        self.assertEqual(self.store.delete_where(cycle), 0)

        left = {"wing": "north"}
        right = {"room": "lab"}
        left["$and"] = [right]
        right["$and"] = [left]
        self.assertEqual(_ids(self.store, left), [])
        self.assertEqual(self.store.count(), 10)

    def test_visit_budget_counts_repeated_aliases(self):
        _add(self.store, [("flagged", {"flag": True})])
        within = _aliased(8)  # 511 dict visits, depth 9
        over = _aliased(9)  # would expand past 512
        self.assertIn("flagged", _ids(self.store, within))
        self.assertEqual(_ids(self.store, over), [])
        self.assertEqual(self.store.count_where(over), 0)
        self.assertEqual(self.store.delete_where(over), 0)

        flat_ok = {"$and": [{"flag": True} for _ in range(511)]}
        flat_over = {"$and": [{"flag": True} for _ in range(512)]}
        self.assertIn("flagged", _ids(self.store, flat_ok))
        self.assertEqual(_ids(self.store, flat_over), [])
        self.assertEqual(self.store.count(), 10)

    def test_distance_order_unchanged_for_unfiltered_query(self):
        store = _store()
        store.add(
            ["near", "far"],
            [{"tenant_id": "acme"}, {"tenant_id": "acme"}],
            ["near", "far"],
            [[1.0, 0.0], [0.0, 1.0]],
        )
        hits = store.query([1.0, 0.0], top_k=2, where={"tenant_id": "acme"})
        self.assertEqual([hit["id"] for hit in hits], ["near", "far"])
        self.assertLess(hits[0]["distance"], hits[1]["distance"])
        self.assertEqual(len(store.query([1.0, 0.0], top_k=1, where=None)), 1)


if __name__ == "__main__":
    unittest.main()
