"""Plan item 19: every tool answers with one declared shape."""
import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator, validate

from rag_server import server, tools
from rag_server.output_shape import LIST_TOOLS, output_schema, structured

RESULT = {"file_name": "СП 7.13130.pdf", "source_path": "D:/НТД/СП 7.13130.pdf",
          "doc_id": "d1", "section": "Пункт 7.2", "quote": "7.2 Системы…", "score": 0.87,
          "match_quality": "strong"}
BLOCKED = {"error": "Норма не найдена", "error_code": "norm_not_found",
           "status": "blocked", "action": "Проверьте обозначение."}


def call_v2(name, arguments, dispatched):
    params = SimpleNamespace(name=name, arguments=arguments)
    with patch.object(server, "_dispatch", return_value=dispatched):
        return asyncio.run(server.handle_v2_call_tool(None, params))


class DeclaredSchemaTests(unittest.TestCase):
    def test_every_tool_declares_a_valid_object_schema(self):
        for d in tools.get_tool_definitions():
            with self.subTest(tool=d["name"]):
                schema = d["outputSchema"]
                Draft202012Validator.check_schema(schema)
                self.assertEqual(schema["type"], "object")

    def test_list_tools_always_carry_results(self):
        for name in LIST_TOOLS:
            self.assertEqual(output_schema(name)["required"], ["results"])

    def test_v2_listing_publishes_the_schema(self):
        listed = asyncio.run(server.handle_list_tools(None, None)).tools
        search = next(t for t in listed if t.name == "search_documents")
        self.assertEqual(search.output_schema["required"], ["results"])


class OneShapeTests(unittest.TestCase):
    def check(self, name, raw):
        answer = structured(name, raw)
        validate(answer, output_schema(name))
        return answer

    def test_the_four_old_search_shapes_become_one(self):
        self.assertEqual(self.check("search_documents", [RESULT]), {"results": [RESULT]})
        visual = self.check("search_documents", {"results": [RESULT], "visual": [{"page": 1}]})
        self.assertEqual(visual["visual"], [{"page": 1}])
        debug = self.check("search_documents", {"query": "q", "results": [RESULT], "debug": {"status": "ok"}})
        self.assertEqual(debug["debug"], {"status": "ok"})
        blocked = self.check("search_documents", [BLOCKED])
        self.assertEqual(blocked, {**BLOCKED, "results": []})

    def test_nothing_found_is_an_empty_list(self):
        self.assertEqual(self.check("search_documents", []), {"results": []})

    def test_absent_norm_reports_no_match_in_both_response_modes(self):
        query = "Требования СП 999.99999.2099"
        absent = SimpleNamespace(
            status="norm_absent_from_corpus",
            target=SimpleNamespace(raw_match="СП 999.99999.2099"),
        )
        registry = SimpleNamespace(resolve_all=lambda query: SimpleNamespace(
            overall_status="norm_not_found", resolutions=[absent],
        ))
        with patch.object(tools, "_db_paths", return_value=(Path("lance"), Path("meta.db"))), \
             patch("storage.metadata_db.get_corpus_generation", return_value=0), \
             patch.object(tools, "_cfg", return_value={}), \
             patch("storage.semantic_cache.SemanticCache"), \
             patch("rag_server.norm_resolver.get_norm_registry", return_value=registry):
            ordinary = self.check("search_documents", tools.search_documents(query))
            debug = self.check("search_documents", tools.search_documents(query, debug=True))

        compact_notice = ordinary["results"][0]
        self.assertEqual(compact_notice["status"], "norm_not_found")
        self.assertEqual(compact_notice["match_quality"], "none")
        self.assertEqual(debug["results"], [])
        self.assertEqual(debug["status"], "norm_not_found")
        self.assertEqual(debug["match_quality"], "none")
        self.assertEqual(debug["debug"]["match_quality"], "none")

    def test_a_result_that_mentions_an_error_word_is_still_a_result(self):
        item = dict(RESULT, error="")
        self.assertEqual(self.check("search_documents", [item]), {"results": [item]})

    def test_an_error_object_from_a_list_tool_gets_empty_results(self):
        err = {"error": "x", "error_code": "tool_failed", "status": "error", "action": "y"}
        self.assertEqual(self.check("graph_neighbors", err), {**err, "results": []})

    def test_object_tools_keep_their_object(self):
        table = {"matched": True, "columns": ["a"], "rows": [], "total_rows": 0, "truncated": False}
        self.assertIs(structured("get_table", table), table)
        validate(table, output_schema("get_table"))


class TransportTests(unittest.TestCase):
    def test_v2_returns_structured_content_and_the_same_text(self):
        result = call_v2("search_documents", {"query": "q"}, [RESULT])
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, {"results": [RESULT]})
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)

    def test_v2_blocked_answer_is_an_error_with_empty_results(self):
        result = call_v2("search_documents", {"query": "СП 99.999"}, [BLOCKED])
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content["results"], [])
        self.assertEqual(result.structured_content["error_code"], "norm_not_found")


if __name__ == "__main__":
    unittest.main()
