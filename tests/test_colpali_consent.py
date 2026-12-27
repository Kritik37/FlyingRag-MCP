"""An external visual backend runs only with explicit consent.

With colpali.enabled and backend: api, every PDF the indexer touched had its
pages rendered and sent to the provider — project drawings included. What kept
them in was an HTTP 451 from the provider, not the server. Sending documents
to a third party is now a setting of its own, colpali.allow_external, and
without it nothing leaves the machine.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from embedder import colpali


def _boom(*_a, **_kw):
    raise AssertionError("a request to the external provider was made")


class ConsentTests(unittest.TestCase):
    API = {"enabled": True, "backend": "api", "api_provider": "jina",
           "late_interaction": True, "api_key": "test"}

    def _with(self, cfg):
        return mock.patch.object(colpali, "_cfg", return_value=cfg)

    def test_indexing_sends_nothing_without_consent(self):
        with self._with(dict(self.API)), \
                mock.patch.object(colpali, "_render_pages", side_effect=_boom), \
                mock.patch.object(colpali, "_jina_multivec", side_effect=_boom), \
                mock.patch.object(colpali, "_jina_embed", side_effect=_boom):
            self.assertEqual(colpali.maybe_index_visual(Path("drawing.pdf")), 0)

    def test_visual_search_sends_nothing_without_consent(self):
        with self._with(dict(self.API)), \
                mock.patch.object(colpali, "_jina_multivec", side_effect=_boom), \
                mock.patch.object(colpali, "_jina_embed", side_effect=_boom):
            self.assertEqual(colpali.search_visual("план вентиляции"), [])

    def test_consent_lets_the_external_backend_run(self):
        cfg = dict(self.API, allow_external=True)
        with self._with(cfg):
            self.assertTrue(colpali.external_allowed(cfg))

    def test_a_boolean_off_does_not_switch_colpali_on(self):
        with self._with({"enabled": True, "backend": False}):
            self.assertFalse(colpali.is_enabled())

    def test_an_external_backend_in_capitals_still_needs_consent(self):
        cfg = dict(self.API, backend=" API ")
        self.assertFalse(colpali.external_allowed(cfg))
        with self._with(cfg):
            self.assertFalse(colpali.is_enabled())

    def test_the_example_config_keeps_the_visual_channel_off(self):
        import yaml
        root = Path(__file__).resolve().parent.parent
        cfg = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        section = cfg["colpali"]
        self.assertFalse(section["enabled"])
        self.assertEqual(section["backend"], "off")
        self.assertIs(section["allow_external"], False)

    def test_a_local_backend_needs_no_consent(self):
        self.assertTrue(colpali.external_allowed({"backend": "local"}))


class BackendNameTests(unittest.TestCase):
    """YAML reads a bare `off` as False; that must not count as a backend."""

    def test_a_boolean_off_is_off(self):
        from config_loader import backend_name

        self.assertEqual(backend_name({"backend": False}), "off")
        self.assertEqual(backend_name({}), "off")
        self.assertEqual(backend_name({"backend": " API "}), "api")

    def test_hyde_stays_off_when_enabled_with_backend_off(self):
        from rag_server import hyde

        with mock.patch.object(hyde, "_hyde_cfg",
                               return_value={"enabled": True, "backend": False}):
            self.assertFalse(hyde.is_enabled())


    def test_enabled_written_as_the_string_false_is_off(self):
        from rag_server import hyde

        with mock.patch.object(colpali, "_cfg",
                               return_value={"enabled": "false", "backend": "local"}):
            self.assertFalse(colpali.is_enabled())
        with mock.patch.object(hyde, "_hyde_cfg",
                               return_value={"enabled": "false", "backend": "local"}):
            self.assertFalse(hyde.is_enabled())


class HydeConsentTests(unittest.TestCase):
    def _generate(self, cfg):
        from rag_server import hyde

        with mock.patch.object(hyde, "_hyde_cfg", return_value=cfg), \
                mock.patch.object(hyde, "_chat", return_value="абзац") as chat, \
                mock.patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            enabled = hyde.is_enabled()
            out = hyde.generate_hypothetical("расход воздуха")
        return enabled, out, chat

    def test_an_outside_provider_gets_nothing_without_consent(self):
        enabled, out, chat = self._generate({"enabled": True, "backend": "api"})
        self.assertFalse(enabled)
        self.assertIsNone(out)
        chat.assert_not_called()

    def test_with_consent_the_provider_is_called(self):
        enabled, out, chat = self._generate(
            {"enabled": True, "backend": "api", "allow_external": True})
        self.assertTrue(enabled)
        self.assertEqual(out, "абзац")
        self.assertTrue(chat.call_args.args[0].startswith("https://openrouter.ai"))

    def test_a_local_model_needs_no_consent(self):
        enabled, out, chat = self._generate({"enabled": True, "backend": "npu"})
        self.assertTrue(enabled)
        self.assertEqual(out, "абзац")

    def test_a_remote_address_for_the_local_backend_needs_consent(self):
        enabled, out, chat = self._generate(
            {"enabled": True, "backend": "npu", "base_url": "http://192.0.2.10:13305/api/v1"})
        self.assertFalse(enabled)
        chat.assert_not_called()

    def test_enabled_written_as_the_string_false_sends_nothing(self):
        enabled, out, chat = self._generate(
            {"enabled": "false", "backend": "api", "allow_external": True})
        self.assertIsNone(out)
        chat.assert_not_called()

    def test_the_section_comes_from_the_runtime_config(self):
        import os
        import tempfile
        from pathlib import Path
        from rag_server import hyde

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.yaml"
            cfg.write_text("hyde:\n  enabled: true\n  backend: npu\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"FLYING_RAG_CONFIG": str(cfg)}):
                self.assertEqual(hyde._hyde_cfg().get("backend"), "npu")

    def test_the_example_config_leaves_it_off(self):
        import yaml
        from pathlib import Path
        from rag_server import hyde

        root = Path(__file__).resolve().parent.parent
        cfg = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        with mock.patch.object(hyde, "_hyde_cfg", return_value=cfg["hyde"]):
            self.assertFalse(hyde.is_enabled())


class FlagTests(unittest.TestCase):
    def test_only_plain_yes_values_are_on(self):
        from config_loader import flag

        for value in (True, 1, "true", " Yes ", "on", "1"):
            self.assertTrue(flag({"k": value}, "k"), value)
        for value in (False, 0, None, "", "false", "no", "off", "0", "maybe", []):
            self.assertFalse(flag({"k": value}, "k"), value)
        self.assertFalse(flag({}, "k"))
        self.assertFalse(flag(None, "k"))

if __name__ == "__main__":
    unittest.main()
