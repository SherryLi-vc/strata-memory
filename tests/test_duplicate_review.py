import json

import pytest

from strata_memory.pipeline import duplicates
from tests.test_forget_export import env as env
from tests.test_scoped_maintenance import add, expire


def populate(env, *texts):
    cfg, store, _ = env
    ids = []
    with store.transaction(), store._conn() as db:
        for i, text in enumerate(texts):
            mid = add(store, cfg.tenant_id, str(i))
            ids.append(mid)
            db.execute("update memories set fact_claim=? where id=?", (text, mid))
    return ids


def review(env, **options):
    return duplicates.review(env[0], user_id="person", session_id="", **options)


def test_no_merge_on_collision(env, monkeypatch):
    ids = populate(env, "Café", "Café", "Café", "café", "1ms", "1s", "not Café", "A B", "A  B")
    monkeypatch.setattr(duplicates, "_bucket", lambda _: "collision")
    result = review(env)
    assert [p["match"] for p in result["pairs"]] == ["raw_equal", "nfc_equal", "nfc_equal"]
    assert result["model"] is None and not result["truncated"]
    assert "Caf" not in json.dumps(result)
    assert review(env, limit=1)["truncated"]
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)


def test_scope_and_validity(env):
    ids = populate(env, *(["same"] * 12))
    with env[1]._conn() as db:
        for mid, attr in zip(
            ids[2:],
            [
                "tenant_id='other'",
                "user_id='other'",
                "session_id='x'",
                "room='x'",
                "memory_type='x'",
                "is_scratch=1",
                "valid_from='2200-01-01'",
                "superseded_by='b'",
                "valid_to='2020-01-01'",
            ],
            strict=False,
        ):
            db.execute("update memories set " + attr + " where id=?", (mid,))
    expire(env[1], ids[-1])
    (pair,) = review(env)["pairs"]
    assert {pair[side]["id"] for side in ("left", "right")} == set(ids[:2])
    with env[1]._conn() as db:
        db.execute("insert into project_identity values(1,'binding','proj','space','','person')")
    with pytest.raises(ValueError):
        review(env)


def test_only_review_recheck(env, monkeypatch):
    ids = populate(env, "enabled", "not enabled")

    class Encoder:
        def __init__(self, *args, **kwargs):
            pass

        def vectors(self, texts, *, query):
            if change:
                expire(env[1], ids[0])
            return [vector] * len(texts)

    monkeypatch.setattr("strata_memory.embedding.e5.LocalProjectEncoder", Encoder)
    change = False
    for vector in ([float("nan")] * 384, [0.0] * 384, [True] * 384, [0.1] * 20):
        with pytest.raises(ValueError):
            review(env, model_dir="offline", minimum=0.9)
    vector = [0.1] * 384
    (candidate,) = review(env, model_dir="offline", minimum=0.9)["pairs"]
    assert candidate["relation"] == "unknown" and candidate["match"] == "semantic_candidate"
    change = True
    with pytest.raises(ValueError):
        review(env, model_dir="offline", minimum=0.9)


@pytest.mark.parametrize(
    "bad",
    [{"model_dir": "local"}, {"minimum": 0.8}, {"minimum": True, "model_dir": "local"}, {"limit": 0}, {"limit": True}],
)
def test_bad_arguments(env, bad):
    with pytest.raises(ValueError):
        review(env, **bad)


def test_scan_limit(env):
    populate(env, *(["a"] * 257))
    with pytest.raises(ValueError):
        review(env)


def test_public_command(monkeypatch):
    import sys

    from strata_memory import __main__

    monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "duplicates", "--help"])
    with pytest.raises(SystemExit) as done:
        __main__.main()
    assert done.value.code == 0


@pytest.mark.parametrize(
    ("other", "flags"),
    [
        ("Wait 15 minutes", ["unit_change"]),
        ("Never wait 15 seconds", ["negation_change"]),
        ("Do not wait 16 seconds", ["numerical_change", "negation_change"]),
        ("等待15秒", []),
        ("不等待15分钟", ["unit_change", "negation_change"]),
        ("wait 15 seconds", ["case_change"]),
        ("Wait -15 seconds", ["numerical_change"]),
    ],
)
def test_difference_flags(other, flags):
    assert duplicates._flags("Wait 15 seconds", other) == flags
