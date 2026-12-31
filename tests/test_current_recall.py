import pytest

from tests.test_tenant_privacy import _HashEmbed, _recall, _setup


@pytest.mark.parametrize(
    "field,value",
    [
        ("expires_at", "2000-01-01T00:00:00+00:00"),
        ("valid_to", "2000-01-01T00:00:00+00:00"),
        ("valid_from", "2100-01-01T00:00:00+00:00"),
        ("expires_at", "invalid"),
    ],
)
def test_stale_index(field, value, tmp_path):
    cfg, store, index, ids = _setup(tmp_path)
    with store._conn() as db:
        db.execute(f"UPDATE memories SET {field}=? WHERE id=?", (value, ids[""]))
    result = _recall(cfg, store, index, "")
    assert not result["hits"] and ids[""] not in str(result)
    assert result["fusion"]["vector_hits"] == result["fusion"]["fts_hits"] == 0
    assert store.get_by_id(ids[""])["usage_count"] == 0


def test_retired_while_embedding(tmp_path, monkeypatch):
    cfg, store, index, ids = _setup(tmp_path)

    async def change(self, text):
        with store._conn() as db:
            db.execute("UPDATE memories SET status='archived' WHERE id=?", (ids[""],))
        return [0.1, 0.2, 0.3, 0.4]

    monkeypatch.setattr(_HashEmbed, "embed", change)
    out = _recall(cfg, store, index, "")
    assert ids[""] not in str(out) and not out["hits"]


def test_no_other_scope_diagnostics(tmp_path, monkeypatch):
    cfg, store, index, ids = _setup(tmp_path)
    monkeypatch.setattr(
        index, "query", lambda **kwargs: [{"id": mid, "distance": 0.0} for mid in [*ids.values(), "no-row"]]
    )
    out = _recall(cfg, store, index, "")
    assert [x["id"] for x in out["hits"]] == [ids[""]]
    assert ids["t1"] not in str(out) and ids["t2"] not in str(out)
    assert out["fusion"]["vector_hits"] == 1


@pytest.mark.parametrize("bad", [{}, {"distance": None}, {"distance": False}, {"distance": ""}, {"distance": "0"}])
def test_absent_distance_is_not_perfect(tmp_path, monkeypatch, bad):
    cfg, store, index, ids = _setup(tmp_path)
    monkeypatch.setattr(index, "query", lambda **kw: [{"id": ids[""], **bad}])
    out = _recall(cfg, store, index, "", "unrelated nebula")
    assert not out["hits"] and store.get_by_id(ids[""])["usage_count"] == 0


def test_duplicate_does_not_override(tmp_path, monkeypatch):
    cfg, store, index, ids = _setup(tmp_path)
    monkeypatch.setattr(index, "query", lambda **kw: [{"id": ids[""], "distance": d} for d in [1.0, 0.0]])
    out = _recall(cfg, store, index, "", "unrelated nebula")
    assert not out["hits"] and out["fusion"]["vector_hits"] == 0


@pytest.mark.parametrize("channel", ["fts", "vector"])
def test_partial_channel_cannot_enlarge_pool(channel, tmp_path, monkeypatch):
    cfg, store, index, ids = _setup(tmp_path)
    mid = ids[""]
    monkeypatch.setattr(store, "list_active", lambda **kwargs: [])

    def broken(*args, **kwargs):
        yield store.get_by_id(mid) if channel == "fts" else {"id": mid, "distance": 0.0}
        raise OSError("discard this batch")

    monkeypatch.setattr(store, "fts_search", broken if channel == "fts" else lambda *args, **kw: [])
    monkeypatch.setattr(index, "query", broken if channel == "vector" else lambda **kw: [])
    out = _recall(cfg, store, index, "")
    assert mid not in str(out) and store.get_by_id(mid)["usage_count"] == 0


def test_tombstone_wins_over_stale_copy(tmp_path):
    cfg, store, index, ids = _setup(tmp_path)
    with store._conn() as db:
        db.execute(
            "INSERT INTO memory_tombstones VALUES(?,?,?,?,?)", (ids[""], "", "", "user_a", "2026-01-01T00:00:00Z")
        )
    out = _recall(cfg, store, index, "")
    assert ids[""] not in str(out) and not out["hits"]


def test_private_scratch_cannot_return_by_vector(tmp_path):
    cfg, store, index, ids = _setup(tmp_path)
    with store._conn() as db:
        db.execute("UPDATE memories SET is_scratch=1,session_id='different' WHERE id=?", (ids[""],))
    out = _recall(cfg, store, index, "")
    assert ids[""] not in str(out) and not out["hits"]
    assert out["fusion"]["vector_hits"] == 0
