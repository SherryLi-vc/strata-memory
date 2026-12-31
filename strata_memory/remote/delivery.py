"""One private read result per stateless request, never a client-supplied grant."""

import hashlib
import json
import time

from ..governance.remote_recall import scope_of
from ..storage import episode_dependencies, project_state
from ..storage.truth_store import _utcnow


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).digest()


class ReadDelivery:
    def __init__(self, operation, rpc_id):
        self.operation = operation
        self.rpc_id = rpc_id
        self.store = self.projection = None
        self.used = False

    def capture(self, binding, store, result, *, candidates=None):
        # Called within the exact read transaction, before facade projection.
        if self.store is not None:
            raise ValueError
        self.store = store
        self.scope = scope_of(binding)
        if self.operation == "get":
            ids = [result.get(key) for key in ("memory_id", "supersedes_id", "superseded_by")]
        else:
            ids = [hit["id"] for hit in result["hits"]]
        self.ids = tuple(mid for mid in ids if mid is not None)
        self.candidates = candidates
        self.signature = self._snapshot(binding)

    def _snapshot(self, binding):
        if scope_of(binding) != self.scope:
            raise ValueError
        project_state.verify_identity(self.store, binding)
        if self.candidates is not None:
            # Even unreturned candidates can affect semantic ranking or fallback.
            from ..application.local_semantic import _fts_digest, _snapshot
            from ..pipeline.recall import _project_fts

            scan, query, limit, expected = self.candidates
            matches = _project_fts(self.store, self.scope[3], self.scope[4], query, limit)
            if _fts_digest(matches) != expected or _snapshot(self.store, self.scope)[1] != scan:
                raise ValueError
        rows = []
        for mid in self.ids:
            row = self.store.get_by_id(mid)
            if (
                not row
                or not episode_dependencies.available(self.store, row)
                or row["tenant_id"] != binding["tenant_id"]
                or row["user_id"] != binding["user_id"]
                or project_state.tombstone(self.store, mid, binding)
                or row["status"] not in ("active", "archived")
                or (self.operation == "recall" and (row["status"] != "active" or row["valid_to"] is not None))
                or (row["expires_at"] is not None and row["expires_at"] <= _utcnow())
            ):
                raise ValueError
            # A concurrent authorized read touches these bookkeeping fields.
            for key in ("last_accessed", "usage_count", "updated_at"):
                row.pop(key, None)
            rows.append((row, project_state.annotations(self.store, mid)))
        return _digest(rows)

    def bind(self, result):
        if self.projection is not None:
            raise ValueError
        self.error = result.isError
        self.projection = _digest(result.model_dump(mode="json", by_alias=True, exclude_none=True))

    def _recheck(self, registry, token):
        """Reauthorize the exact captured rows while holding both locks."""
        deadline = time.monotonic() + 0.5
        with registry._conn() as conn:
            conn.execute("PRAGMA busy_timeout=500")
            conn.execute("BEGIN IMMEDIATE")
            with self.store.transaction(lock_deadline=deadline):
                binding = registry._credential(conn, token)
                operations = set(json.loads(binding["allowed_ops"])) & set(json.loads(binding["credential_ops"]))
                if self.operation not in operations:
                    raise PermissionError
                if self._snapshot(binding) != self.signature:
                    raise ValueError
                if self.candidates is not None:
                    # An FTS-only winner can move into the vector scan on touch.
                    # Do this only after the last comparison, under the same locks.
                    for mid in self.ids:
                        self.store.touch(mid)
                # Authorization point under both locks. Never wait for transport here.
                registry._credential(conn, token)

    def release(self, registry, token, envelope):
        if self.used:
            raise ValueError
        self.used = True
        if (
            set(envelope) != {"jsonrpc", "id", "result"}
            or envelope["jsonrpc"] != "2.0"
            or type(envelope["id"]) is not type(self.rpc_id)
            or envelope["id"] != self.rpc_id
            or _digest(envelope["result"]) != self.projection
        ):
            raise ValueError
        # Constant contract errors do not carry private read results.
        if self.error:
            return
        self._recheck(registry, token)

    def release_local(self, registry, token):
        """Consume one direct lexical capture; HTTP still requires its bound envelope."""
        if self.used or self.store is None or self.projection is not None or self.candidates is not None:
            raise ValueError
        self.used = True
        self._recheck(registry, token)
