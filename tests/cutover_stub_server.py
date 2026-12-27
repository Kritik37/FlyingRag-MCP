"""Persistent-service stub for the cutover check tests.

  python cutover_stub_server.py PLAN.json PORT

Streamable HTTP on /mcp and /health, as the persistent service answers them:
the token in STUB_READ_TOKEN sees the reader tools, STUB_ADMIN_TOKEN the
admin tools too. The plan is read on every call:
  {"reader_tools": 8, "admin_tools": 12,
   "orders": {"<query>": ["a/first.pdf", "b/second.pdf"]}}
"""
from __future__ import annotations

import contextvars
import json
import os
import sys
from pathlib import Path

import mcp.types as mt
from mcp.server import Server

PLAN = Path(sys.argv[1])
ROLE = contextvars.ContextVar("role", default="read")


def plan() -> dict:
    return json.loads(PLAN.read_text(encoding="utf-8"))


async def on_list_tools(ctx, params):
    p = plan()
    count = p.get("admin_tools", 12) if ROLE.get() == "admin" else p.get("reader_tools", 8)
    names = ["search_documents"] + [f"tool_{i}" for i in range(1, count)]
    schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    return mt.ListToolsResult(tools=[mt.Tool.model_validate(
        {"name": n, "description": "stub", "inputSchema": schema}) for n in names])


async def on_call_tool(ctx, params):
    query = (params.arguments or {}).get("query", "")
    order = plan().get("orders", {}).get(query, [])
    rows = []
    for path in order:  # two chunks of the first document, as a real answer often has
        rows.append({"source_path": path, "quote": "x"})
        if not rows[1:]:
            rows.append({"source_path": path, "quote": "y"})
    answer = {"results": rows}
    return mt.CallToolResult(content=[mt.TextContent(type="text", text=json.dumps(answer))],
                             structured_content=answer)


app = Server("cutover-stub", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


def run(port: int):
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import JSONResponse

    tokens = {os.environ["STUB_READ_TOKEN"]: "read", os.environ["STUB_ADMIN_TOKEN"]: "admin"}
    inner = app.streamable_http_app(
        json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        role = tokens.get(headers.get("authorization", "")[7:])
        if role is None:
            await JSONResponse({"error": "invalid_bearer_token"}, status_code=401)(scope, receive, send)
            return
        if scope.get("path") == "/health":
            await JSONResponse({"status": "ok", "pid": os.getpid()})(scope, receive, send)
            return
        token = ROLE.set(role)
        try:
            await inner(scope, receive, send)
        finally:
            ROLE.reset(token)

    uvicorn.run(asgi, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    run(int(sys.argv[2]))
