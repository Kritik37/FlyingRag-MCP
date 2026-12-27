"""The contract that is frozen with 1.0: errors an agent can act on, and answers
that hold what their outputSchema names.

Criteria 6 and 7 of docs/PRODUCTION_PLAN.md.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import yaml
from jsonschema import Draft202012Validator, validate

from rag_server import persistent_service, server, table_query, tools
from rag_server.output_shape import LIST_TOOLS, output_schema

ALL_TOOLS = {d["name"] for d in tools.get_tool_definitions()}
READER_TOOLS = ALL_TOOLS - tools.ADMIN_TOOLS
ERROR_FIELDS = {"error", "error_code", "status", "action"}
SECRET = "C:/private/token-value-7"


def over_stdio(name: str, arguments: dict) -> dict:
    """The answer of the stdio handler, in the names the client reads."""
    result = asyncio.run(server.handle_v2_call_tool(None, SimpleNamespace(name=name, arguments=arguments)))
    return result.model_dump(by_alias=True, exclude_none=True, mode="json")


class Service:
    """The real HTTP service on a free port, without a store or a model."""

    def __init__(self, fmt: str = "compact"):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        state = Path(self._tmp.name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self._stop = state / "stop"
        self._patches = [
            # The lock is Windows-only and the store is not needed here.
            patch.object(persistent_service, "acquire_singleton_lock",
                         return_value=SimpleNamespace(close=lambda: None)),
            patch.object(persistent_service, "load_or_create_canonical_tokens",
                         return_value=("read-token", "admin-token", "test")),
            patch("storage.fts_index.require_fts_index"),
            patch("main.init_storage"), patch("main.warmup"),
            patch("config_loader.require_config",
                  return_value={"storage": {"lancedb_path": str(state / "lance"),
                                            "metadata_db": str(state / "metadata.db")}}),
        ]
        for item in self._patches:
            item.start()
        self._thread = threading.Thread(target=persistent_service.serve_persistent, kwargs={
            "port": self.port, "fmt": fmt, "state_dir": state, "stop_file": self._stop}, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self.port}"
        # trust_env off: a proxy of this machine must not see loopback calls.
        self.client = httpx.Client(trust_env=False, timeout=60,
                                   headers={"Authorization": "Bearer admin-token"})
        deadline = time.monotonic() + 60
        while True:
            try:
                if self.client.get(f"{self.url}/health").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise AssertionError("the HTTP service did not start")
            time.sleep(0.05)

    def call(self, name: str, arguments: dict) -> dict:
        reply = self.client.post(
            f"{self.url}/mcp",
            headers={"Accept": "application/json, text/event-stream", "Origin": self.url},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}})
        reply.raise_for_status()
        return reply.json()["result"]

    def close(self) -> None:
        self._stop.touch()
        self._thread.join(timeout=30)
        self.client.close()
        for item in self._patches:
            item.stop()
        self._tmp.cleanup()


class ArgumentErrorTests(unittest.TestCase):
    """A call the schema refuses names the argument, on both transports alike."""

    MISSING = {name: d["inputSchema"]["required"]
               for name, d in ((d["name"], d) for d in tools.get_tool_definitions())
               if d["inputSchema"].get("required")}
    # tool, arguments, the argument at fault, words that say what was expected
    INVALID = [
        ("search_documents", {"query": "x", "top_k": SECRET}, "top_k", "a number"),
        ("search_documents", {"query": "x", "detail": SECRET}, "detail", "brief, full"),
        ("search_documents", {"query": "x", "rerank": SECRET}, "rerank", "true or false or null"),
        ("search_documents", {"query": [SECRET]}, "query", "a string"),
        ("list_indexed", {"limit": SECRET}, "limit", "a number"),
        ("find_occurrences", {"text": "abc", "offset": SECRET}, "offset", "a number"),
        ("locate_quote", {"quote": {"text": SECRET}}, "quote", "a string"),
        ("get_table", {"source_like": "a", "max_rows": SECRET}, "max_rows", "a number"),
        ("sum_table_values", {"subject": 5}, "subject", "a string"),
        ("sum_table_values", {"subject": "x", "op": SECRET}, "op", "sum, count"),
        ("extract_structured_values", {"label": "a", "max_rows": SECRET}, "max_rows", "a number"),
        ("search_drawings", {"query": "x", "top_k": SECRET}, "top_k", "a number"),
        ("search_rules", {"query": "x", "limit": SECRET}, "limit", "a number"),
        ("graph_neighbors", {"doc_id": 5}, "doc_id", "a string"),
        ("reindex_path", {"path": "x", "force": SECRET}, "force", "true or false"),
        ("reindex_status", {"limit": SECRET}, "limit", "a number"),
    ]

    @classmethod
    def setUpClass(cls):
        cls.service = Service()
        cls.addClassCleanup(cls.service.close)

    def both(self, name, arguments) -> list[tuple[dict, dict]]:
        """(wire, answer) from each transport, after the checks every refusal passes."""
        out = []
        for transport, call in (("stdio", over_stdio), ("http", self.service.call)):
            with self.subTest(tool=name, transport=transport):
                wire = call(name, arguments)
                self.assertTrue(wire["isError"])
                answer = wire["structuredContent"]
                self.assertEqual(json.loads(wire["content"][0]["text"]), answer)
                self.assertLessEqual(ERROR_FIELDS, answer.keys())
                self.assertEqual(answer["status"], "error")
                if name in LIST_TOOLS:
                    self.assertEqual(answer["results"], [])
                validate(answer, output_schema(name))
                out.append((wire, answer))
        self.assertEqual(len(out), 2, name)
        return out

    def test_the_cases_cover_every_tool(self):
        self.assertEqual(ALL_TOOLS, {case[0] for case in self.INVALID})

    def test_a_missing_argument_is_named(self):
        for name, required in self.MISSING.items():
            for _, answer in self.both(name, {}):
                self.assertEqual(answer["error_code"], "missing_argument")
                for argument in required:
                    self.assertIn(argument, answer["error"])
                    self.assertIn(argument, answer["action"])

    def test_a_wrong_type_or_value_is_named_and_not_repeated(self):
        for name, arguments, argument, expected in self.INVALID:
            for wire, answer in self.both(name, arguments):
                self.assertEqual(answer["error_code"], "invalid_argument")
                self.assertIn(argument, answer["error"])
                self.assertIn(expected, answer["error"])
                self.assertIn(argument, answer["action"])
                self.assertNotIn(SECRET, json.dumps(wire, ensure_ascii=False))

    def test_both_transports_give_the_same_answer(self):
        for name, arguments, *_ in self.INVALID:
            with self.subTest(tool=name):
                self.assertEqual(over_stdio(name, arguments)["structuredContent"],
                                 self.service.call(name, arguments)["structuredContent"])

    def test_the_limits_of_the_service_name_the_argument_too(self):
        for arguments, argument in (({"query": "x", "top_k": 51}, "top_k"),
                                    ({"query": "x" * 8193}, "query")):
            wire = self.service.call("search_documents", arguments)
            self.assertTrue(wire["isError"])
            answer = wire["structuredContent"]
            self.assertEqual(answer["error_code"], "invalid_argument")
            self.assertIn(argument, answer["error"])
            self.assertEqual(answer["results"], [])

    def test_an_error_is_readable_as_text_in_the_structured_only_format(self):
        failed = persistent_service.pack_result(
            "search_documents", server.validate_arguments("search_documents", {}), "S2", is_error=True)
        self.assertIn("query", failed.content[0].text)
        self.assertEqual(failed.structured_content["error_code"], "missing_argument")


class ExecutionErrorTests(unittest.TestCase):
    """Every tool can fail while it runs; the agent has to see what to fix."""

    # tool, arguments, a word of the error that tells what is wrong. The
    # metadata database of this store is not a database.
    CASES = {
        "search_documents": ({"query": "вентиляция"}, "реестр документов"),
        "list_indexed": ({}, "database"),
        "find_occurrences": ({"text": "ab"}, "at least 3 characters"),
        "locate_quote": ({"quote": "расход воздуха"}, "source_path or file_name"),
        "get_table": ({"source_like": " "}, "source_like"),
        "sum_table_values": ({"subject": " "}, "subject"),
        "extract_structured_values": ({"label": " "}, "label"),
        "search_drawings": ({"query": "схема"}, "visual index"),
        "search_rules": ({"query": "скорость"}, "database"),
        "graph_neighbors": ({"doc_id": "d1"}, "database"),
        "reindex_path": ({"path": "/no/such/folder"}, "path must be an existing file or folder"),
        "reindex_status": ({"job_id": "none"}, "database"),
    }

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / "metadata.db").write_text("not a database " * 100, encoding="utf-8")
        config = home / "config.yaml"
        config.write_text(yaml.safe_dump({
            "storage": {"lancedb_path": str(home / "lance"), "metadata_db": str(home / "metadata.db")},
            "mcp": {"tool_set": "full"}, "watched_folders": [str(home)],
        }), encoding="utf-8")
        env = patch.dict(os.environ, {"FLYING_RAG_CONFIG": str(config), "FLYING_RAG_HOME": str(home)})
        env.start()
        cls.addClassCleanup(env.stop)

    def test_the_cases_cover_every_tool(self):
        self.assertEqual(ALL_TOOLS, set(self.CASES))

    def test_a_failed_call_says_what_to_fix(self):
        for name, (arguments, telling) in self.CASES.items():
            with self.subTest(tool=name), \
                    patch("embedder.colpali.is_enabled", side_effect=RuntimeError("visual index is locked")):
                wire = over_stdio(name, arguments)
                self.assertTrue(wire["isError"], wire)
                answer = wire["structuredContent"]
                self.assertLessEqual(ERROR_FIELDS, answer.keys())
                self.assertIn(telling, answer["error"])
                self.assertNotEqual(answer["error"], "internal_error")
                self.assertTrue(answer["error_code"])
                self.assertGreater(len(answer["action"]), 10)
                if name in LIST_TOOLS:
                    self.assertEqual(answer["results"], [])
                validate(answer, output_schema(name))

    def test_a_quote_without_a_document_keeps_its_old_fields(self):
        answer = over_stdio("locate_quote", {"quote": "x"})["structuredContent"]
        self.assertEqual((answer["status"], answer["pages"]), ("no_document_given", []))


def _write_pdf(path: Path, pages: list[str]) -> None:
    import fitz

    with fitz.open() as doc:
        for text in pages:
            doc.new_page().insert_text((50, 70), text, fontname="helv", fontsize=11)
        doc.save(str(path))


def _write_sheet(path: Path, sheets: list[list[list]]) -> None:
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for number, rows in enumerate(sheets, 1):
        sheet = book.create_sheet(f"Лист{number}")
        for row in rows:
            sheet.append(row)
    book.save(str(path))


HEADER = ["Поз.", "Наименование", "Марка", "Ед. изм.", "Кол-во"]
NORM = "СП 999.1325800.2099"


class LiveAnswerTests(unittest.TestCase):
    """Real answers, over stdio, from a store the real indexer built.

    A schema open to extra fields accepts any answer, so validation alone does
    not notice a field nobody returns: `list_indexed` promised `total` and
    `locate_quote` promised `found`. The last test compares the names.
    """

    @classmethod
    def setUpClass(cls):
        from tests._demo_home import DemoHome

        cls.home = home = DemoHome(mcp={"server_name": "flying-rag", "tool_set": "full"})
        cls.addClassCleanup(home.close)
        folder = home.folder
        _write_sheet(folder / "ventilation.xlsx", [
            [HEADER,
             ["Вентиляция", None, None, None, None],
             ["1", "Клапан Ветерок", "КВ-1", "шт", 3],
             ["2", "Клапан Ветерок", "КВ-2", "шт", 4],
             ["3", "Кабель Маяк", "КМ-1", "м", 10],
             ["4", "Кабель Маяк", "КМ-2", "шт", 2]],
            [["Поз.", "Помещение", "Кол-во"], ["1", "Лазурь", 5], ["2", "Ветер", 6]],
        ])
        _write_pdf(folder / "manual.pdf", [
            "Zephyr unit manual. Contents of the first page.",
            "The zephyr damper is inspected twice a year by the duty engineer of the lighthouse pavilion."])
        (folder / "blank.xlsx").write_bytes(b"not a workbook")
        (folder / f"{NORM} Демонстрационные правила.txt").write_text(
            "7.1 Скорость воздуха в воздуховодах павильона Маяк не более 5 м/с.\n\n"
            "7.2 Клапаны павильона Маяк осматривают два раза в год.\n", encoding="utf-8")
        (folder / "sheet.txt").write_text(
            "П1-АБВ-01-02\nРасход воздуха 120 м3/ч\nПотеря давления 35 Па\n", encoding="utf-8")
        (folder / "loose.txt").write_text("Температура притока 18 %\n", encoding="utf-8")
        home.index()
        with sqlite3.connect(home.meta) as db:
            paths = {Path(p).name: p for (p,) in db.execute("SELECT source_path FROM files")}
            # What the indexer does not make from these files: a second edge of
            # the graph and an extracted rule.
            cls.doc_id = "d1"
            db.execute("CREATE TABLE IF NOT EXISTS doc_edges (doc_id_a TEXT, doc_id_b TEXT, similarity REAL)")
        db.close()
        manual = paths["manual.pdf"]
        quote = "zephyr damper is inspected twice a year by the duty engineer"
        search = "search_documents"
        cls.calls = {
            search: [
                {"query": "Где находится насосная павильона Маяк?"},
                {"query": "Где находится насосная павильона Маяк?", "detail": "full"},
                {"query": quote, "include_visual": True},
                {"query": "насосная павильона Маяк", "debug": True},
                {"query": f"{NORM} п. 7.2 осмотр клапанов"},
                {"query": f"{NORM} п. 9.9 осмотр клапанов"},
                {"query": "qwertyuiop zxcvbnm"},
                {"query": "павильон", "folder_filter": "no-such-folder"},
            ],
            "list_indexed": [{}, {"limit": 1}, {"folder_filter": "no-such-folder"}],
            "find_occurrences": [{"text": "Маяк", "limit": 1}, {"text": "нетакогослова"}],
            "locate_quote": [
                {"quote": quote, "source_path": manual},
                {"quote": "совсем другой текст которого нет", "file_name": "manual.pdf"},
                {"quote": "Насосная", "file_name": "pavilion.txt"},
                {"quote": "Насосная", "file_name": "absent.pdf"}],
            "get_table": [
                {"source_like": "ventilation", "group_by": "марка"},
                {"source_like": "ventilation", "max_rows": 1},
                {"source_like": "blank.xlsx"},
                {"source_like": "no-such-file"}],
            "sum_table_values": [
                {"subject": "клапан ветерок", "source_like": "ventilation"},
                {"subject": "кабель маяк", "source_like": "ventilation"},
                {"subject": "насос", "source_like": ".xlsx"},
                {"subject": "насос", "source_like": "no-such-file"}],
            "extract_structured_values": [
                {"label": "Расход воздуха"}, {"label": "Температура притока"}, {"label": "Нет такой"}],
            "search_drawings": [{"query": "схема павильона"}],
            "search_rules": [{"query": "скорость"}],
            "graph_neighbors": [{"doc_id": cls.doc_id}],
            "reindex_status": [{}],
        }
        order = [(name, arguments) for name, cases in cls.calls.items() for arguments in cases]
        listed, answers, cls.log = home.ask(order)
        cls.schemas = {tool.name: tool.output_schema for tool in listed}
        cls.answers = {name: [] for name in ALL_TOOLS}
        for (name, arguments), answer in zip(order, answers, strict=True):
            cls.answers[name].append((arguments, answer))

    def one(self, name, index):
        return self.answers[name][index][1].structured_content

    def test_every_reader_answer_succeeds_and_fits_its_schema(self):
        for name in READER_TOOLS:
            self.assertTrue(self.answers[name], name)
            for arguments, answer in self.answers[name]:
                with self.subTest(tool=name, arguments=arguments):
                    self.assertFalse(answer.is_error, answer.content)
                    Draft202012Validator(self.schemas[name]).validate(answer.structured_content)
                    self.assertEqual(json.loads(answer.content[0].text), answer.structured_content)

    def test_the_answers_are_not_all_empty(self):
        self.assertIn("Лазурь", self.one("search_documents", 0)["results"][0]["quote"])
        self.assertEqual(self.one("search_documents", 7)["results"], [])
        self.assertEqual(self.one("find_occurrences", 1)["total_matches"], 0)
        self.assertEqual(self.one("locate_quote", 0)["pages"], [2])
        self.assertEqual(self.one("locate_quote", 1)["status"], "not_found")
        self.assertEqual(self.one("sum_table_values", 0)["total"], 7)
        self.assertEqual(self.one("sum_table_values", 1)["status"], "MIXED_UNITS")
        self.assertTrue(self.one("extract_structured_values", 0)["rows"])
        self.assertEqual(self.one("extract_structured_values", 2)["rows"], [])

    def _seen(self, name) -> set:
        seen = set()
        for _, answer in self.answers[name]:
            seen |= answer.structured_content.keys()
        failed = over_stdio(name, {"no": 1} if name in ArgumentErrorTests.MISSING else {"limit": "x"})
        return seen | failed.get("structuredContent", {}).keys()

    def test_every_field_a_schema_names_occurs_in_an_answer(self):
        # Not run here: search_drawings with an index, reindex_path, one job
        # and the visual hits. Their fields are checked below.
        for name in ALL_TOOLS - {"reindex_path"}:
            named = set(self.schemas[name]["properties"])
            with self.subTest(tool=name):
                self.assertEqual(named - self._seen(name) - ({"job"} if name == "reindex_status" else set()),
                                 set())

    def test_every_field_of_a_search_result_occurs(self):
        named = set(self.schemas["search_documents"]["properties"]["results"]["items"]["properties"])
        seen = set()
        for _, answer in self.answers["search_documents"]:
            for item in answer.structured_content["results"]:
                seen |= item.keys()
        self.assertEqual(named - seen, set())

    def test_the_reader_schemas_name_every_field_but_the_known_extras(self):
        """The other direction: what an answer holds beyond its schema is
        listed here, so a new field is a decision and not an accident."""
        extras = {
            "search_documents": set(),
            "get_table": {"table_id", "table", "page_size", "returned_rows", "sections_note",
                          "grouped_by", "offset"},
            "sum_table_values": {"keywords", "scanned_files", "coverage_complete", "note"},
        }
        for name in READER_TOOLS:
            with self.subTest(tool=name):
                self.assertEqual(self._seen(name) - set(self.schemas[name]["properties"]),
                                 extras.get(name, set()))

    def test_reindex_answers_hold_what_their_schemas_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            from storage.metadata_db import init_db
            init_db(root / "metadata.db")
            with patch.object(tools, "_cfg", return_value={"watched_folders": [str(root)]}), \
                    patch.object(tools, "_db_paths", return_value=(root / "lance", root / "metadata.db")), \
                    patch("config_loader.log_dir", return_value=root / "logs"), \
                    patch("subprocess.Popen", return_value=SimpleNamespace(pid=0)), \
                    patch.object(server, "_admin_tool_allowed", return_value=True):
                started = over_stdio("reindex_path", {"path": str(root)})["structuredContent"]
                job = over_stdio("reindex_status", {"job_id": started["job_id"]})["structuredContent"]
        self.assertEqual(set(output_schema("reindex_path")["properties"])
                         - started.keys() - ERROR_FIELDS, set())
        self.assertEqual(started["status"], "started")
        self.assertIn("job", job)

    def test_the_brief_quote_of_a_search_result_can_be_located(self):
        """locate_quote asks for the passage; brief answers carry it as `quote`."""
        hit = next(item for item in self.one("search_documents", 2)["results"]
                   if item["file_name"] == "manual.pdf")
        found = self.home.ask([("locate_quote", {"quote": hit["quote"],
                                                 "source_path": hit["source_path"]})])[1][0]
        self.assertEqual(found.structured_content["status"], "found")


class LocateDescriptionTests(unittest.TestCase):
    def test_the_description_names_the_field_of_each_mode(self):
        described = next(d["description"] for d in tools.get_tool_definitions()
                         if d["name"] == "locate_quote")
        self.assertIn("its quote in the default brief answer", described)
        self.assertIn("child_text with detail: full", described)


class UnreadableFilesTests(unittest.TestCase):
    """sum_table_values says which file it could not count and why."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "Проект" / "ведомости"
        self.folder.mkdir(parents=True)
        self.good = self.folder / "good.xlsx"
        _write_sheet(self.good, [[HEADER, ["1", "Клапан Ветерок", "КВ-1", "шт", 3]]])
        self.damaged = self.folder / "damaged.xlsx"
        self.damaged.write_bytes(b"not a workbook")
        self.text_only = self.folder / "text only.pdf"
        _write_pdf(self.text_only, ["A page without a table."])

    def ask(self, *files, copies=(), **arguments):
        with patch.object(table_query, "_resolve_files",
                          return_value=([str(f) for f in files], list(copies))), \
                patch("rag_server.table_parquet.has_parquet", return_value=False), \
                patch("rag_server.table_parquet.is_enabled", return_value=False):
            return over_stdio("sum_table_values", {"subject": "клапан", **arguments})["structuredContent"]

    def test_files_are_named_without_their_folder(self):
        older = self.folder / "good-01.xlsx"
        answer = self.ask(self.good, self.damaged, self.text_only,
                          copies=[{"used": str(self.good), "set_aside": [str(older)]}])
        coverage = answer["coverage"]
        self.assertEqual(coverage["unreadable"], ["damaged.xlsx", "text only.pdf"])
        self.assertEqual(coverage["set_aside"], ["good-01.xlsx"])
        text = json.dumps(answer, ensure_ascii=False)
        self.assertNotIn("redacted", text)
        self.assertNotIn("ведомости", text)

    def test_a_pdf_without_tables_is_told_from_a_damaged_file_and_stays_partial(self):
        for broken, reason in ((self.damaged, "damaged_file"), (self.text_only, "no_tables")):
            with self.subTest(reason=reason):
                answer = self.ask(self.good, broken)
                self.assertEqual(answer["status"], "PARTIAL")
                self.assertEqual(answer["total"], 3)
                self.assertEqual(answer["coverage"]["unreadable_reasons"],
                                 [{"file": broken.name, "reason": reason}])

    def test_the_other_reasons(self):
        pdf = self.folder / "broken.pdf"
        pdf.write_bytes(b"%PDF-1.7 broken")
        old = self.folder / "old.xls"
        old.write_bytes(b"\xd0\xcf\x11\xe0")
        gone = self.folder / "gone.xlsx"
        self.assertEqual([table_query._unreadable_reason(str(f)) for f in (pdf, old, gone)],
                         ["damaged_file", "unsupported_format", "missing_file"])
        with patch.object(table_query, "_INLINE_PDF_MAX_MB", 0):
            self.assertEqual(table_query._unreadable_reason(str(self.text_only)), "too_large")

    def test_no_match_names_the_files_that_were_not_read(self):
        only_broken = self.ask(self.damaged)
        self.assertFalse(only_broken["matched"])
        self.assertIn("none of the 1 candidate", only_broken["reason"])
        self.assertEqual(only_broken["coverage"]["unreadable_reasons"],
                         [{"file": "damaged.xlsx", "reason": "damaged_file"}])

        some = self.ask(self.good, self.damaged, subject="насос")
        self.assertFalse(some["matched"])
        self.assertIn("1 more gave no table rows", some["reason"])
        self.assertEqual(some["coverage"]["unreadable"], ["damaged.xlsx"])

        read = self.ask(self.good, subject="насос")
        self.assertEqual(read["reason"], "no rows matched the subject keywords")
        self.assertEqual(read["coverage"]["unreadable"], [])

    def test_a_complete_count_is_still_verified(self):
        self.assertEqual(self.ask(self.good)["status"], "VERIFIED")
        self.assertEqual(self.ask(self.good, op="count")["status"], "VERIFIED")


class NoDesignationHintTests(unittest.TestCase):
    TEXT = "Общие данные\nРасход воздуха 120 м3/ч\n"

    def ask(self, text: str) -> dict:
        from storage.metadata_db import init_db

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "metadata.db"
            init_db(meta)
            db = sqlite3.connect(meta)
            try:
                columns = [row[1] for row in db.execute("PRAGMA table_info(parent_chunks)")]
                values = {"parent_id": "p1", "source_path": "sheet.txt", "parent_text": text}
                row = [values.get(name, "") for name in columns]
                db.execute(f"INSERT INTO parent_chunks VALUES ({','.join('?' * len(columns))})", row)
                db.commit()
            finally:
                db.close()
            with patch.object(tools, "_db_paths", return_value=(Path(tmp) / "lance", meta)):
                return over_stdio("extract_structured_values", {"label": "Расход воздуха"})["structuredContent"]

    def test_the_hint_says_why_there_are_no_rows(self):
        answer = self.ask(self.TEXT)
        self.assertEqual(answer["rows"], [])
        self.assertIn("no equipment designation", answer["hint"])

    def test_no_hint_when_values_were_found_or_the_label_is_absent(self):
        self.assertNotIn("hint", self.ask("П1-АБВ-01-02\n" + self.TEXT))
        self.assertNotIn("hint", self.ask("Общие данные"))

    def test_the_extraction_rules_are_the_same(self):
        from structured_values.extractor import extract_labeled_values, labels_without_record

        self.assertEqual(extract_labeled_values(self.TEXT, ["Расход воздуха"]), [])
        self.assertEqual(labels_without_record(self.TEXT, ["Расход воздуха"]), 1)
        self.assertEqual(labels_without_record("П1-АБВ-01-02\n" + self.TEXT, ["Расход воздуха"]), 0)

    def test_the_description_states_the_condition(self):
        described = next(d["description"] for d in tools.get_tool_definitions()
                         if d["name"] == "extract_structured_values")
        self.assertIn("only when an equipment designation", described)


if __name__ == "__main__":
    unittest.main()
