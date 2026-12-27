from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rag_server import day_reranker as day


class DayRerankerTests(unittest.TestCase):
    def test_only_the_owned_listener_receives_the_short_lived_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(day, "home", return_value=Path(tmp)):
            file = Path(tmp) / "bge-reranker-v2-m3-q8_0.gguf"
            file.touch()
            cfg = {"indexing": {"night_window": False},
                   "embedder": {"night_gpu": {"server": str(file)}}}
            with (patch.object(day.NightGpuEmbedder, "gpu_busy_reason", return_value=""),
                  patch.object(day.subprocess, "Popen") as start,
                  patch.object(day, "_listening", return_value=True) as owned,
                  patch.object(day.socket, "socket"),
                  patch.object(day, "_get_json", return_value={"status": "ok"})):
                child = start.return_value
                child.pid = 42
                child.poll.return_value = None
                with day.serve(cfg, file, 18098) as (endpoint, verify):
                    verify()
                    url, headers = day.local_session(18098)
                    self.assertEqual(url, endpoint)
                    key = start.call_args.kwargs["env"]["LLAMA_API_KEY"]
                    self.assertNotIn(key, str(start.call_args.args))
                    self.assertEqual(headers["Authorization"], "Bearer " + key)
                    owned.return_value = False
                    with self.assertRaises(RuntimeError):
                        day.local_session(18098)
                self.assertFalse(day._session(18098).exists())
                child.terminate.assert_called_once()

    def test_only_local_nonproduction_port(self):
        for port in (0, 80, 38093, 65536):
            with self.assertRaises(ValueError):
                day.command(Path("server"), Path("model"), port)
        args = day.command(Path("server"), Path("model"), 18098)
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertIn("--reranking", args)
        self.assertNotIn("--embeddings", args)

    def test_indexing_window_and_foreign_gpu_block_launch(self):
        guard = Mock()
        guard.gpu_busy_reason.return_value = "other GPU process"
        with self.assertRaisesRegex(RuntimeError, "night window"):
            day.check_available(guard, (0, 24))
        guard.gpu_busy_reason.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "other GPU"):
            day.check_available(guard, None)
        guard.gpu_busy_reason.assert_called_once_with(own_pid=None, strict=True)

    def test_failed_listener_ownership_check_releases_only_our_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "bge-reranker-v2-m3-q8_0.gguf"
            file.touch()
            cfg = {"indexing": {"night_window": False},
                   "embedder": {"night_gpu": {"server": str(file)}}}
            with (patch.object(day, "home", return_value=Path(tmp)),
                  patch.object(day.NightGpuEmbedder, "gpu_busy_reason", return_value=""),
                  patch.object(day.subprocess, "Popen") as start,
                  patch.object(day.psutil, "Process") as process,
                  patch.object(day.socket, "socket"), patch.object(day.time, "sleep"),
                  patch.object(day, "_get_json") as get):
                child = start.return_value
                child.poll.return_value = None
                process.return_value.net_connections.return_value = []
                with self.assertRaises(TimeoutError), day.serve(cfg, file, 18098):
                    self.fail("no owned listener")
                get.assert_not_called()
                child.terminate.assert_called_once()
                child.wait.assert_called_once()
