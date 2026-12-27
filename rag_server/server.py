from __future__ import annotations
import asyncio
import inspect
import json
import logging
import re
import sys
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).parent.parent))

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from jsonschema.validators import validator_for

from rag_server.output_shape import error_result as _error_result
from rag_server.tools import (
    get_tool_definitions, search_documents, list_indexed, reindex_path,
    graph_neighbors, search_rules, reindex_status, extract_structured_values,
    locate_quote,
    search_drawings, sum_table_values, get_table, find_occurrences,
    enabled_tool_definitions
)

# Eagerly import retrieval dependencies to avoid import locks in asyncio worker threads
import embedder.client
import storage.vector_store
import storage.semantic_cache
import storage.metadata_db
import rag_server.query_planner
import rag_server.retrieval_quality
import rag_server.rerank_policy
import rag_server.named_norms
import rag_server.query_router
import storage.source_focus
import rag_server.norm_resolver


logger = logging.getLogger(__name__)
# A POSIX path starts a token and its first component touches the slash.
# Slashes inside a designation (or between operands) are document content.
_ABS_PATH_RE = re.compile(
    r"""(?:(?<!\w)[A-Za-z]:[\\/]|(?<!\\)\\\\(?=[^\\\s])|(?<![\w./\\-])/(?![/\s]))"""
    r"""(?:[^\\/"'\r\n,{}\[\]]+(?<!\s)[\\/](?!\s))*"""
    r"""[^\\/"'\r\n,{}\[\]]*?\.[A-Za-z0-9]{1,12}(?:\.[A-Za-z0-9_-]+)*"""
)
# Directory-only references have no extension to mark their end. Limit
# POSIX detection to service/home roots and stop at enclosing punctuation.
_DIRECTORY_RE = re.compile(
    r"""(?:(?<!\w)[A-Za-z]:[\\/]|(?<!\\)\\\\|(?<![\w./\\-])/(?:home|Users|root|tmp|var|etc|opt|srv|run|mnt|private)/)"""
    r"""[^\r\n,;(){}\[\]"']+"""
)
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@?#]+@", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"']+", re.IGNORECASE)
_LOCAL_PATH_PREFIX_RE = re.compile(
    r"(?:(?<!\w)[A-Za-z]:[\\/]|\\\\|(?:^|\s)/(?![/\s]))"
)
_SECRET_KEYS = {"authorization", "password", "api_key", "access_token", "refresh_token",
                "token", "admin_token", "read_token", "client_secret", "secret"}
_CREDENTIAL_RE = re.compile(
    r"""(\bBearer[ \t]+|\b(?:api[_-]?key|password|(?:access_|refresh_|admin_|read_)?token|client_secret)[ \t]*[=:][ \t]*)"""
    r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s,;'"&<>()]+)""", re.IGNORECASE,
)
_DIAGNOSTIC_KEYS = {"message", "error", "detail", "debug"}


def _contains_local_path(value: str) -> bool:
    without_urls = _URL_RE.sub("", value)
    return bool(_LOCAL_PATH_PREFIX_RE.search(without_urls))


def _redact_diagnostic(value: str) -> str:
    """Keep what went wrong, drop where it happened.

    The agent can only correct a call it understands: "Table not found: ОВ3"
    and "label is required" are the whole fix. Paths and secrets come out;
    if anything that still looks like a local path survives the redaction,
    the message fails closed as `internal_error`.
    """
    value = _CREDENTIAL_RE.sub(r"\1[redacted-secret]", value)
    value = _URL_USERINFO_RE.sub(r"\1[redacted-secret]@", value)
    value = _ABS_PATH_RE.sub("[redacted-path]", value)
    value = _DIRECTORY_RE.sub("[redacted-path]", value)
    if _contains_local_path(value):
        return "internal_error"
    return value


_RETRY_ACTION = ("Retry once. If it fails again, tell the user the error text; "
                 "the operator log has the details.")


def _unknown_tool_result(name: str) -> dict:
    return _error_result(
        "unknown_tool", f"Unknown tool: {name}",
        "Call tools/list and use one of the listed tool names.",
    )


_TYPE_WORDS = {"string": "a string", "number": "a number", "integer": "a whole number",
               "boolean": "true or false", "null": "null", "array": "a list",
               "object": "an object"}


def _missing_argument(names: list[str]) -> dict:
    listed = ", ".join(names)
    return _error_result(
        "missing_argument", f"Missing required argument: {listed}",
        f"Pass {listed} and call the tool again.",
    )


def invalid_argument(argument: str, expected: str, *, optional: bool = False) -> dict:
    """An argument that cannot be used: its name and what it has to be.

    The value that came in is not repeated: it can hold a path or a secret.
    """
    return _error_result(
        "invalid_argument", f"Invalid argument: {argument} must be {expected}.",
        f"Pass {argument} as {expected}" + (", or leave it out," if optional else "")
        + " and call the tool again.",
    )


def _expected(error) -> str:
    """What the schema wanted, in words. Built from the schema alone."""
    wanted = error.validator_value
    if error.validator == "type":
        kinds = [wanted] if isinstance(wanted, str) else list(wanted)
        return " or ".join(_TYPE_WORDS.get(kind, str(kind)) for kind in kinds)
    if error.validator == "enum":
        return "one of: " + ", ".join(str(value) for value in wanted)
    return f"a value that fits the input schema ({error.validator}: {wanted})"


def validate_arguments(name: str, arguments: dict) -> dict | None:
    """The failure to return when the arguments do not fit the tool's schema.

    The one check for both transports: stdio (`handle_v2_call_tool`) and the
    HTTP service (`persistent_service._run_tool`).
    """
    validator = _validators.get(name)
    if validator is None:
        return None
    error = next(validator.iter_errors(arguments), None)
    if error is None:
        return None
    required = _input_schemas[name].get("required", [])
    if error.validator == "required":
        return _missing_argument([item for item in required if item not in arguments])
    if not error.absolute_path:
        return invalid_argument("arguments", _expected(error))
    argument = str(error.absolute_path[0])
    return invalid_argument(argument, _expected(error), optional=argument not in required)


def _exception_result(exc: BaseException) -> dict:
    """A tool raised: say which argument or which failure, never the traceback."""
    if isinstance(exc, KeyError) and exc.args:
        return _missing_argument([str(exc.args[0])])
    if isinstance(exc, (ValueError, TypeError)):
        return _error_result(
            "invalid_argument", f"Invalid argument: {exc}",
            "Fix the argument value named in the error and call the tool again.",
        )
    detail = str(exc).strip()
    text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return _error_result("tool_failed", text, _RETRY_ACTION)


def _complete_error(result):
    """Give a tool's own bare `{"error": ...}` the fields every failure has."""
    if not _is_error_result(result):
        return result
    if isinstance(result, list):
        return [_complete_error(result[0])]
    if result.get("error_code") or "debug" in result:
        return result
    message = str(result.get("error") or result.get("message") or "The tool failed.")
    return {**_error_result("tool_failed", message, _RETRY_ACTION), **result}


def _is_error_result(result) -> bool:
    """Whether a tool's payload is a failure the agent has to act on.

    Only the top level counts: a retrieval trace may carry `error: ""`, and a
    reindex job listing may carry failed jobs, and neither is a failed call.
    """
    if isinstance(result, list):
        return (
            len(result) == 1 and isinstance(result[0], dict)
            and bool(result[0].get("error"))
        )
    if not isinstance(result, dict):
        return False
    if result.get("status") in {"error", "blocked"}:
        return True
    debug = result.get("debug")
    if isinstance(debug, dict) and debug.get("status") == "blocked":
        return True
    return bool(result.get("error"))


def _safe_result(value, key: str | None = None, diagnostic: bool = False):
    """Remove filesystem details and raw exception text from MCP payloads."""
    if isinstance(value, list):
        return [_safe_result(item, key=key, diagnostic=diagnostic) for item in value]
    if isinstance(value, str):
        value = _CREDENTIAL_RE.sub(r"\1[redacted-secret]", value)
        value = _URL_USERINFO_RE.sub(r"\1[redacted-secret]@", value)
        if key in {"path", "source_path"}:
            return PureWindowsPath(value).name if diagnostic else value
        if key == "designations" and (PureWindowsPath(value).is_absolute() or value.startswith("/")):
            return PureWindowsPath(value).name
        if isinstance(key, str) and key.endswith("_path") and value:
            return "[redacted-path]"
        if diagnostic and key in _DIAGNOSTIC_KEYS and _contains_local_path(value):
            return _redact_diagnostic(value)
        value = _ABS_PATH_RE.sub("[redacted-path]", value)
        return _DIRECTORY_RE.sub("[redacted-path]", value)
    if not isinstance(value, dict):
        return value
    local_diagnostic = diagnostic or bool(value.get("error")) or value.get("status") in {
        "error", "failed", "partial"
    }
    safe = {}
    for key, item in value.items():
        if key in {"log_path", "err_path"} and isinstance(item, str):
            # Reindex job receipts expose log files to their caller. Diagnostic
            # payloads may only expose the basename, even inside a job.
            if local_diagnostic:
                safe[key] = _safe_result(item, key="path", diagnostic=True)
            elif value.get("job_id") and value.get("pid"):
                safe[key] = _safe_result(item, key="path")
            else:
                safe[key] = "[redacted-path]" if item else item
        elif isinstance(key, str) and key.casefold().replace("-", "_") in _SECRET_KEYS and item:
            safe[key] = "[redacted-secret]"
        elif key == "traceback":
            safe[key] = "internal_error" if item else item
        elif key in {"error", "exception"}:
            # An empty value stays empty: the retrieval trace carries
            # `error: ""` on a healthy search. A real message keeps its text,
            # with paths and secrets taken out.
            if isinstance(item, str):
                safe[key] = _redact_diagnostic(item) if item else item
            elif item:
                safe[key] = _safe_result(item, key=key, diagnostic=True)
            else:
                safe[key] = item
        else:
            safe[key] = _safe_result(item, key=key, diagnostic=local_diagnostic)
    return safe


IMPORT_WAIT_SECONDS = 600


def _admin_tool_allowed(name: str) -> bool:
    from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX
    from rag_server.tools import REINDEX_TOOLS, tool_listed

    if PERSISTENT_MODE_CTX.get():
        if AUTH_ROLE_CTX.get() == "admin":
            return True
        if name in REINDEX_TOOLS:
            return False
    return tool_listed(name)


def _dispatch(name: str, arguments: dict):
    from rag_server.tools import ADMIN_TOOLS
    if name in ADMIN_TOOLS and not _admin_tool_allowed(name):
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX
        if PERSISTENT_MODE_CTX.get() and AUTH_ROLE_CTX.get() != "admin":
            # In the service the refusal is about the token, not the config:
            # say so, in the same words the role check further down uses.
            message = f"Forbidden: read token cannot invoke admin tool '{name}'."
            return {**_error_result(
                "forbidden", message,
                "This tool needs the admin token; ask the operator to run it.",
            ), "message": message}
        return _error_result(
            "tool_not_enabled", f"Tool '{name}' is not enabled on this server.",
            "Use the listed tools. The operator can set mcp.tool_set: full in config.yaml.",
        )
    from rag_server import startup
    if not startup.wait_for_imports(IMPORT_WAIT_SECONDS):
        print(f"[mcp] warmup imports still running after {IMPORT_WAIT_SECONDS} s; "
              f"calling {name} anyway", file=sys.stderr)
    if name == "search_documents":
        # rerank: pass None through (auto mode); coerce only explicit bools
        rerank = arguments.get("rerank")
        if rerank is not None:
            rerank = bool(rerank)
        return search_documents(
            query=arguments["query"],
            folder_filter=arguments.get("folder_filter"),
            top_k=int(arguments.get("top_k", 5)),
            dataset=arguments.get("dataset"),
            rerank=rerank,
            alpha=float(arguments["alpha"]) if "alpha" in arguments else None,
            use_cache=bool(arguments.get("use_cache", True)),
            debug=bool(arguments.get("debug", False)),
            include_visual=bool(arguments.get("include_visual", False)),
            use_les_db=bool(arguments.get("use_les_db", False)),
            detail=str(arguments.get("detail", "brief")),
        )
    elif name == "extract_structured_values":
        return extract_structured_values(
            label=arguments["label"],
            source_like=arguments.get("source_like"),
            limit=int(arguments.get("limit", 500)),
            max_rows=int(arguments.get("max_rows", 50)),
        )
    elif name == "search_drawings":
        return search_drawings(
            query=arguments["query"],
            top_k=int(arguments.get("top_k", 5)),
            folder_filter=arguments.get("folder_filter"),
            dataset=arguments.get("dataset"),
        )
    elif name == "sum_table_values":
        return sum_table_values(
            subject=arguments["subject"],
            source_like=arguments.get("source_like"),
            field=arguments.get("field"),
            op=arguments.get("op", "sum"),
            dataset=arguments.get("dataset"),
        )
    elif name == "find_occurrences":
        return find_occurrences(
            text=arguments["text"],
            folder_filter=arguments.get("folder_filter"),
            dataset=arguments.get("dataset"),
            limit=int(arguments.get("limit", 50)),
            offset=int(arguments.get("offset", 0)),
        )
    elif name == "get_table":
        return get_table(
            source_like=arguments["source_like"],
            section=arguments.get("section"),
            subject=arguments.get("subject"),
            group_by=arguments.get("group_by"),
            max_rows=int(arguments.get("max_rows", 200)),
            dataset=arguments.get("dataset"),
            table=int(arguments.get("table", 1)),
            offset=int(arguments.get("offset", 0)),
        )
    elif name == "search_rules":
        return search_rules(
            query=arguments["query"],
            subject=arguments.get("subject"),
            parameter=arguments.get("parameter"),
            limit=int(arguments.get("limit", 10)),
        )
    elif name == "list_indexed":
        return list_indexed(
            folder_filter=arguments.get("folder_filter"),
            limit=int(arguments.get("limit", 50)),
            dataset=arguments.get("dataset"),
        )
    elif name == "locate_quote":
        return locate_quote(
            quote=arguments.get("quote", ""),
            source_path=arguments.get("source_path", "") or "",
            file_name=arguments.get("file_name", "") or "",
        )
    elif name == "graph_neighbors":
        return graph_neighbors(
            doc_id=arguments["doc_id"],
            top_k=int(arguments.get("top_k", 5)),
        )
    elif name == "reindex_path":
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX, SERVICE_MUTATIONS_CTX
        if PERSISTENT_MODE_CTX.get():
            if not SERVICE_MUTATIONS_CTX.get():
                return {**_error_result(
                    "mutations_disabled", "Mutations disabled by persistent service policy.",
                    "Use the read-only tools; reindexing is turned off on this server.",
                ), "message": "Mutations disabled by persistent service policy."}
            if AUTH_ROLE_CTX.get() != "admin":
                return {**_error_result(
                    "forbidden", "Forbidden: read token cannot invoke mutating tool 'reindex_path'.",
                    "Reindexing needs the admin token; ask the operator to run it.",
                ), "message": "Forbidden: read token cannot invoke mutating tool 'reindex_path'."}
        started = reindex_path(
            path=arguments["path"],
            force=bool(arguments.get("force", False)),
            use_cache=bool(arguments.get("use_cache", True)),
        )
        if _is_error_result(started) and not started.get("error_code"):
            # Which of the two it was is not said: the answer must not tell
            # whether a path outside the watched folders exists.
            return {**started, **_error_result(
                "path_not_allowed", "Path is not allowed: path must be an existing file or "
                "folder inside one of the watched folders.",
                "Pass a path inside watched_folders (config.yaml), or ask the operator to add the folder.",
            )}
        return started
    elif name == "reindex_status":
        return reindex_status(
            job_id=arguments.get("job_id"),
            limit=int(arguments.get("limit", 20)),
        )
    else:
        return _unknown_tool_result(name)


_definitions = get_tool_definitions()
_input_schemas = {item["name"]: item["inputSchema"] for item in _definitions}
_validators = {name: validator_for(schema)(schema) for name, schema in _input_schemas.items()}


async def handle_list_tools(ctx, params):
    from rag_server.tools import enabled_tool_definitions
    return types.ListToolsResult(
        tools=[types.Tool.model_validate(item) for item in enabled_tool_definitions()])


async def _execute_call_tool(name: str, arguments: dict) -> dict:
    try:
        result = await asyncio.to_thread(_dispatch, name, arguments)
    except Exception as exc:
        logger.exception("MCP tool failed: %s", name)
        result = _exception_result(exc)
    return _safe_result(_complete_error(result))


def _answer_text(answer: dict) -> str:
    return json.dumps(answer, ensure_ascii=False, separators=(",", ":"))


async def handle_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    from rag_server.output_shape import structured
    result = await _execute_call_tool(name, arguments or {})
    return [types.TextContent(type="text", text=_answer_text(structured(name, result)))]


async def handle_v2_call_tool(ctx, params):
    name = params.name
    arguments = params.arguments or {}
    from rag_server.output_shape import structured
    result = validate_arguments(name, arguments)
    if result is None:
        result = await _execute_call_tool(name, arguments)
    answer = structured(name, result)
    # structuredContent for clients that read the declared outputSchema, and
    # the same object as text for those that do not.
    return types.CallToolResult(
        is_error=_is_error_result(result),
        content=[types.TextContent(type="text", text=_answer_text(answer))],
        structured_content=answer,
    )


if "on_list_tools" in inspect.signature(Server.__init__).parameters:
    app = Server(
        "flying-rag", on_list_tools=handle_list_tools, on_call_tool=handle_v2_call_tool,
        get_tool_input_schema=_input_schemas.get,
    )
else:
    app = Server("flying-rag")

    @app.list_tools()
    async def _legacy_list_tools() -> list[types.Tool]:
        from rag_server.tools import enabled_tool_definitions
        return [
            types.Tool(name=d["name"], description=d["description"], inputSchema=d["inputSchema"])
            for d in enabled_tool_definitions()
        ]

    @app.call_tool()
    async def _legacy_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        return await handle_call_tool(name, arguments or {})


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    from config_loader import ConfigError, load_config

    try:
        load_config()
    except ConfigError as exc:
        raise SystemExit(f"[startup] {exc}") from exc
    asyncio.run(run())
