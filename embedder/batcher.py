from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field

import os
import sys
import time
from embedder.client import get_embeddings
from watcher.night_gpu import MAX_THROUGHPUT_REQUESTS, MAX_THROUGHPUT_REQUEST_SIZE, has_max_throughput_env

BATCH_SIZE = 32
DEFAULT_BATCH_COOLDOWN_SEC = 0.0


@dataclass
class Chunk:
    doc_id: str
    chunk_id: str
    text: str
    metadata: dict = field(default_factory=dict)


@dataclass
class EmbeddingResult:
    chunk_id: str
    embedding: list[float]


@dataclass(frozen=True)
class BatchSettings:
    batch_size: int = BATCH_SIZE
    cooldown_sec: float = DEFAULT_BATCH_COOLDOWN_SEC
    parallel_requests: int = 1


def load_config() -> dict:
    from config_loader import load_config as _load
    return _load()


def get_batch_settings() -> BatchSettings:
    cfg = load_config()
    lemonade_cfg = cfg.get("lemonade", {})
    indexing_cfg = cfg.get("indexing", {})
    batch_size = int(lemonade_cfg.get("batch_size", BATCH_SIZE))
    # The night GPU embedder (watcher.night_gpu) sets its own batch size.
    override = os.environ.get("FLYING_RAG_EMBED_BATCH", "").strip()
    if override.isdigit():
        batch_size = int(override)
    cooldown_sec = float(indexing_cfg.get("batch_cooldown_sec", DEFAULT_BATCH_COOLDOWN_SEC))
    if has_max_throughput_env(os.environ):
        return BatchSettings(batch_size=MAX_THROUGHPUT_REQUEST_SIZE * MAX_THROUGHPUT_REQUESTS,
                             cooldown_sec=max(0.0, cooldown_sec), parallel_requests=MAX_THROUGHPUT_REQUESTS)
    return BatchSettings(batch_size=max(1, batch_size), cooldown_sec=max(0.0, cooldown_sec),
                         parallel_requests=1)


def _embed_batch(texts: list[str], executor: ThreadPoolExecutor | None) -> list[list[float]]:
    if executor is None:
        return get_embeddings(texts)
    size = MAX_THROUGHPUT_REQUEST_SIZE
    requests = [texts[i:i + size] for i in range(0, len(texts), size)]
    embeddings = []
    for request, vectors in zip(requests, executor.map(get_embeddings, requests), strict=True):
        if len(vectors) != len(request):
            raise RuntimeError(f"Embedding server returned {len(vectors)} vectors for {len(request)} texts")
        embeddings.extend(vectors)
    return embeddings


def embed_chunks(chunks: list[Chunk]) -> list[EmbeddingResult]:
    """
    Разбить chunks на батчи по BATCH_SIZE.
    Если батч не удался — бросить исключение, чтобы остановить индексатор.
    """
    from embedder.thermal import ThermalController
    thermal_ctrl = ThermalController()

    results: list[EmbeddingResult] = []
    settings = get_batch_settings()
    batch_size = settings.batch_size
    total = (len(chunks) + batch_size - 1) // batch_size
    pool = ThreadPoolExecutor(max_workers=settings.parallel_requests) if settings.parallel_requests > 1 else nullcontext()
    with pool as executor:
        for i in range(total):
            batch = chunks[i * batch_size:(i + 1) * batch_size]
            print(f"Batch {i+1}/{total}: {len(batch)} chunks", file=sys.stderr)
            embeddings = _embed_batch([c.text for c in batch], executor)
            for chunk, emb in zip(batch, embeddings, strict=True):
                results.append(EmbeddingResult(chunk_id=chunk.chunk_id, embedding=emb))

            cooldown = thermal_ctrl.get_cooldown()
            if cooldown > 0 and i < total - 1:
                time.sleep(cooldown)
    return results


if __name__ == "__main__":
    import inspect
    chunks = [Chunk("abc", f"abc_{i:03d}", f"text {i}") for i in range(70)]
    print(f"Input: {len(chunks)} chunks")
    print(f"Expected batches: {(len(chunks) + BATCH_SIZE - 1) // BATCH_SIZE}")
    sig = inspect.signature(embed_chunks)
    assert "chunks" in sig.parameters
    print("OK embed_chunks signature correct")
    print("embedder/batcher.py ready")
