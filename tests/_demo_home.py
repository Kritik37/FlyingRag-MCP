"""A data folder with a real index, built by the real indexer on fictional files.

The embedding server is the local stub of rag_server/demo.py, so no model and
no network are needed. `ask` starts the stdio server as a client would.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
from http.server import HTTPServer
from pathlib import Path

import yaml
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from rag_server.demo import DOCUMENTS, MODEL, _Embeddings

ROOT = Path(__file__).resolve().parent.parent


class DemoHome:
    def __init__(self, **config):
        self._tmp = tempfile.TemporaryDirectory(prefix="Flying RAG ", ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name).resolve()
        self.folder = self.home / "Демо проект"
        self.folder.mkdir()
        for name, text in DOCUMENTS.items():
            (self.folder / name).write_text(text, encoding="utf-8")
        self._stub = HTTPServer(("127.0.0.1", 0), _Embeddings)
        threading.Thread(target=self._stub.serve_forever, daemon=True).start()
        self.lance = self.home / "data" / "lancedb"
        self.meta = self.home / "data" / "metadata.db"
        self.config = {
            "embedder": {"base_url": f"http://127.0.0.1:{self._stub.server_port}/v1", "model": MODEL,
                         "require_model_report": True, "night_gpu": {"enabled": False}},
            "retrieval": {"auto_rerank": False},
            "rules_extraction": {"enabled": False},
            "storage": {"lancedb_path": "data/lancedb", "metadata_db": "data/metadata.db"},
            "watched_folders": [],
            "indexing": {"batch_cooldown_sec": 0, "thermal_control": {"enabled": False}},
            "mcp": {"server_name": "flying-rag", "tool_set": "reader"},
            **config,
        }
        self.config_path = self.home / "config.yaml"
        self.config_path.write_text(yaml.safe_dump(self.config, allow_unicode=True), encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLYING_RAG_", "PYTHON"))}
        self.env.update(FLYING_RAG_HOME=str(self.home), FLYING_RAG_CONFIG=str(self.config_path),
                        PYTHONUTF8="1", PYTHONPATH=str(ROOT))

    def close(self) -> None:
        self._stub.shutdown()
        self._stub.server_close()
        self._tmp.cleanup()

    def index(self) -> str:
        """Run the indexer over the folder; its log."""
        done = subprocess.run([sys.executable, str(ROOT / "indexer.py"), str(self.folder)],
                              cwd=self.home, env=self.env, timeout=300, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        log = done.stdout + done.stderr
        if done.returncode:
            raise AssertionError(f"indexer exited with {done.returncode}:\n{log[-4000:]}")
        return log

    def ask(self, calls: list[tuple[str, dict]]):
        """(tools/list, one CallToolResult per call, the server's stderr) over stdio."""
        async def run(errlog):
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "main.py")],
                                           cwd=self.home, env=self.env)
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=120) as client:
                    await client.initialize()
                    listed = (await client.list_tools()).tools
                    return listed, [await client.call_tool(name, arguments)
                                    for name, arguments in calls]

        log = self.home / "server.stderr.log"
        with log.open("w", encoding="utf-8") as errlog:
            try:
                listed, answers = asyncio.run(run(errlog))
            except BaseException as exc:
                errlog.flush()
                text = log.read_text(encoding="utf-8", errors="replace")
                raise AssertionError(f"the stdio server did not answer: {exc!r}\n{text[-4000:]}") from exc
        return listed, answers, log.read_text(encoding="utf-8", errors="replace")
