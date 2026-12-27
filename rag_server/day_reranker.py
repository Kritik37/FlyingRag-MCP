"""Foreground, loopback-only Vulkan reranker for a dedicated daytime session."""
from __future__ import annotations

import argparse
import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import time

import psutil

from config_loader import home, require_config
from main import in_window, night_window
from watcher.night_gpu import NightGpuEmbedder, _get_json

MODEL = "bge-reranker-v2-m3-GGUF"


def command(executable: Path, model: Path, port: int) -> list[str]:
    if not (1024 <= port <= 65535) or port == 38093:
        raise ValueError("choose a separate, unprivileged loopback port")
    return [str(executable), "-m", str(model), "--host", "127.0.0.1", "--port", str(port),
            "--reranking", "--alias", MODEL, "--device", "Vulkan0", "-ngl", "99",
            "--no-webui", "--no-cors-credentials", "-lv", "4",
            "-fa", "auto", "--poll", "0", "-t", "4", "-tb", "4", "-np", "4",
            "-c", "16384", "-b", "4096", "-ub", "4096"]


def _session(port: int) -> Path:
    return home() / "data" / f".day-reranker-{port}.json"


class Unavailable(RuntimeError):
    """The day server cannot be reached; the regular reranker endpoint may serve.

    Only reachability belongs here. A server that answered with broken scores
    is a failed response, not an absent server, and must not be masked.
    """


def _listening(pid, port):
    try:
        sockets = psutil.Process(pid).net_connections(kind="tcp")
    except psutil.NoSuchProcess:
        # A dead (or zombie) PID listens on nothing.
        return False
    return any(c.status == psutil.CONN_LISTEN and tuple(c.laddr) == ("127.0.0.1", port)
               for c in sockets)


def local_session(port: int, cfg: dict | None = None):
    """Only send credentials and document text to the owned loopback listener.

    Raises ``Unavailable`` when there is no session, the session is unreadable,
    its process no longer listens on the port, or (with ``cfg``) the night
    window has reserved the GPU for the indexer.
    """
    if cfg is not None and in_window(time.localtime().tm_hour, night_window(cfg)):
        raise Unavailable("night window reserved for the indexer")
    try:
        data = json.loads(_session(port).read_bytes())
        pid, key = int(data["pid"]), str(data["key"])
    except FileNotFoundError as e:
        raise Unavailable("no day reranker session file") from e
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unavailable(f"unreadable day reranker session file: {type(e).__name__}") from e
    if not _listening(pid, port):
        raise Unavailable("day reranker is no longer listening")
    return f"http://127.0.0.1:{port}/v1/rerank", {"Authorization": "Bearer " + key}


def clear_stale_session(port: int) -> None:
    """Remove a session file left behind by a crash; refuse to replace a live one.

    The file is created exclusively, so a stale copy would block every later
    start with FileExistsError. It is stale when its PID is gone, cannot be
    read, or no longer listens on this port on 127.0.0.1.
    """
    session = _session(port)
    try:
        data = json.loads(session.read_bytes())
        pid = int(data["pid"])
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError):
        pid = None
    if pid is not None and _listening(pid, port):
        raise RuntimeError(
            f"port {port} is taken by another day reranker session (PID {pid}); "
            "stop it or choose another --port"
        )
    session.unlink(missing_ok=True)


def check_available(guard, window, proc=None) -> None:
    if in_window(time.localtime().tm_hour, window):
        raise RuntimeError("night window reserved for the indexer")
    if proc is not None and proc.poll() is not None:
        raise RuntimeError(f"reranker exited ({proc.returncode})")
    reason = guard.gpu_busy_reason(own_pid=proc.pid if proc else None, strict=True)
    if reason:
        raise RuntimeError(reason)


@contextmanager
def serve(cfg: dict, model: Path, port: int, *, log=None):
    """Stop only our own subprocess, including after a failed health check."""
    guard = NightGpuEmbedder(cfg)
    window = night_window(cfg)
    check_available(guard, window)
    executable = Path(guard.cfg["server"]).expanduser().resolve(strict=True)
    model = model.expanduser().resolve(strict=True)
    if not model.is_file() or "bge-reranker-v2-m3-q8_0" not in model.name.lower():
        raise ValueError("expected a local BGE reranker v2 m3 Q8_0 GGUF file")
    args = command(executable, model, port)
    clear_stale_session(port)
    with socket.socket() as check:
        check.bind(("127.0.0.1", port))
    base = f"http://127.0.0.1:{port}"
    session = _session(port)
    session.parent.mkdir(exist_ok=True, parents=True)
    key = secrets.token_urlsafe(36)
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("LLAMA_")}
    child_env["LLAMA_API_KEY"] = key
    proc = subprocess.Popen(args, env=child_env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        for _ in range(90):
            if proc.poll() is not None:
                raise RuntimeError(f"reranker exited ({proc.returncode})")
            if _listening(proc.pid, port):
                try:
                    if _get_json(base + "/health", timeout=2).get("status") == "ok":
                        break
                except (OSError, ValueError):
                    pass
            time.sleep(1)
        else:
            raise TimeoutError("reranker did not become ready")
        def verify():
            check_available(guard, window, proc)
        verify()
        # Exclusive creation prevents following a stale link or replacing
        # another session. Publish only after verifying the listener PID.
        with os.fdopen(os.open(session, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump({"pid": proc.pid, "key": key}, stream)
        try:
            yield base + "/v1/rerank", verify
        finally:
            session.unlink(missing_ok=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--port", type=int, default=18098)
    args = parser.parse_args()
    try:
        with serve(require_config(), args.model, args.port) as (endpoint, verify):
            print(f"Ready at {endpoint} (retrieval.day_gpu_port = {args.port})", flush=True)
            while True:
                time.sleep(5)
                verify()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
