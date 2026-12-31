import pytest

from strata_memory.embedder_stamp import expected_backend
from strata_memory.embedding.local import LocalEmbeddingProvider

MODEL = "strata/e5-small-761b726d-v2"


@pytest.mark.asyncio
async def test_offline_only(monkeypatch, tmp_path):
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    monkeypatch.setenv("STRATA_EMBEDDING_HASH_FALLBACK", "1")
    monkeypatch.setenv("STRATA_E5_DIR", str(tmp_path))
    assert expected_backend("local", MODEL) == "e5_onnx_v2"
    provider = LocalEmbeddingProvider(MODEL)
    assert not provider.may_fall_back_to_hash
    with pytest.raises(RuntimeError, match="E5_UNAVAILABLE"):
        await provider.prepare_backend()
    with pytest.raises(RuntimeError, match="E5_UNAVAILABLE"):
        await LocalEmbeddingProvider(MODEL, dimension=256).embed("test")
    monkeypatch.setenv("STRATA_LOCAL_EMBED_BACKEND", "hash")
    assert expected_backend("local", MODEL) == "hashing"
    assert len(await LocalEmbeddingProvider(MODEL).embed_query("test")) == 384


@pytest.mark.asyncio
async def test_query_document_roles(monkeypatch, tmp_path):
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    monkeypatch.setenv("STRATA_E5_DIR", str(tmp_path))
    calls = []

    class Encoder:
        def __init__(self, directory, *, model):
            assert model == MODEL
            assert str(directory) == str(tmp_path)

        def vectors(self, texts, *, query):
            calls.append((texts, query))
            return [[1.0] + [0.0] * 383 for _ in texts]

    monkeypatch.setattr("strata_memory.embedding.e5.LocalProjectEncoder", Encoder)
    provider = LocalEmbeddingProvider(MODEL)
    await provider.embed("a")
    await provider.embed_batch(["b", "c"])
    await provider.embed_query("d")
    assert calls == [(["a"], False), (["b", "c"], False), (["d"], True)]


def test_vector_metric_only_when_requested(tmp_path):
    from strata_memory.storage.sqlite_vectors import SqliteVectorStore

    vectors = SqliteVectorStore(tmp_path)
    vectors.add(["a", "b"], [{}, {}], ["a", "b"], [[0.5, 0.0], [0.7, 0.7]])
    assert vectors.query([1.0, 0.0])[0]["id"] == "a"
    assert vectors.query([1.0, 0.0], adjusted_dot=True)[0]["id"] == "b"


@pytest.mark.asyncio
async def test_old_space_does_not_download(monkeypatch):
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    with pytest.raises(RuntimeError, match="E5_REBUILD_REQUIRED"):
        await LocalEmbeddingProvider("strata/e5-small-761b726d-v1").prepare_backend()


def test_single_incidental_word_cannot_dominate_a_multiterm_semantic_query():
    from strata_memory.pipeline.lexical import lexical_scores

    docs = [("noise", "before deploy"), ("signal", "invoice delivery plan"), ("exact", "error E143")]
    query = "invoice delivery before E143"
    assert lexical_scores(query, docs)["noise"] > 0
    scores = lexical_scores(query, docs, strong_terms_only=True)
    assert scores["noise"] == 0 < scores["signal"]
    assert scores["exact"] > 0
    assert lexical_scores("invoice", docs, strong_terms_only=True)["signal"] > 0


def test_symmetric_profile_never_reuses_v2_stamp(monkeypatch, tmp_path):
    from strata_memory.embedder_stamp import current_identity, incompatibility, write_stamp
    from strata_memory.embedding.e5 import LocalProjectEncoder

    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    v3 = "strata/e5-small-761b726d-v3"
    assert expected_backend("local", v3) == "e5_onnx_v3"
    write_stamp(tmp_path, current_identity("local", MODEL, 384))
    assert incompatibility(tmp_path, current_identity("local", v3, 384), vector_count=1) == "EMBEDDER_MISMATCH"
    with pytest.raises(ValueError, match="INVALID_LOCAL_MODEL"):
        LocalProjectEncoder(tmp_path, model="unrecognized")


def test_request_local_scores():
    import threading

    from strata_memory.embedding.e5 import SYMMETRIC, LocalProjectEncoder

    encoder = object.__new__(LocalProjectEncoder)
    encoder.model = SYMMETRIC
    encoder._lock = threading.Lock()
    encoder._prefix = "query: "
    encoder._chunk = 1
    calls = []

    class Vector:
        def __matmul__(self, other):
            return self

        def clip(self, low, high):
            return 0.7

    def encode(texts):
        calls.append(texts)
        if "query: error" in texts:
            raise ValueError
        return [Vector() for _ in texts]

    encoder._encode = encode
    encoder._passage = lambda text, vector: vector
    docs = [("a", "Save"), ("b", "save"), ("c", "Save")]
    with encoder._lock:
        assert encoder.scores("q", docs) is None
    with pytest.raises(ValueError):
        encoder.scores("q", docs + [("d", "error")])
    calls.clear()
    for _ in range(2):
        assert encoder.scores("q", docs) == (("a", 0.7), ("b", 0.7), ("c", 0.7))
    assert calls == [["query: q"], ["query: Save"], ["query: save"]] * 2
    encoder.model = MODEL
    encoder._chunk = 8
    encoder._prefix = "passage: "
    encoder.scores("q", docs)
    assert calls[-1] == ["passage: Save", "passage: save", "passage: Save"]
