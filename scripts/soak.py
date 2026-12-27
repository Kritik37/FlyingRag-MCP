"""Repeatable long run of control queries against a Flying RAG MCP server (SOAK).

The method of the four-hour runs on ASUS (FR-PROD-ASUS-006): every series
opens a new MCP connection, asks each control query in turn with top_k=5,
use_cache=false and debug=true, and closes the connection. Series start
--interval seconds apart; a series that runs longer is followed at once.

  python scripts/soak.py --url http://127.0.0.1:38093/mcp \\
      --queries <file with control queries> --profile idle --out <folder>
  python scripts/soak.py --stdio "<python> -m main" --queries ... --out ...

The bearer token comes from an environment variable (--token-env, by default
FLYING_RAG_MCP_TOKEN), never from the command line. The control queries live
in an external file: a JSON list of strings or of {"id", "query"} objects, or
plain text with one query per line. scripts/soak_queries.example.json shows
the format with made-up queries.

Written to --out as the run goes:
  run.json       parameters of the run; a resumed run must match them
  samples.jsonl  one line per finished series; after an interruption the run
                 continues from the series after the last full line
  summary.json   statistics and the verdict
  SOAK.md        the same as tables: series, and the stages of debug.timings_ms

Thresholds, over every query of every series:
  idle    median <= 5 s, P95 <= 15 s
  shared  median <= 7 s, P95 <= 25 s
  both    maximum <= 39 s, no errors, no server restarts
P95 is the value at position ceil(0.95 * n) of the sorted durations (FR006).

Exit code 0: thresholds met; 1: not met; 2: the check itself failed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import json
import math
import os
import shlex
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

PROFILES = {
    "idle": {"median_s": 5.0, "p95_s": 15.0},
    "shared": {"median_s": 7.0, "p95_s": 25.0},
}
MAX_S = 39.0
TOOL = "search_documents"
TOP_K = 5


class CheckError(RuntimeError):
    """The run cannot be made or continued: exit code 2."""


# ── statistics ───────────────────────────────────────────────────────────────

def p95(values: list[float]) -> float | None:
    """The value at position ceil(0.95 * n) of the sorted series (FR006)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


# ── input ────────────────────────────────────────────────────────────────────

def load_queries(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise CheckError(f"cannot read the query file: {exc}") from exc
    if path.suffix.lower() == ".json":
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CheckError(f"the query file is not valid JSON: {exc}") from exc
        if isinstance(raw, dict):
            raw = raw.get("queries")
        if not isinstance(raw, list):
            raise CheckError("the query file must hold a list of queries")
    else:
        raw = [line.strip() for line in text.splitlines()
               if line.strip() and not line.lstrip().startswith("#")]
    queries = []
    for n, item in enumerate(raw, 1):
        if isinstance(item, str):
            item = {"query": item}
        if not isinstance(item, dict) or not str(item.get("query", "")).strip():
            raise CheckError(f"query {n} has no text")
        queries.append({"id": str(item.get("id") or f"q{n:02d}"), "query": str(item["query"])})
    if not queries:
        raise CheckError("the query file holds no queries")
    ids = [q["id"] for q in queries]
    if len(set(ids)) != len(ids):
        raise CheckError("query ids repeat")
    return queries


def queries_digest(queries: list[dict]) -> str:
    blob = json.dumps(queries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ── the machine and the service ──────────────────────────────────────────────

def _port(url: str | None) -> int | None:
    if not url:
        return None
    parsed = urlparse(url)
    return parsed.port or (443 if parsed.scheme == "https" else 80)


def listeners(port: int | None) -> int | None:
    """Listening TCP sockets on the port; None where the OS will not tell."""
    if port is None:
        return None
    import psutil
    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.AccessDenied, PermissionError, OSError):
        return None
    return sum(1 for c in conns
               if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port)


class DiskCounter:
    """Disk traffic since the previous reading, from psutil."""

    def __init__(self):
        self.last = self._read()

    @staticmethod
    def _read():
        import psutil
        try:
            return psutil.disk_io_counters()
        except Exception:
            return None

    def delta(self) -> dict:
        now = self._read()
        before, self.last = self.last, now
        if now is None or before is None:
            return {}
        out = {
            "disk_read_mb": round((now.read_bytes - before.read_bytes) / 2**20, 1),
            "disk_write_mb": round((now.write_bytes - before.write_bytes) / 2**20, 1),
        }
        if hasattr(now, "read_time"):
            out["disk_io_ms"] = (now.read_time - before.read_time) + (now.write_time - before.write_time)
        return out


def machine(out_dir: Path) -> dict:
    import psutil
    vm = psutil.virtual_memory()
    try:
        used = psutil.disk_usage(str(out_dir)).percent
    except OSError:
        used = None
    return {"ram_free_mb": round(vm.available / 2**20), "disk_used_pct": used}


def health(url: str, token: str, timeout: float = 5.0) -> dict | None:
    """/health of the persistent service beside the MCP endpoint; None if unreachable."""
    parsed = urlparse(url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parsed.hostname, _port(url), timeout=timeout)
    try:
        conn.request("GET", "/health", headers={"Authorization": "Bearer " + token,
                                                "Connection": "close"})
        rsp = conn.getresponse()
        body = rsp.read()
        if rsp.status != 200:
            return {"http_status": rsp.status}
        value = json.loads(body or b"{}")
        value["http_status"] = 200
        return value
    except (OSError, ValueError):
        return None
    finally:
        conn.close()


# ── one series ───────────────────────────────────────────────────────────────

def _answer(result) -> object:
    data = getattr(result, "structured_content", None)
    if data is None:
        data = getattr(result, "structuredContent", None)
    if data is None:
        content = getattr(result, "content", None) or []
        text = getattr(content[0], "text", "") if content else ""
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            data = {"error": text or "empty answer"}
    return data


def _is_error(result) -> bool:
    return bool(getattr(result, "is_error", getattr(result, "isError", False)))


def read_answer(result) -> dict:
    """Results count, timings and error of one search_documents answer."""
    data = _answer(result)
    if _is_error(result):
        text = data.get("message") or data.get("error") if isinstance(data, dict) else None
        return {"results": 0, "timings_ms": {}, "status": None,
                "error": str(text or data)[:300]}
    if isinstance(data, list):
        return {"results": len(data), "timings_ms": {}, "status": None, "error": None}
    debug = data.get("debug") if isinstance(data.get("debug"), dict) else {}
    rows = data.get("results") if isinstance(data.get("results"), list) else []
    error = None
    if data.get("error") or data.get("status") == "blocked":
        error = f"{data.get('error_code') or 'blocked'}: {data.get('error') or ''}".strip()
    elif debug.get("status") == "blocked":
        error = f"{debug.get('error_code') or 'blocked'}: {debug.get('reason') or ''}".strip()
    timings = {k: v for k, v in (debug.get("timings_ms") or {}).items()
               if isinstance(v, (int, float))}
    return {"results": len(rows), "timings_ms": timings, "status": debug.get("status"),
            "error": error}


def split_command(command: str) -> list[str]:
    """The --stdio command as argv; on Windows quotes around a path are dropped."""
    if os.name != "nt":
        return shlex.split(command)
    return [part[1:-1] if len(part) > 1 and part[0] == part[-1] == '"' else part
            for part in shlex.split(command, posix=False)]


async def _open(args, token: str | None):
    """An MCP client session as an async context manager stack."""
    from contextlib import AsyncExitStack

    from mcp import ClientSession

    stack = AsyncExitStack()
    if args.url:
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
        headers = {"Authorization": "Bearer " + token} if token else None
        client = create_mcp_http_client(headers=headers)
        await stack.enter_async_context(client)
        read, write = await stack.enter_async_context(
            streamable_http_client(args.url, http_client=client))
    else:
        from mcp.client.stdio import StdioServerParameters, stdio_client
        argv = split_command(args.stdio)
        params = StdioServerParameters(command=argv[0], args=argv[1:], cwd=args.cwd,
                                       env=dict(os.environ))
        read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(
        ClientSession(read, write, read_timeout_seconds=args.timeout))
    return stack, session


async def run_series(args, token: str | None, queries: list[dict]) -> dict:
    samples = []
    connect_error = None
    started = time.perf_counter()
    stack = None
    try:
        stack, session = await asyncio.wait_for(_open(args, token), args.timeout)
        await asyncio.wait_for(session.initialize(), args.timeout)
        connect_ms = round((time.perf_counter() - started) * 1000)
        for q in queries:
            t0 = time.perf_counter()
            try:
                result = await asyncio.wait_for(session.call_tool(TOOL, {
                    "query": q["query"], "top_k": TOP_K, "use_cache": False, "debug": True,
                }), args.timeout)
                row = read_answer(result)
            except Exception as exc:  # a failed call is a sample, not the end of the run
                row = {"results": 0, "timings_ms": {}, "status": None,
                       "error": f"{type(exc).__name__}: {exc}"[:300] or type(exc).__name__}
            row = {"id": q["id"], "duration_ms": round((time.perf_counter() - t0) * 1000, 1), **row}
            samples.append(row)
    except Exception as exc:
        connect_ms = None
        connect_error = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException as exc:  # a broken transport must not end the run
                if connect_error is None and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    connect_error = f"close: {type(exc).__name__}: {exc}"[:300]
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
    if connect_error:
        done = {s["id"] for s in samples}
        for q in queries:
            if q["id"] not in done:
                samples.append({"id": q["id"], "duration_ms": None, "results": 0,
                                "timings_ms": {}, "status": None, "error": connect_error})
    return {"connect_ms": connect_ms, "connect_error": connect_error, "samples": samples}


# ── the run ──────────────────────────────────────────────────────────────────

def read_samples(path: Path) -> list[dict]:
    """Finished series; a line cut by an interruption is dropped from the file."""
    if not path.exists():
        return []
    good, lines = [], path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            break
        if not line.endswith("\n") or not isinstance(record, dict) or "series" not in record:
            break
        good.append(record)
        kept.append(line)
    if len(kept) != len(lines):
        path.write_text("".join(kept), encoding="utf-8")
    return good


def prepare(out: Path, params: dict) -> list[dict]:
    """Start a new run in --out or continue the one already there."""
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CheckError(f"cannot create --out: {exc}") from exc
    run_file = out / "run.json"
    if run_file.exists():
        saved = json.loads(run_file.read_text(encoding="utf-8"))
        for key in ("target", "queries_sha256", "profile", "series", "interval_s"):
            if saved.get(key) != params.get(key):
                raise CheckError(f"--out holds a run with another {key}: start in an empty folder")
        return read_samples(out / "samples.jsonl")
    if (out / "samples.jsonl").exists():
        raise CheckError("--out holds samples.jsonl without run.json")
    run_file.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")
    return []


def summarize(records: list[dict], params: dict) -> dict:
    profile = params["profile"]
    limits = {**PROFILES[profile], "max_s": MAX_S, "errors": 0, "restarts": 0}
    durations = [s["duration_ms"] / 1000 for r in records for s in r["samples"]
                 if s["duration_ms"] is not None and not s["error"]]
    errors = sum(1 for r in records for s in r["samples"] if s["error"])
    restarts = sum(r.get("restart", 0) for r in records)
    stats = {
        "series_done": len(records),
        "queries": sum(len(r["samples"]) for r in records),
        "measured": len(durations),
        "errors": errors,
        "restarts": restarts,
        "median_s": _round(median(durations)),
        "p95_s": _round(p95(durations)),
        "max_s": _round(max(durations) if durations else None),
    }
    reasons = []
    if len(records) < params["series"]:
        reasons.append(f"only {len(records)} of {params['series']} series done")
    if not durations:
        reasons.append("no query finished")
    else:
        if stats["median_s"] > limits["median_s"]:
            reasons.append(f"median {stats['median_s']} s > {limits['median_s']} s")
        if stats["p95_s"] > limits["p95_s"]:
            reasons.append(f"P95 {stats['p95_s']} s > {limits['p95_s']} s")
        if stats["max_s"] > MAX_S:
            reasons.append(f"maximum {stats['max_s']} s > {MAX_S} s")
    if errors:
        reasons.append(f"{errors} errors")
    if restarts:
        reasons.append(f"{restarts} server restarts")
    return {"profile": profile, "limits": limits, **stats,
            "stages_ms": stage_table(records), "ok": not reasons, "reasons": reasons}


def _round(value, digits=2):
    return None if value is None else round(value, digits)


def stage_table(records: list[dict]) -> dict:
    stages: dict[str, list[float]] = {}
    for r in records:
        for s in r["samples"]:
            for name, value in (s.get("timings_ms") or {}).items():
                stages.setdefault(name, []).append(float(value))
    return {name: {"n": len(v), "median": _round(median(v), 1), "p95": _round(p95(v), 1),
                   "max": _round(max(v), 1)} for name, v in sorted(stages.items())}


def _fmt(value) -> str:
    return "—" if value is None else str(value)


def render_markdown(records: list[dict], summary: dict, params: dict) -> str:
    lim = summary["limits"]
    lines = [
        "# SOAK",
        "",
        f"Цель: `{params['target']}`. Профиль `{summary['profile']}`, "
        f"серий {summary['series_done']} из {params['series']}, интервал {params['interval_s']} с, "
        f"запросов в серии {params['queries_count']}.",
        "",
        f"Итог: **{'пороги выполнены' if summary['ok'] else 'пороги не выполнены'}**"
        + ("" if summary["ok"] else ": " + "; ".join(summary["reasons"])),
        "",
        "| показатель | значение | порог |",
        "|---|---|---|",
        f"| медиана, с | {_fmt(summary['median_s'])} | ≤ {lim['median_s']} |",
        f"| P95, с | {_fmt(summary['p95_s'])} | ≤ {lim['p95_s']} |",
        f"| максимум, с | {_fmt(summary['max_s'])} | ≤ {lim['max_s']} |",
        f"| ошибки | {summary['errors']} | 0 |",
        f"| перезапуски | {summary['restarts']} | 0 |",
        "",
        "## Серии",
        "",
        "| № | начало (UTC) | подключение, мс | медиана, мс | максимум, мс | результатов | ошибки "
        "| RAM свободно, МБ | диск занят, % | PID | слушателей |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        d = [s["duration_ms"] for s in r["samples"] if s["duration_ms"] is not None and not s["error"]]
        m = r.get("machine", {})
        lines.append(
            f"| {r['series']} | {r['started_at']} | {_fmt(r.get('connect_ms'))} "
            f"| {_fmt(_round(median(d), 0))} | {_fmt(max(d) if d else None)} "
            f"| {sum(s['results'] for s in r['samples'])} "
            f"| {sum(1 for s in r['samples'] if s['error'])} "
            f"| {_fmt(m.get('ram_free_mb'))} | {_fmt(m.get('disk_used_pct'))} "
            f"| {_fmt(r.get('pid'))} | {_fmt(r.get('listeners'))} |")
    lines += ["", "## Этапы debug.timings_ms", "",
              "| этап | n | медиана, мс | P95, мс | максимум, мс |", "|---|---|---|---|---|"]
    for name, row in summary["stages_ms"].items():
        lines.append(f"| {name} | {row['n']} | {row['median']} | {row['p95']} | {row['max']} |")
    errors = [(r["series"], s["id"], s["error"]) for r in records for s in r["samples"] if s["error"]]
    if errors:
        lines += ["", "## Ошибки", "", "| серия | запрос | ошибка |", "|---|---|---|"]
        for series, qid, err in errors[:200]:
            lines.append(f"| {series} | {qid} | {err.replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def write_reports(out: Path, records: list[dict], params: dict) -> dict:
    summary = summarize(records, params)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    (out / "SOAK.md").write_text(render_markdown(records, summary, params), encoding="utf-8")
    return summary


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="SOAK: long repeated run of control queries over MCP")
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="MCP endpoint, e.g. http://127.0.0.1:38093/mcp")
    target.add_argument("--stdio", help="command that starts a stdio MCP server")
    ap.add_argument("--cwd", help="working folder for --stdio")
    ap.add_argument("--token-env", default="FLYING_RAG_MCP_TOKEN",
                    help="environment variable holding the bearer token (for --url)")
    ap.add_argument("--queries", required=True, type=Path, help="file with control queries")
    ap.add_argument("--series", type=int, default=25)
    ap.add_argument("--interval", type=float, default=600, help="seconds between series starts")
    ap.add_argument("--profile", choices=sorted(PROFILES), default="idle")
    ap.add_argument("--timeout", type=float, default=120, help="seconds per call before an error")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    if args.series < 1 or args.interval < 0 or args.timeout <= 0:
        ap.error("--series must be >= 1, --interval >= 0, --timeout > 0")
    return args


async def soak(args) -> int:
    queries = load_queries(args.queries)
    token = None
    if args.url:
        token = os.environ.get(args.token_env, "").strip()
        if not token:
            raise CheckError(f"no bearer token in the environment variable {args.token_env}")
    params = {
        "target": args.url or args.stdio,
        "profile": args.profile,
        "series": args.series,
        "interval_s": args.interval,
        "queries_sha256": queries_digest(queries),
        "queries_count": len(queries),
        "top_k": TOP_K,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    records = prepare(args.out, params)
    params = json.loads((args.out / "run.json").read_text(encoding="utf-8"))
    port = _port(args.url)
    disk = DiskCounter()
    last_pid = records[-1].get("pid") if records else None
    last_restarts = records[-1].get("listener_restarts") if records else None
    last_start = None
    if records:
        last_start = datetime.fromisoformat(records[-1]["started_at"]).timestamp()
    with (args.out / "samples.jsonl").open("a", encoding="utf-8") as log:
        for series in range(len(records) + 1, args.series + 1):
            if last_start is not None:
                await asyncio.sleep(max(0.0, last_start + args.interval - time.time()))
            last_start = time.time()
            started_at = datetime.fromtimestamp(last_start, timezone.utc).isoformat(timespec="seconds")
            result = await run_series(args, token, queries)
            record = {"series": series, "started_at": started_at, **result,
                      "machine": {**machine(args.out), **disk.delta()},
                      "listeners": listeners(port), "pid": None, "listener_restarts": None,
                      "restart": 0}
            if args.url:
                h = health(args.url, token)
                if h is None or h.get("http_status") != 200:
                    record["health_error"] = ("unreachable" if h is None
                                              else f"HTTP {h.get('http_status')}")
                    record["samples"].append({"id": "health", "duration_ms": None, "results": 0,
                                              "timings_ms": {}, "status": None,
                                              "error": "health " + record["health_error"]})
                else:
                    record["pid"] = h.get("pid")
                    record["listener_restarts"] = h.get("listener_restarts")
                    if last_pid is not None and record["pid"] not in (None, last_pid):
                        record["restart"] += 1
                    if (last_restarts is not None and record["listener_restarts"] is not None
                            and record["listener_restarts"] > last_restarts
                            and record["restart"] == 0):
                        record["restart"] += record["listener_restarts"] - last_restarts
                    last_pid = record["pid"] if record["pid"] is not None else last_pid
                    if record["listener_restarts"] is not None:
                        last_restarts = record["listener_restarts"]
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()
            records.append(record)
            done = sum(1 for s in record["samples"] if not s["error"])
            print(f"[soak] series {series}/{args.series}: {done}/{len(record['samples'])} ok",
                  file=sys.stderr, flush=True)
    summary = write_reports(args.out, records, params)
    print(json.dumps({k: summary[k] for k in ("ok", "reasons", "median_s", "p95_s", "max_s",
                                              "errors", "restarts", "series_done")},
                     ensure_ascii=False))
    return 0 if summary["ok"] else 1


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # a cp1252 console must not end the run
        sys.stdout.reconfigure(errors="backslashreplace")
        sys.stderr.reconfigure(errors="backslashreplace")
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        return asyncio.run(soak(args))
    except CheckError as exc:
        print(json.dumps({"ok": False, "check_error": str(exc)}, ensure_ascii=False))
        return 2
    except KeyboardInterrupt:
        print("[soak] interrupted; run the same command to continue", file=sys.stderr)
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "check_error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
