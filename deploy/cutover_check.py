"""One read-only check after switching a machine to a new Flying RAG build.

For the commissioning of ASUS (release checklist items 4.3 and 4.7) and for
Acer. It reads and asks, and changes nothing: it starts, stops and restarts
nothing, and writes nothing outside --out.

  python -B deploy/cutover_check.py --port 38093 --code-dir <корень> \\
      --python <среда>/python/python.exe --commit <expected HEAD> \\
      --queries <control queries with expected order>.json --out <folder>

What it checks:
  health     GET /health with the reader token answers HTTP 200, status ok
  listener   exactly one process listens on the port; it is the one /health
             names, it runs in --code-dir and from the --python interpreter
             (or a venv launcher of it starts that interpreter)
  commit     HEAD of --code-dir is --commit
  tools      the reader token sees --reader-tools tools (8); the admin token,
             when its environment variable is set, sees --admin-tools (12)
  queries    each control query returns its documents in the expected order;
             the time of every query is recorded
  snapshot   with --snapshot, scripts/acer_snapshot.py compare --against runs
             on --metadata and --lancedb, and its answer is included

Tokens come from environment variables only (--token-env, --admin-token-env).
The control query file is external and holds a JSON list of
  {"id": "q1", "query": "...", "expected": ["first.pdf", "second.pdf"], "top_k": 5}
"expected" lists the first distinct documents of the answer in order; an item
is matched against the file name of source_path, or against the end of the
path when it holds a folder.

Output: the report as JSON (also --out/cutover.json with --out), then one line
CUTOVER_OK or CUTOVER_FAIL: <reasons>. Exit code 0 or 1.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # nothing written beside the code

import argparse
import asyncio
import http.client
import json
import os
import subprocess
import time
from pathlib import Path, PurePath

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_SCRIPT = ROOT / "scripts" / "acer_snapshot.py"


# ── helpers ──────────────────────────────────────────────────────────────────

def same_path(a, b) -> bool:
    if a is None or b is None:
        return False
    a, b = os.path.normcase(os.path.realpath(str(a))), os.path.normcase(os.path.realpath(str(b)))
    return a == b


def health(host: str, port: int, token: str, timeout: float = 5.0) -> dict:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/health", headers={"Authorization": "Bearer " + token,
                                                "Connection": "close"})
        rsp = conn.getresponse()
        raw = rsp.read()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        return {"http_status": rsp.status, "body": body}
    except OSError as exc:
        return {"http_status": 0, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        conn.close()


def listener_pids(port: int) -> list[int] | None:
    """PIDs of the sockets listening on the port, one entry per socket.

    psutil.net_connections needs root on macOS; there each visible process is
    asked in turn. None when nothing at all can be read.
    """
    import psutil

    try:
        return [c.pid for c in psutil.net_connections(kind="tcp")
                if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port]
    except (psutil.AccessDenied, PermissionError):
        pass
    found, readable = [], False
    for proc in psutil.process_iter():
        try:
            conns = proc.net_connections(kind="tcp")
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        readable = True
        found += [proc.pid for c in conns
                  if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port]
    return found if readable else None


def process_info(pid: int) -> dict:
    import psutil

    info = {"pid": pid}
    try:
        proc = psutil.Process(pid)
        info["exe"] = proc.exe()
        info["cwd"] = proc.cwd()
        parent = proc.parent()
        if parent is not None:
            info["parent_pid"] = parent.pid
            info["parent_exe"] = parent.exe()
    except psutil.Error as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def git_head(code_dir: Path) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(code_dir), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def document_order(rows: list) -> list[str]:
    order = []
    for row in rows:
        path = row.get("source_path") if isinstance(row, dict) else None
        if path and path not in order:
            order.append(path)
    return order


def matches(expected: str, path: str) -> bool:
    exp = PurePath(expected.replace("\\", "/")).parts
    got = PurePath(path.replace("\\", "/")).parts
    if len(exp) > len(got):
        return False
    fold = str.casefold if os.name == "nt" else (lambda s: s)
    return [fold(x) for x in got[-len(exp):]] == [fold(x) for x in exp]


def load_queries(path: Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        raw = raw.get("queries")
    if not isinstance(raw, list) or not raw:
        raise ValueError("the control query file must hold a non-empty list")
    out = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, dict) or not item.get("query") or not item.get("expected"):
            raise ValueError(f"control query {n} needs query and expected")
        out.append({"id": str(item.get("id") or f"q{n:02d}"), "query": str(item["query"]),
                    "expected": [str(x) for x in item["expected"]],
                    "top_k": int(item.get("top_k", 5))})
    return out


# ── MCP ──────────────────────────────────────────────────────────────────────

def _answer(result) -> object:
    data = getattr(result, "structured_content", None)
    if data is None:
        content = getattr(result, "content", None) or []
        try:
            data = json.loads(getattr(content[0], "text", "")) if content else {}
        except ValueError:
            data = {"error": getattr(content[0], "text", "")}
    return data


async def _session(url: str, token: str, timeout: float, work):
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async with create_mcp_http_client(headers={"Authorization": "Bearer " + token}) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                return await work(session)


def list_tools(url: str, token: str, timeout: float) -> list[str]:
    async def work(session):
        return sorted(t.name for t in (await session.list_tools()).tools)
    return asyncio.run(_session(url, token, timeout, work))


def run_queries(url: str, token: str, timeout: float, queries: list[dict]) -> list[dict]:
    async def work(session):
        out = []
        for q in queries:
            started = time.perf_counter()
            row = {"id": q["id"], "expected": q["expected"]}
            try:
                result = await session.call_tool("search_documents", {
                    "query": q["query"], "top_k": q["top_k"], "use_cache": False,
                })
                data = _answer(result)
                if getattr(result, "is_error", False):
                    raise RuntimeError(str(data)[:300])
                rows = data if isinstance(data, list) else (data or {}).get("results") or []
                if isinstance(data, dict) and (data.get("error") or data.get("status") == "blocked"):
                    raise RuntimeError(f"{data.get('error_code') or 'blocked'}: {data.get('error')}")
                got = document_order(rows)
                row["got"] = got
                row["order_ok"] = (len(got) >= len(q["expected"]) and all(
                    matches(e, g) for e, g in zip(q["expected"], got)))
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"[:300]
                row["order_ok"] = False
            row["seconds"] = round(time.perf_counter() - started, 3)
            out.append(row)
        return out
    return asyncio.run(_session(url, token, timeout, work))


# ── checks ───────────────────────────────────────────────────────────────────

def check(args, env=os.environ) -> dict:
    report: dict = {"port": args.port, "checks": {}}
    reasons: list[str] = []
    checks = report["checks"]
    url = f"http://{args.host}:{args.port}/mcp"
    token = env.get(args.token_env, "").strip()
    admin = env.get(args.admin_token_env, "").strip() if args.admin_token_env else ""
    if not token:
        reasons.append(f"no reader token in {args.token_env}")

    # health
    h = health(args.host, args.port, token) if token else {"http_status": 0, "error": "no token"}
    status = (h.get("body") or {}).get("status")
    checks["health"] = {"http_status": h["http_status"], "status": status,
                        "pid": (h.get("body") or {}).get("pid"), **({"error": h["error"]} if "error" in h else {})}
    if h["http_status"] != 200 or status != "ok":
        reasons.append(f"health: HTTP {h['http_status']}, status {status}")

    # listener
    pids = listener_pids(args.port)
    listener: dict = {"sockets": None if pids is None else len(pids)}
    if pids is None:
        reasons.append("listener: cannot read the sockets of this machine")
    elif len(set(pids)) != 1:
        listener["pids"] = sorted(set(pids))
        reasons.append(f"listener: {len(set(pids))} processes listen on port {args.port}, expected 1")
    else:
        info = process_info(pids[0])
        listener.update(info)
        if "error" in info:
            reasons.append(f"listener: process {pids[0]} cannot be read: {info['error']}")
        else:
            hp = checks["health"]["pid"]
            listener["matches_health"] = hp == info["pid"]
            if hp is not None and hp != info["pid"]:
                reasons.append(f"listener: PID {info['pid']} is not the PID {hp} of /health")
            listener["cwd_ok"] = same_path(info.get("cwd"), args.code_dir)
            if not listener["cwd_ok"]:
                reasons.append(f"listener: runs in {info.get('cwd')}, expected {args.code_dir}")
            exe_ok = same_path(info.get("exe"), args.python)
            launcher_ok = same_path(info.get("parent_exe"), args.python)
            listener["interpreter_ok"] = exe_ok or launcher_ok
            if not listener["interpreter_ok"]:
                reasons.append(f"listener: interpreter {info.get('exe')}, expected {args.python}")
    checks["listener"] = listener

    # commit
    head = git_head(args.code_dir)
    commit_ok = bool(head) and len(args.commit) >= 7 and head.startswith(args.commit.lower())
    checks["commit"] = {"head": head, "expected": args.commit, "ok": commit_ok}
    if not commit_ok:
        reasons.append(f"commit: HEAD {head or 'unreadable'}, expected {args.commit}")

    # tools
    tools: dict = {}
    for role, tok, expected in (("reader", token, args.reader_tools),
                                ("admin", admin, args.admin_tools)):
        if not tok:
            tools[role] = {"skipped": "no token"}
            continue
        try:
            names = list_tools(url, tok, args.timeout)
            tools[role] = {"count": len(names), "expected": expected, "names": names}
            if len(names) != expected:
                reasons.append(f"tools: {role} sees {len(names)}, expected {expected}")
        except Exception as exc:
            tools[role] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            reasons.append(f"tools: {role} list failed")
    checks["tools"] = tools

    # control queries
    if args.queries:
        try:
            queries = load_queries(args.queries)
            rows = run_queries(url, token, args.timeout, queries) if token else []
        except Exception as exc:
            rows = []
            reasons.append(f"queries: {type(exc).__name__}: {exc}"[:300])
        checks["queries"] = rows
        bad = [r["id"] for r in rows if not r["order_ok"]]
        if bad:
            reasons.append("queries: order differs for " + ", ".join(bad))

    # snapshot
    if args.snapshot:
        checks["snapshot"] = compare_snapshot(args)
        if not checks["snapshot"].get("matches_snapshot"):
            reasons.append("snapshot: compare --against does not match")

    report["ok"] = not reasons
    report["reasons"] = reasons
    return report


def compare_snapshot(args) -> dict:
    if not (args.metadata and args.lancedb):
        return {"error": "--snapshot needs --metadata and --lancedb"}
    cmd = [sys.executable, "-B", str(SNAPSHOT_SCRIPT), "compare", "--metadata", str(args.metadata),
           "--lancedb", str(args.lancedb), "--against", str(args.snapshot)]
    for path in args.ignore or []:
        cmd += ["--ignore", str(path)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             timeout=args.snapshot_timeout,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    try:
        result = json.loads(out.stdout)
    except ValueError:
        return {"error": "compare printed no JSON", "exit_code": out.returncode,
                "stderr": out.stderr[-500:]}
    result["exit_code"] = out.returncode
    return result


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Read-only check after a cutover (CUTOVER_OK / CUTOVER_FAIL)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=38093)
    ap.add_argument("--code-dir", type=Path, required=True, help="expected checkout of the listener")
    ap.add_argument("--python", type=Path, required=True, help="expected interpreter of the listener")
    ap.add_argument("--commit", required=True, help="expected HEAD of --code-dir")
    ap.add_argument("--token-env", default="FLYING_RAG_MCP_TOKEN")
    ap.add_argument("--admin-token-env", default="FLYING_RAG_MCP_ADMIN_TOKEN")
    ap.add_argument("--reader-tools", type=int, default=8)
    ap.add_argument("--admin-tools", type=int, default=12)
    ap.add_argument("--queries", type=Path, help="control queries with expected order (JSON)")
    ap.add_argument("--snapshot", type=Path, help="snapshot.json for acer_snapshot.py compare --against")
    ap.add_argument("--metadata", type=Path)
    ap.add_argument("--lancedb", type=Path)
    ap.add_argument("--ignore", nargs="*", help="passed to compare --ignore")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--snapshot-timeout", type=float, default=1800)
    ap.add_argument("--out", type=Path, help="folder for cutover.json")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # a cp1252 console must not end the run
        sys.stdout.reconfigure(errors="backslashreplace")
    args = parse_args(argv)
    try:
        report = check(args)
    except Exception as exc:  # the verdict line must come whatever broke
        report = {"ok": False, "reasons": [f"check failed: {type(exc).__name__}: {exc}"]}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "cutover.json").write_text(text, encoding="utf-8")
    print(text)
    print("CUTOVER_OK" if report["ok"] else "CUTOVER_FAIL: " + "; ".join(report["reasons"]))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
