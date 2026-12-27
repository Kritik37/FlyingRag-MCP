"""deploy/asus_service.py: starting over a P2 that lost its listener.

On 2026-12-06 P2 ran on for a day without its listening socket. `start` and
`watchdog` exist for that case, and both failed in it with UnboundLocalError:
a local name in start() hid the function stop(). No process is started here.
"""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("asus_service_under_test", ROOT / "deploy" / "asus_service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = _load()
        self.state = Path(tmp.name)
        self.events: list[str] = []
        self.healthy = {"status": "ok", "pid": 2}
        self.old = SimpleNamespace(pid=1)

        def popen(args, **_):
            self.events.append("start")
            self.args = args
            return SimpleNamespace(poll=lambda: None)

        for name, value in (
                ("STATE", self.state),
                ("verify_source", lambda: {"revision": "abc"}),
                ("health", lambda: self.healthy if "start" in self.events else None),
                ("owner", lambda: None if self.events else self.old),
                ("stop", lambda: self.events.append("stop"))):
            item = patch.object(self.service, name, value)
            item.start()
            self.addCleanup(item.stop)
        for item in (patch.object(self.service.subprocess, "Popen", popen),
                     patch.object(self.service.subprocess, "CREATE_NO_WINDOW", 0, create=True)):
            item.start()
            self.addCleanup(item.stop)

    def test_a_process_without_a_listener_is_stopped_first(self):
        value = self.service.start()
        self.assertEqual(self.events, ["stop", "start"])
        self.assertEqual(value, {**self.healthy, "revision": "abc"})

    def test_the_stop_marker_is_one_that_stop_accepts(self):
        self.service.start()
        process = SimpleNamespace(cmdline=lambda: self.args)
        marker = self.service._stop_marker(process)
        self.assertEqual(marker.parent, self.state)

    def test_nothing_is_stopped_when_nothing_runs(self):
        with patch.object(self.service, "owner", lambda: None):
            self.service.start()
        self.assertEqual(self.events, ["start"])

    def test_status_names_the_lost_listener(self):
        self.assertEqual(self.service.status()["status"], "listener_down")

    def test_a_start_that_never_answers_leaves_its_stop_marker(self):
        with patch.object(self.service, "health", lambda: None), \
                patch.object(self.service.time, "sleep", lambda _: None):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.service.start()
        self.assertEqual(len(list(self.state.glob("graceful-*.stop"))), 1)



class SourceCheckTests(unittest.TestCase):
    """The ancestry check holds where history has the release, and only there."""

    def _verify(self, *, known: bool, descends: bool):
        service = _load()

        def run(args, **_):
            code = {"cat-file": not known, "merge-base": not descends, "diff": True}[args[3]]
            return SimpleNamespace(returncode=int(code))

        with patch.object(service.subprocess, "check_output", lambda *a, **k: "abc\n"), \
                patch.object(service.subprocess, "run", run):
            service.verify_source()

    def test_a_checkout_outside_the_release_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "must descend"):
            self._verify(known=True, descends=False)

    def test_a_repository_without_that_commit_goes_on_to_the_next_check(self):
        with self.assertRaisesRegex(RuntimeError, "Uncommitted"):
            self._verify(known=False, descends=False)


if __name__ == "__main__":
    unittest.main()
