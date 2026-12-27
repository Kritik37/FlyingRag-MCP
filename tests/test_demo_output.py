"""The demo prints its answer even where the console cannot show Cyrillic."""
from __future__ import annotations

import io
import json
import unittest

from rag_server.demo import _print_json


class DemoOutputTests(unittest.TestCase):
    def _print(self, encoding: str) -> str:
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding=encoding)
        _print_json({"answer": "Насосная в помещении Лазурь"}, stream)
        stream.flush()
        return raw.getvalue().decode(encoding)

    def test_a_cp1252_console_gets_escaped_json(self):
        text = self._print("cp1252")
        self.assertEqual(json.loads(text)["answer"], "Насосная в помещении Лазурь")
        self.assertIn("\\u041d", text)

    def test_a_utf8_console_gets_readable_cyrillic(self):
        text = self._print("utf-8")
        self.assertIn("Лазурь", text)
        self.assertEqual(json.loads(text)["answer"], "Насосная в помещении Лазурь")


if __name__ == "__main__":
    unittest.main()
