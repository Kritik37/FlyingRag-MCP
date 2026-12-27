"""What the persistent service (P2) sends back for a tool answer.

P2 serves the compact format. Before, only S2 listed outputSchema and
returned structuredContent, so on the production transport an agent saw
neither (plan item 19). The packing was also inside serve_persistent and
had no test.
"""
from __future__ import annotations

import json
import unittest

from jsonschema.validators import validator_for

from rag_server.output_shape import output_schema
from rag_server.persistent_service import pack_result

HIT = {"file_name": "СП 60.13330.2020.pdf", "source_path": "C:/НТД/СП 60.13330.2020.pdf",
       "norm": "СП 60.13330.2020", "clause": "7.1.1", "page": 12, "verbatim": True,
       "quote": "Расход наружного воздуха следует определять…", "score": 0.912}


def _validator(name):
    schema = output_schema(name)
    return validator_for(schema)(schema)


def _wire(result):
    return result.model_dump(by_alias=True, exclude_none=True, mode="json")


class PackTests(unittest.TestCase):
    def test_compact_sends_structured_content_and_the_same_json_as_text(self):
        wire = _wire(pack_result("search_documents", [HIT], "compact",
                                 _validator("search_documents")))
        self.assertEqual(wire["structuredContent"], {"results": [HIT]})
        text = wire["content"][0]["text"]
        self.assertEqual(json.loads(text), wire["structuredContent"])
        self.assertNotIn("\n", text)
        self.assertNotIn(", ", text.replace("…", ""))
        self.assertFalse(wire["isError"])

    def test_s1_indents_the_text(self):
        wire = _wire(pack_result("search_documents", [HIT], "S1",
                                 _validator("search_documents")))
        self.assertIn("\n  ", wire["content"][0]["text"])
        self.assertEqual(wire["structuredContent"], {"results": [HIT]})

    def test_s2_sends_only_the_structured_answer(self):
        wire = _wire(pack_result("search_documents", [HIT], "S2",
                                 _validator("search_documents")))
        self.assertEqual(wire["content"], [])
        self.assertEqual(wire["structuredContent"], {"results": [HIT]})

    def test_an_error_keeps_its_code_and_is_flagged(self):
        err = [{"error": "Поиск по коллекции Л.Е.С. в Qdrant выключен.", "error_code": "les_disabled",
                "status": "blocked", "action": "Включите les_integration.enabled."}]
        wire = _wire(pack_result("search_documents", err, "compact",
                                 _validator("search_documents"), is_error=True))
        self.assertTrue(wire["isError"])
        self.assertEqual(wire["structuredContent"]["error_code"], "les_disabled")
        self.assertEqual(wire["structuredContent"]["results"], [])

    def test_an_object_tool_keeps_its_dict(self):
        out = {"status": "VERIFIED", "total": 42.5, "unit": "м"}
        wire = _wire(pack_result("sum_table_values", out, "compact",
                                 _validator("sum_table_values")))
        self.assertEqual(wire["structuredContent"], out)

    def test_an_answer_off_its_schema_goes_as_text_alone(self):
        strict = {"type": "object", "required": ["never_there"]}
        with self.assertLogs("flying_rag.persistent", level="WARNING"):
            wire = _wire(pack_result("search_documents", [HIT], "S2",
                                     validator_for(strict)(strict)))
        self.assertNotIn("structuredContent", wire)
        self.assertEqual(json.loads(wire["content"][0]["text"]), {"results": [HIT]})


if __name__ == "__main__":
    unittest.main()
