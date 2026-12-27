"""A blank or unreadable scan must not be indexed as a page label (FR-PROD-ASUS-001).

On a machine with Tesseract installed, the local OCR wrapper returns
``## Стр. 1`` and nothing else for a blank page. Before the fix the raster
branch took that label for recognised text and indexed a one-chunk document.
These tests fake such an OCR, so they fail without the fix on any machine,
with or without Tesseract.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]


class _FakePage:
    def get_text(self, *_args, **_kwargs):
        return ""


class _FakeDoc:
    def __init__(self, n=1):
        self.pages = [_FakePage() for _ in range(n)]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __len__(self):
        return len(self.pages)

    def __iter__(self):
        return iter(self.pages)

    def __getitem__(self, item):
        return self.pages[item]


class DropEmptyOcrPagesTests(unittest.TestCase):
    def test_label_only_pages_are_dropped(self):
        from parsers.pdf_vision import _drop_empty_ocr_pages

        self.assertEqual(_drop_empty_ocr_pages("## Стр. 1\n\n"), "")
        self.assertEqual(_drop_empty_ocr_pages("## Стр. 1\n\n  \n\n## Стр. 2\n\n\f"), "")

    def test_pages_with_text_keep_their_labels(self):
        from parsers.pdf_vision import _drop_empty_ocr_pages

        out = _drop_empty_ocr_pages("## Стр. 1\n\n\n\n## Стр. 2\n\nвторая\n\n## Стр. 3\n\nтретья\n")
        self.assertEqual(out, "## Стр. 2\n\nвторая\n\n## Стр. 3\n\nтретья")

    def test_text_without_labels_is_kept(self):
        from parsers.pdf_vision import _drop_empty_ocr_pages

        self.assertEqual(_drop_empty_ocr_pages("OCR TEXT\n"), "OCR TEXT")
        self.assertEqual(_drop_empty_ocr_pages(""), "")
        self.assertEqual(_drop_empty_ocr_pages(None), "")


class BlankRasterPdfTests(unittest.TestCase):
    def _parse(self, ocr_markdown, pages=1):
        from parsers import pdf_vision

        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp, \
             patch.object(pdf_vision.fitz, "open", return_value=_FakeDoc(pages)), \
             patch.object(pdf_vision, "_extract_scanned_pages", return_value=""), \
             patch("parsers.ocr.OCRParser") as ocr_cls:
            ocr_cls.return_value.provider = "tesseract"
            ocr_cls.return_value.parse_pdf.return_value = ocr_markdown
            return pdf_vision.parse(Path(tmp.name))

    def test_blank_scan_is_an_ocr_failure_not_a_document(self):
        parsed = self._parse("## Стр. 1\n\n\f")

        self.assertEqual(parsed.text.strip(), "")
        self.assertEqual(parsed.extra["ocr"]["status"], "failed")
        self.assertEqual(parsed.extra["ocr"]["error_code"], "ocr_produced_no_text")

    def test_scan_with_text_on_some_pages_keeps_that_text(self):
        parsed = self._parse("## Стр. 1\n\n\n\n## Стр. 2\n\nРасход воздуха 120 м3/ч", pages=2)

        self.assertIn("Расход воздуха 120 м3/ч", parsed.text)
        self.assertNotIn("## Стр. 1", parsed.text)
        self.assertEqual(parsed.extra["ocr"]["status"], "ok")
        self.assertEqual(parsed.extra["method"], "ocr_tesseract")


class BlankScanIndexingTests(unittest.TestCase):
    """End to end, with a local OCR that behaves like Tesseract on a blank page."""

    def test_blank_scan_is_skipped_with_zero_chunks_when_local_ocr_is_present(self):
        try:
            import fitz  # noqa: F401
        except Exception:
            self.skipTest("PyMuPDF not installed")
        from tests.test_e2e_contracts import StubServer
        from tests.test_offline_indexing import _NoNetwork, _write_blank_scan

        server = StubServer()
        server.serve_model("Qwen3-Embedding-0.6B-GGUF")
        self.addCleanup(server.stop)

        class _LabelOnlyOcr:
            provider = "tesseract"

            def __init__(self, *_a, **_k):
                pass

            def parse_pdf(self, _path, pages=None):
                return "## Стр. 1\n\n\f"

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            corpus = tmp / "corpus"
            corpus.mkdir()
            _write_blank_scan(corpus / "scan.pdf")

            cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
            cfg["storage"]["lancedb_path"] = str(tmp / "lancedb")
            cfg["storage"]["metadata_db"] = str(tmp / "metadata.db")
            cfg["lemonade"]["base_url"] = server.base
            cfg.setdefault("indexing", {})["batch_cooldown_sec"] = 0
            cfg["indexing"].setdefault("thermal_control", {})["enabled"] = False
            cfg.pop("rules_extraction", None)
            cfg.pop("vision_ocr", None)
            config_path = tmp / "config.yaml"
            config_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

            from embedder.client import _DEFAULT_PROVIDER

            env = {"FLYING_RAG_CONFIG": str(config_path), "FLYING_RAG_HOME": str(tmp)}
            with patch.dict(os.environ, env), \
                    patch.object(_DEFAULT_PROVIDER, "url", f"{server.base}/embeddings"), \
                    patch.object(_DEFAULT_PROVIDER, "model", "Qwen3-Embedding-0.6B-GGUF"), \
                    patch("parsers.ocr.OCRParser", _LabelOnlyOcr), \
                    patch.object(sys, "argv", ["indexer.py", str(corpus), "--force"]), \
                    _NoNetwork():
                import indexer

                try:
                    indexer.main()
                except SystemExit as exit_:
                    self.assertIn(exit_.code, (0, None), f"indexer exited with {exit_.code}")

            from storage.metadata_db import list_files

            files = {Path(r["source_path"]).name: r for r in list_files(tmp / "metadata.db")}

        self.assertEqual(files["scan.pdf"]["status"], "skipped_ocr_failed")
        self.assertEqual(files["scan.pdf"]["chunk_count"], 0)
        self.assertEqual(files["scan.pdf"]["ocr_method"], "none; vision_ocr=off")


if __name__ == "__main__":
    unittest.main()
