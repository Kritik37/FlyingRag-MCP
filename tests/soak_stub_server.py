"""MCP server stub for the SOAK tests: search_documents with planned delays and errors.

  python soak_stub_server.py PLAN.json            stdio
  python soak_stub_server.py PLAN.json --http PORT  streamable HTTP with /health,
                                                    bearer token from STUB_TOKEN

The plan is read again on every call, so a test can change it between series:
  {"delay_s": 0.01, "delays": {"<query>": 0.2}, "errors": ["<query>"],
   "blocked": ["<query>"], "results": 3, "pid": 1234, "listener_restarts": 0}
Every connection appends a line to PLAN.connections, so a test can count them.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import mcp.types as mt
from mcp.server import Server

PLAN = Path(sys.argv[1])


def plan() -> dict:
    return json.loads(PLAN.read_text(encoding="utf-8"))


async def on_list_tools(ctx, params):
    schema = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    return mt.ListToolsResult(tools=[mt.Tool(name="search_documents", description="stub",
                                             input_schema=schema)])


async def on_call_tool(ctx, params):
    p = plan()
    args = params.arguments or {}
    query = args.get("query", "")
    with open(str(PLAN) + ".calls", "a", encoding="utf-8") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")
    await asyncio.sleep(p.get("delays", {}).get(query, p.get("delay_s", 0.0)))
    if query in p.get("errors", []):
        return mt.CallToolResult(is_error=True, content=[mt.TextContent(
            type="text", text=json.dumps({"status": "error", "message": "stub failure"}))])
    if query in p.get("blocked", []):
        answer = {"debug": {"status": "blocked", "error_code": "index_missing",
                            "reason": "stub"}, "results": []}
    else:
        answer = {
            "debug": {"status": "ok", "timings_ms": {"retrieve": 12.5, "rerank": 30.0,
                                                     "total": 50.0}},
            "results": [{"source_path": f"doc{i}.pdf", "text": "x"}
                        for i in range(int(p.get("results", 3)))],
        }
    return mt.CallToolResult(content=[mt.TextContent(type="text", text=json.dumps(answer))],
                             structured_content=answer)


app = Server("soak-stub", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


async def run_stdio():
    from mcp.server.stdio import stdio_server

    with open(str(PLAN) + ".connections", "a", encoding="utf-8") as f:
        f.write(f"{os.getpid()}\n")
    async with stdio_server() as (read, write):
        await app.run(read, write, app.create_initialization_options())


def run_http(port: int):
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import JSONResponse

    token = os.environ["STUB_TOKEN"]
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    inner = app.streamable_http_app(json_response=True, stateless_http=True,
                                    transport_security=security)

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        if headers.get("authorization") != "Bearer " + token:
            await JSONResponse({"error": "invalid_bearer_token"}, status_code=401)(scope, receive, send)
            return
        if scope.get("path") == "/health":
            p = plan()
            body = {"status": "ok", "pid": p.get("pid", os.getpid()),
                    "listener_restarts": p.get("listener_restarts", 0)}
            await JSONResponse(body)(scope, receive, send)
            return
        await inner(scope, receive, send)

    uvicorn.run(asgi, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    if "--http" in sys.argv:
        run_http(int(sys.argv[sys.argv.index("--http") + 1]))
    else:
        asyncio.run(run_stdio())
