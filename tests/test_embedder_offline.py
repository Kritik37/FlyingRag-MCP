"""A stopped embedding server is named, not reported as an unknown crash.

Found on Acer with a real Ollama (FR-REL-ACER-003 and 004): with the server off
the indexer printed a Python traceback and the search answered "RuntimeError,
check the service log". Neither said what was down or where it was expected.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
import yaml

from embedder.client import _DEFAULT_PROVIDER, LemonadeEmbeddingProvider
from embedder.contract import EmbeddingContractError, EmbeddingServerError

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def _closed_port():
    """A loopback port that is bound but never listens: every connect is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


class _Failing(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(503)
        self.send_header("Content-Length", "0")
        self.end_headers()


@contextlib.contextmanager
def _failing_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Failing)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _embed_error(url: str) -> EmbeddingServerError:
    provider = LemonadeEmbeddingProvider()
    provider.url = url
    try:
        provider.embed_batch(["текст"])
    except EmbeddingServerError as exc:
        return exc
    raise AssertionError("embed_batch did not fail")


class ClientErrorTests(unittest.TestCase):
    def test_a_refused_connection_names_the_address(self):
        with _closed_port() as port:
            error = _embed_error(f"http://127.0.0.1:{port}/v1/embeddings")
        self.assertEqual(error.code, "embedding_server_unavailable")
        self.assertEqual(error.address, f"http://127.0.0.1:{port}")
        self.assertIn("Failed to get embeddings after 3 attempts", str(error))

    def test_an_http_error_keeps_its_status(self):
        with _failing_server() as port:
            error = _embed_error(f"http://127.0.0.1:{port}/v1/embeddings")
        self.assertEqual(error.code, "embedding_server_error")
        self.assertEqual(error.http_status, 503)

    def test_a_timeout_counts_as_unavailable(self):
        with patch("httpx.Client.post", side_effect=httpx.ReadTimeout("timed out")):
            error = _embed_error("http://127.0.0.1:9/v1/embeddings")
        self.assertEqual(error.code, "embedding_server_unavailable")

    def test_the_address_carries_no_credentials_or_query(self):
        error = EmbeddingServerError("http://user:pass@host.test:81/v1/embeddings?key=abc", "down")
        self.assertEqual(error.address, "http://host.test:81")

    def test_an_ipv6_address_keeps_its_brackets(self):
        self.assertEqual(EmbeddingServerError("http://[::1]:8089/v1", "down").address, "http://[::1]:8089")

    def test_it_is_not_a_model_mismatch(self):
        # Callers tell the operator to load another model on a mismatch.
        self.assertFalse(issubclass(EmbeddingServerError, EmbeddingContractError))
        self.assertTrue(issubclass(EmbeddingServerError, RuntimeError))


class SearchAnswerTests(unittest.TestCase):
    def _search(self, port: int, debug: bool = False):
        from rag_server import server, tools
        from storage.metadata_db import init_db

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "metadata.db"
            init_db(meta)
            stderr = io.StringIO()
            with patch.object(tools, "_db_paths", return_value=(Path(tmp) / "lancedb", meta)), \
                    patch.object(tools, "_cfg", return_value={}), \
                    patch.object(_DEFAULT_PROVIDER, "url", f"http://127.0.0.1:{port}/v1/embeddings"), \
                    patch.object(_DEFAULT_PROVIDER, "_dimension", 16), \
                    contextlib.redirect_stderr(stderr):
                params = SimpleNamespace(name="search_documents", arguments={
                    "query": "как прокладывать воздуховоды", "use_cache": False, "debug": debug})
                result = asyncio.run(server.handle_v2_call_tool(None, params))
        return result, json.loads(result.content[0].text), stderr.getvalue()

    def test_the_answer_says_what_is_down_and_where(self):
        with _closed_port() as port:
            result, payload, log = self._search(port)
        self.assertTrue(result.is_error)
        answer = payload[0] if isinstance(payload, list) else payload
        self.assertEqual(answer["error_code"], "embedding_server_unavailable")
        self.assertEqual(answer["status"], "blocked")
        self.assertIn("Сервер эмбеддингов", answer["error"])
        self.assertIn(f"http://127.0.0.1:{port}", answer["error"])
        self.assertIn("embedder.base_url", answer["action"])
        self.assertNotIn("RuntimeError", result.content[0].text)
        self.assertIn("embedding_server_unavailable", log)

    def test_the_debug_shape_carries_the_same_code(self):
        with _closed_port() as port:
            result, payload, _log = self._search(port, debug=True)
        self.assertTrue(result.is_error)
        self.assertEqual(payload["debug"]["error_code"], "embedding_server_unavailable")
        self.assertEqual(payload["results"], [])

    def test_an_http_error_is_not_called_silence(self):
        with _failing_server() as port:
            _result, payload, _log = self._search(port)
        answer = payload[0] if isinstance(payload, list) else payload
        self.assertEqual(answer["error_code"], "embedding_server_error")
        self.assertIn("503", answer["error"])


class IndexerTests(unittest.TestCase):
    def test_the_indexer_names_the_server_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as tmp, _closed_port() as port:
            tmp = Path(tmp)
            (tmp / "corpus").mkdir()
            (tmp / "corpus" / "a.txt").write_text("Расход воздуха 1200 м3/ч", encoding="utf-8")
            cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
            cfg["storage"]["lancedb_path"] = str(tmp / "lancedb")
            cfg["storage"]["metadata_db"] = str(tmp / "metadata.db")
            cfg.setdefault("embedder", {})["base_url"] = f"http://127.0.0.1:{port}/v1"
            cfg["embedder"].pop("url", None)
            config = tmp / "config.yaml"
            config.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
            env = {**os.environ, "FLYING_RAG_CONFIG": str(config), "FLYING_RAG_HOME": str(tmp),
                   "PYTHONIOENCODING": "utf-8"}
            env.pop("FLYING_RAG_EMBED_URL", None)
            run = subprocess.run([sys.executable, "-B", str(ROOT / "indexer.py"), str(tmp / "corpus")],
                                 cwd=ROOT, env=env, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=120)
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode, 1, output)
        self.assertNotIn("Traceback", output)
        self.assertIn("BLOCKED embedding_server_unavailable", output)
        self.assertIn(f"http://127.0.0.1:{port}", output)
        self.assertIn("embedder.base_url", output)


if __name__ == "__main__":
    unittest.main()
