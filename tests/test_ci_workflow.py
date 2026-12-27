"""The CI workflow runs the cheap matrix by default and macOS only on demand.

GitHub evaluates the matrix expressions itself; this test reads them and
checks which systems each run gets, so a careless edit that puts macOS back
on every pull request is caught before it spends the minutes.
"""

import json
import re
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
DOCS_ONLY = ["docs/**", "**/*.md", "golden/**", "reports/**"]
MATRIX_EXPR = re.compile(
    r"^\$\{\{ fromJSON\(inputs\.macos && '(?P<full>\[.*?\])' \|\| '(?P<short>\[.*?\])'\) \}\}$"
)
EVERYTHING = ["windows-latest", "ubuntu-latest", "macos-latest"]


def _load():
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = data.get("on", data.get(True))
    return data, triggers


def _systems(job, macos_ticked):
    """Systems for a run; `inputs.macos` is empty unless a manual run ticks it."""
    expr = job["strategy"]["matrix"]["os"]
    match = MATRIX_EXPR.match(expr)
    if not match:
        raise AssertionError(f"unexpected matrix expression: {expr}")
    return json.loads(match.group("full" if macos_ticked else "short"))


class CiWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.data, self.triggers = _load()
        self.jobs = self.data["jobs"]

    def test_push_runs_only_on_the_integration_branches_and_tags(self):
        push = self.triggers["push"]
        self.assertEqual(push["branches"], ["main", "asus/unified-p2"])
        self.assertEqual(push["tags"], ["v*"])
        self.assertIn("pull_request", self.triggers)

    def test_manual_run_offers_macos_unticked(self):
        macos = self.triggers["workflow_dispatch"]["inputs"]["macos"]
        self.assertEqual(macos["type"], "boolean")
        self.assertIs(macos["default"], False)

    def test_documentation_only_changes_do_not_run(self):
        self.assertEqual(self.triggers["pull_request"]["paths-ignore"], DOCS_ONLY)
        self.assertEqual(self.triggers["push"]["paths-ignore"], DOCS_ONLY)

    def test_newer_run_on_the_same_branch_cancels_the_older(self):
        concurrency = self.data["concurrency"]
        self.assertTrue(concurrency["cancel-in-progress"])
        self.assertIn("github.head_ref || github.ref", concurrency["group"])

    def test_default_runs_skip_macos_and_install_only_on_windows(self):
        self.assertEqual(
            _systems(self.jobs["tests"], False), ["windows-latest", "ubuntu-latest"]
        )
        self.assertEqual(_systems(self.jobs["install-unicode-path"], False), ["windows-latest"])
        self.assertEqual(self.jobs["tests"]["strategy"]["matrix"]["python"], ["3.12", "3.13"])

    def test_ticking_macos_runs_everything(self):
        self.assertEqual(_systems(self.jobs["tests"], True), EVERYTHING)
        self.assertEqual(_systems(self.jobs["install-unicode-path"], True), EVERYTHING)


if __name__ == "__main__":
    unittest.main()
