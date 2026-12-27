"""Backend contract on a real loopback HTTP stub (docs/BACKENDS.md).

Embeddings speak the OpenAI format at ``<base_url>/embeddings``; reranking speaks
the Cohere format that llama-server and Lemonade both serve. The stub is strict
about what it accepts, so a change in what we send fails here before it fails
against a real server. Ollama has no reranking route: the reranker reports
that in the trace instead of pretending it ranked.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from unittest.mock import patch

EMBED_MODEL = "Qwen3-Embedding-0.6B-GGUF"
RERANK_MODEL = "bge-reranker-v2-m3-GGUF"
DIM = 8


class _Backend(BaseHTTPRequestHandler):
    """OpenAI /v1/embeddings plus, unless ``reranking`` is None, a Cohere rerank route."""

    reranking: str | None = "/reranking"
    requests: list = []

    def log_message(self, *_args):
        pass

    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, body))
        if self.path == "/v1/embeddings":
            texts = body.get("input")
            if body.get("model") != EMBED_MODEL or not isinstance(texts, list) \
                    or not all(isinstance(t, str) for t in texts):
                return self._send(400, {"error": {"message": "bad embeddings request"}})
            data = [{"object": "embedding", "index": i,
                     "embedding": [float(i + 1)] + [0.0] * (DIM - 1)}
                    for i in range(len(texts))]
            # Out of order on purpose: the client has to sort by index.
            return self._send(200, {"object": "list", "model": EMBED_MODEL,
                                    "data": list(reversed(data)),
                                    "usage": {"prompt_tokens": 1, "total_tokens": 1}})
        if self.reranking and self.path == self.reranking:
            docs = body.get("documents")
            if body.get("model") != RERANK_MODEL or not isinstance(body.get("query"), str) \
                    or not isinstance(docs, list) or not all(isinstance(d, str) for d in docs) \
                    or "top_n" in body:
                return self._send(400, {"error": {"message": "bad rerank request"}})
            # Higher logit for a later document, so the head visibly moves.
            results = [{"index": i, "relevance_score": float(i) - 3.0} for i in range(len(docs))]
            return self._send(200, {"model": RERANK_MODEL,
                                    "results": sorted(results, key=lambda r: -r["relevance_score"]),
                                    "usage": {"total_tokens": 1}})
        return self._send(404, {"error": {"message": "not found"}})


class _Server:
    def __init__(self, reranking: str | None):
        handler = type("Handler", (_Backend,), {"reranking": reranking, "requests": []})
        self.handler = handler
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_a):
        self.httpd.shutdown()
        self.httpd.server_close()


def _chunks(n: int) -> list[dict]:
    return [{"chunk_id": f"c{i}", "text": f"фрагмент номер {i}", "score": 0.5} for i in range(n)]


class EmbeddingsContractTests(unittest.TestCase):
    def test_openai_embeddings_round_trip(self):
        from embedder import client

        with _Server(reranking=None) as server:
            cfg = {"embedder": {"base_url": server.base + "/v1", "model": EMBED_MODEL,
                                "require_model_report": True}}
            with (patch.object(client, "load_config", return_value=cfg),
                  patch.dict(os.environ, {"FLYING_RAG_EMBED_URL": ""})):
                provider = client.LemonadeEmbeddingProvider()
                vectors = provider.embed_batch(["первый", "второй", "третий"])

        self.assertEqual(provider.url, server.base + "/v1/embeddings")
        self.assertEqual([v[0] for v in vectors], [1.0, 2.0, 3.0])
        self.assertEqual(len(vectors[0]), DIM)
        self.assertEqual(provider.contract_state()["status"], "ok")
        path, body = server.handler.requests[0]
        self.assertEqual(path, "/v1/embeddings")
        self.assertEqual(body, {"model": EMBED_MODEL, "input": ["первый", "второй", "третий"]})


class RerankingContractTests(unittest.TestCase):
    def _rerank(self, server: _Server, path: str, auto: bool = True):
        import rag_server.reranker as reranker

        cfg = {"retrieval": {"rerank_endpoint": server.base + path,
                             "rerank_model": RERANK_MODEL, "auto_rerank": auto}}
        trace: dict = {}
        with patch("config_loader.load_config", return_value=cfg):
            out = reranker.rerank_chunks("вопрос о дымоудалении", _chunks(6), top_k=3, trace=trace)
        return out, trace

    def test_cohere_reranking_as_served_by_llama_server(self):
        with _Server(reranking="/reranking") as server:
            out, trace = self._rerank(server, "/reranking")

        self.assertEqual(trace["status"], "applied", trace)
        self.assertNotIn("fallback", trace)
        self.assertEqual([c["chunk_id"] for c in out], ["c5", "c4", "c3"])
        path, body = server.handler.requests[0]
        self.assertEqual(path, "/reranking")
        self.assertEqual(set(body), {"model", "query", "documents"})
        self.assertEqual(len(body["documents"]), 6)

    def test_the_same_contract_on_lemonade_path(self):
        with _Server(reranking="/api/v1/reranking") as server:
            out, trace = self._rerank(server, "/api/v1/reranking")

        self.assertEqual(trace["status"], "applied", trace)
        self.assertEqual(out[0]["chunk_id"], "c5")

    def test_ollama_without_reranking_route_is_visible_in_the_trace(self):
        with _Server(reranking=None) as server:
            out, trace = self._rerank(server, "/reranking")

        self.assertEqual(trace["status"], "failed")
        self.assertIn("404", trace["reason"])
        # Retrieval order survives; nothing pretends to have been reranked.
        self.assertEqual([c["chunk_id"] for c in out], ["c0", "c1", "c2"])
        self.assertFalse(trace["head_changed"])

    def test_auto_rerank_off_is_reported_as_disabled(self):
        """The recommended Ollama setting: the trace says why nothing ranked."""
        from rag_server.query_planner import plan_query
        from rag_server.rerank_policy import decide_rerank

        decision = decide_rerank(explicit_rerank=None, auto_enabled=False,
                                 plan=plan_query("вопрос о дымоудалении"),
                                 quality_pool=_chunks(6), top_k=3)
        self.assertFalse(decision.apply)
        self.assertEqual(decision.reason, "auto_disabled")


if __name__ == "__main__":
    unittest.main()
