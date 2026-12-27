"""Версия пакета одна во всех местах, где её читают люди и клиенты.

В теге v1.0.0-rc3 `pyproject.toml` и `mcp.server_version` остались `1.0.0rc2`:
клиент MCP видел старую версию, а установленный пакет называл себя rc2.
"""
from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _package_version() -> str:
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]["version"]


def _changelog_heading(version: str) -> str:
    """1.0.0rc3 -> 1.0.0-rc3, как озаглавлены разделы CHANGELOG."""
    return re.sub(r"(\d)(a|b|rc)(\d+)$", r"\1-\2\3", version)


class VersionTests(unittest.TestCase):
    def test_example_config_announces_the_package_version(self):
        config = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(str(config["mcp"]["server_version"]), _package_version())

    def test_changelog_has_a_section_for_the_package_version(self):
        headings = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
        self.assertTrue(headings, "в CHANGELOG.md нет разделов")
        self.assertEqual(headings[0], _changelog_heading(_package_version()),
                         "первый раздел CHANGELOG.md должен описывать текущую версию")

    def test_heading_conversion(self):
        self.assertEqual(_changelog_heading("1.0.0rc3"), "1.0.0-rc3")
        self.assertEqual(_changelog_heading("1.0.0"), "1.0.0")


if __name__ == "__main__":
    unittest.main()
