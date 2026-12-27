import threading

from embedder import batcher


def test_max_throughput_dispatches_four_requests_and_preserves_vector_order(monkeypatch):
    rendezvous = threading.Barrier(4, timeout=5)

    def fake_embeddings(texts):
        if len(texts) == 16:
            rendezvous.wait()
        else:
            assert texts == [str(i) for i in range(64, 71)]
        return [[float(text)] for text in texts]

    monkeypatch.setenv("FLYING_RAG_EMBED_URL", "http://127.0.0.1:18097/v1/embeddings")
    monkeypatch.setenv("FLYING_RAG_EMBED_PARALLEL", "4")
    monkeypatch.setenv("FLYING_RAG_EMBED_BATCH", "8")
    monkeypatch.setattr(batcher, "load_config", lambda: {})
    monkeypatch.setattr(batcher, "get_embeddings", fake_embeddings)
    monkeypatch.setattr("embedder.thermal.ThermalController.get_cooldown", lambda self: 0.0)
    chunks = [batcher.Chunk("doc", f"chunk-{i}", str(i)) for i in range(71)]
    results = batcher.embed_chunks(chunks)
    assert [(item.chunk_id, item.embedding) for item in results] == [
        (f"chunk-{i}", [float(i)]) for i in range(71)
    ]
