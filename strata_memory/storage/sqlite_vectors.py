"""SQLite-backed rebuildable L2 vector companion index."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
from pathlib import Path
from typing import Any


def _doc_id(wing: str, room: str, date_str: str) -> str:
    """Stable document ID from path components."""
    raw = f"{wing}/{room}/{date_str}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class SqliteVectorStore:
    """Persistent vectors stored as float32 blobs and searched in-process."""

    def __init__(self, persist_dir: Path):
        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.persist_dir / "vectors.sqlite3"
        self._db = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS vectors (id TEXT PRIMARY KEY, document TEXT NOT NULL, "
            "metadata TEXT NOT NULL, embedding BLOB NOT NULL, dimension INTEGER NOT NULL)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS vectors_tenant ON vectors(json_extract(metadata, '$.tenant_id'))")
        self._db.commit()

    def add(self, documents: list[str], metadatas: list[dict], ids: list[str], embeddings: list[list[float]]) -> None:
        if not (len(documents) == len(metadatas) == len(ids) == len(embeddings)):
            raise ValueError("documents, metadatas, ids, and embeddings must have equal lengths")
        rows = []
        for document, metadata, doc_id, embedding in zip(documents, metadatas, ids, embeddings):
            vector = tuple(float(value) for value in embedding)
            blob = struct.pack(f"{len(vector)}f", *vector)
            rows.append((doc_id, document, json.dumps(metadata, separators=(",", ":")), blob, len(vector)))
        with self._db:
            self._db.executemany(
                "INSERT INTO vectors(id, document, metadata, embedding, dimension) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET document=excluded.document, metadata=excluded.metadata, "
                "embedding=excluded.embedding, dimension=excluded.dimension",
                rows,
            )

    def query(
        self, query_embedding: list[float], top_k: int = 10, where: dict | None = None, *, adjusted_dot=False
    ) -> list[dict]:
        if top_k <= 0:
            return []
        query = tuple(float(value) for value in query_embedding)
        qnorm = math.sqrt(sum(value * value for value in query))
        if not qnorm:
            return []
        results = []
        for doc_id, document, metadata_json, blob, dimension in self._db.execute(
            "SELECT id, document, metadata, embedding, dimension FROM vectors"
        ):
            metadata = json.loads(metadata_json)
            if not _matches(metadata, where):
                continue
            if dimension != len(query):
                continue
            vector = struct.unpack(f"{dimension}f", blob)
            vnorm = math.sqrt(sum(value * value for value in vector))
            # Missing features have undefined cosine. An orthogonal nonzero
            # vector still has a real zero similarity and belongs in the pool.
            if not adjusted_dot and not vnorm:
                continue
            denom = 1.0 if adjusted_dot else qnorm * vnorm
            cosine = sum(left * right for left, right in zip(query, vector)) / denom if denom else 0.0
            distance = 1.0 - cosine
            results.append({"id": doc_id, "document": document, "metadata": metadata, "distance": distance})
        results.sort(key=lambda item: (item["distance"], item["id"]))
        return results[:top_k]

    def _ids_where(self, where: dict | None) -> list[str]:
        rows = self._db.execute("SELECT id, metadata FROM vectors")
        return [row[0] for row in rows if _matches(json.loads(row[1]), where)]

    def delete_by_wing(self, wing: str) -> int:
        return self.delete_where({"wing": wing})

    def delete_by_ids(self, ids: list[str]) -> None:
        if ids:
            with self._db:
                self._db.executemany("DELETE FROM vectors WHERE id = ?", ((item,) for item in ids))

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])

    def count_where(self, where: dict) -> int:
        return len(self._ids_where(where))

    def delete_where(self, where: dict) -> int:
        # None, {}, and non-dicts are not legacy "match all" deletes.
        if not isinstance(where, dict) or not where:
            return 0
        ids = self._ids_where(where)
        self.delete_by_ids(ids)
        return len(ids)

    def existing_ids(self, ids: list[str], batch: int = 500) -> set[str]:
        found: set[str] = set()
        for start in range(0, len(ids), batch):
            chunk = ids[start : start + batch]
            if chunk:
                marks = ",".join("?" for _ in chunk)
                found.update(row[0] for row in self._db.execute(f"SELECT id FROM vectors WHERE id IN ({marks})", chunk))
        return found

    def reset(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM vectors")

    def close(self) -> None:
        self._db.close()


# Clause dict depth counts the root as level 1. Visit budget counts every
# entry, including repeated aliases, so shared nodes cannot expand without bound.
_MAX_CLAUSE_DEPTH = 32
_MAX_CLAUSE_NODES = 512


def _matches(metadata: dict[str, Any], where: dict | None) -> bool:
    """Metadata filter. None and {} match everything; bad clauses match nothing."""
    if where is None or where == {}:
        return True
    try:
        return _clause_matches(metadata, where, 1, [0])
    except Exception:
        return False


def _clause_matches(metadata: Any, clause: Any, depth: int, visits: list) -> bool:
    if not isinstance(metadata, dict) or not isinstance(clause, dict):
        return False
    if depth > _MAX_CLAUSE_DEPTH:
        return False
    visits[0] += 1
    if visits[0] > _MAX_CLAUSE_NODES:
        return False
    if not clause:
        return False

    nested = None
    has_and = False
    for key, expected in clause.items():
        if not isinstance(key, str) or key[:1] == "$":
            if key != "$and" or has_and:
                return False
            has_and = True
            nested = expected
            continue
        if key not in metadata or metadata[key] != expected:
            return False

    if not has_and:
        return True
    if not isinstance(nested, list) or not nested:
        return False
    for child in nested:
        if not _clause_matches(metadata, child, depth + 1, visits):
            return False
    return True
