"""Exercise an installed stdio server on two fictional files and a local /v1 stub."""
from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
import yaml

MODEL = "demo:local"
QUESTION = "Где находится насосная павильона Маяк?"
DOCUMENTS = {
    "pavilion.txt": "Павильон Маяк. Насосная павильона Маяк находится в помещении Лазурь на втором этаже.",
    "atrium.txt": "Атриум Ветер. В западной галерее находится выставочная зона и гардероб.",
}


def _vector(text: str) -> list[float]:
    # Token overlap is enough for the demo. These vectors never leave the temporary store.
    values = [0.0] * 1024
    for word in text.casefold().split():
        key = hashlib.sha256(word.encode()).digest()
        values[int.from_bytes(key[:2], "big") % len(values)] += 1
    norm = math.sqrt(sum(x * x for x in values)) or 1
    return [x / norm for x in values]


class _Embeddings(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/embeddings" or body.get("model") != MODEL or not isinstance(body.get("input"), list):
            self.send_error(400)
            return
        data = [{"index": n, "embedding": _vector(text)} for n, text in enumerate(body["input"])]
        raw = json.dumps({"model": MODEL, "data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


async def _search(home: Path, env: dict):
    params = StdioServerParameters(command=sys.executable, args=["-m", "main"], cwd=home, env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=60) as client:
            await client.initialize()
            tools = {x.name for x in (await client.list_tools()).tools}
            if "search_documents" not in tools or "reindex_path" in tools:
                raise RuntimeError("expected the reader tool set")
            result = await client.call_tool("search_documents", {
                "query": QUESTION, "detail": "full", "top_k": 2, "use_cache": False,
            })
            if result.is_error:
                raise RuntimeError(result.content[0].text)
            response = result.structured_content or json.loads(result.content[0].text)
            rows = response["results"]
            if not rows or "Лазурь" not in rows[0].get("text", ""):
                raise RuntimeError("expected pavilion.txt as the first search result")
            _print_json({"question": QUESTION, "answer": rows[0]["text"],
                         "source": Path(rows[0]["source_path"]).name,
                         "reader_tools": len(tools)})


def _print_json(data: dict, stream=None) -> None:
    """Readable Cyrillic where the console can show it, escaped JSON where it cannot.

    A redirected stdout on Windows is often cp1252, which has no Cyrillic; the
    demo then crashed after a successful search. Escaped JSON is still the same
    JSON, so nothing downstream has to care.
    """
    stream = stream or sys.stdout
    text = json.dumps(data, ensure_ascii=False)
    try:
        text.encode(getattr(stream, "encoding", None) or "utf-8")
    except (UnicodeEncodeError, LookupError):
        text = json.dumps(data, ensure_ascii=True)
    print(text, file=stream, flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="Flying RAG ") as tmp, HTTPServer(("127.0.0.1", 0), _Embeddings) as stub:
        home = Path(tmp).resolve()
        folder = home / "Демо проект"
        folder.mkdir()
        for filename, text in DOCUMENTS.items():
            (folder / filename).write_text(text, encoding="utf-8")
        cfg = {
            "embedder": {"base_url": f"http://127.0.0.1:{stub.server_port}/v1", "model": MODEL,
                         "require_model_report": True, "night_gpu": {"enabled": False}},
            "retrieval": {"auto_rerank": False},
            "rules_extraction": {"enabled": False},
            "storage": {"lancedb_path": "data/lancedb", "metadata_db": "data/metadata.db"},
            "watched_folders": [],
            "indexing": {"batch_cooldown_sec": 0, "thermal_control": {"enabled": False}},
            "mcp": {"server_name": "flying-rag", "tool_set": "reader"},
        }
        path = home / "config.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLYING_RAG_", "PYTHON"))}
        env.update(FLYING_RAG_HOME=str(home), FLYING_RAG_CONFIG=str(path), PYTHONUTF8="1")
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        try:
            subprocess.run([sys.executable, "-m", "indexer", str(folder)], cwd=home,
                           env=env, timeout=120, check=True)
            asyncio.run(_search(home, env))
        finally:
            stub.shutdown()


if __name__ == "__main__":
    main()
