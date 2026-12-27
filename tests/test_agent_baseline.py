"""The agent baseline kit: tasks, runner, scoring, grep export (plan step 3)."""
from __future__ import annotations

import csv
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import agent_baseline as ab  # noqa: E402
import export_text_for_grep as eg  # noqa: E402

STREAM = [
    {"type": "system", "subtype": "init", "tools": ["Read", "mcp__flying-rag__search_documents"],
     "mcp_servers": [{"name": "flying-rag", "status": "connected"}]},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Ищу"},
        {"type": "tool_use", "id": "t1", "name": "mcp__flying-rag__search_documents", "input": {"query": "q"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "x"}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t2", "name": "mcp__flying-rag__search_documents", "input": {"query": "q2"}},
        {"type": "tool_use", "id": "t3", "name": "Grep", "input": {"pattern": "p"}}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "СП 7.13130, п. 7.2, стр. 12",
     "num_turns": 3, "duration_ms": 4200, "total_cost_usd": 0.01,
     "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000,
               "cache_creation_input_tokens": 0}},
]


class TasksTests(unittest.TestCase):
    def test_fifty_tasks_split_as_the_plan_says(self):
        data = json.loads(ab.DEFAULT_TASKS.read_text(encoding="utf-8"))
        tasks = data["tasks"]
        self.assertEqual(len(tasks), 50)
        self.assertEqual(Counter(t["group"] for t in tasks), Counter(data["groups"]))
        self.assertEqual(data["groups"], {"semantic": 10, "clause": 8, "identifier": 7, "table": 7,
                                          "complex": 6, "drawing": 5, "absent": 7})
        self.assertEqual(len({t["id"] for t in tasks}), 50)
        for t in tasks:
            self.assertTrue(t["prompt"].strip(), t["id"])
            self.assertIn(t["group"], ab.GROUP_ORDER)
            self.assertTrue({"docs", "clause", "page", "number", "unit", "absent"} <= t["expect"].keys())

    def test_hard_cases_are_present(self):
        hard = " ".join(t.get("hard", "") for t in ab.load_tasks(ab.DEFAULT_TASKS))
        for kind in ("partial", "editions", "same identifier", "look-alike"):
            self.assertIn(kind, hard)


class ParseTests(unittest.TestCase):
    def test_calls_errors_and_tokens_are_counted(self):
        out = ab.parse_stream(json.dumps(e, ensure_ascii=False) for e in STREAM)
        self.assertEqual(out["tool_calls"], {"mcp__flying-rag__search_documents": 2, "Grep": 1})
        self.assertEqual(out["mcp_calls"], 2)
        self.assertEqual(out["tool_errors"], 1)
        self.assertEqual(out["tokens_total"], 1150)
        self.assertTrue(out["finished"])
        self.assertEqual(out["answer"], "СП 7.13130, п. 7.2, стр. 12")
        self.assertEqual(out["mcp_status"], {"flying-rag": "connected"})

    def test_a_run_without_a_result_is_not_finished(self):
        out = ab.parse_stream(["not json", json.dumps(STREAM[1])])
        self.assertEqual(out["mcp_status"], {})
        self.assertFalse(out["finished"])
        self.assertEqual(out["stop"], "no_result")


class CheckTests(unittest.TestCase):
    def _t(self, **expect):
        base = {"docs": [], "clause": None, "page": None, "number": None, "unit": None, "absent": False}
        return {"id": "x", "group": "clause", "expect": {**base, **expect}}

    def test_clause_must_not_match_a_subclause_or_a_longer_number(self):
        t = self._t(clause="7.2")
        self.assertTrue(ab.check(t, "по п. 7.2 СП 7.13130")["clause"])
        self.assertTrue(ab.check(t, "пункт 7.2.")["clause"])
        self.assertFalse(ab.check(t, "пункт 7.2.1")["clause"])
        self.assertFalse(ab.check(t, "пункт 17.2")["clause"])
        self.assertFalse(ab.check(t, "пункт 7.21")["clause"])

    def test_page_number_and_unit(self):
        t = self._t(page=12, number=1250.5, unit="м")
        got = ab.check(t, "Итого 1 250,5 м, см. стр. 12")
        self.assertEqual((got["page"], got["number"], got["unit"]), (True, True, True))
        self.assertFalse(ab.check(t, "Итого 1300 м, стр. 120")["page"])
        self.assertFalse(ab.check(t, "Итого 1300 м, стр. 120")["number"])

    def test_documents_are_matched_without_case_or_odd_spaces(self):
        t = self._t(docs=["СП 7.13130"])
        self.assertTrue(ab.check(t, "сп 7.13130.2013")["docs"])
        self.assertFalse(ab.check(t, "СП 60.13330")["docs"])
        self.assertTrue(ab.check(self._t(all_of=["600x500"]), "воздуховод 600х500 (кириллица)")["all_of"])

    def test_absent_needs_a_plain_no(self):
        t = self._t(absent=True)
        self.assertTrue(ab.check(t, "В документах ответа нет.")["absent"])
        self.assertFalse(ab.check(t, "ГЭСН 08-01-001 требует …")["absent"])

    def test_the_right_number_among_others_is_left_to_a_person(self):
        t = self._t(number=600, unit="м3/ч")
        got = ab.check(t, "Расход 600 м3/ч, а для второго режима 800 м3/ч")
        self.assertTrue(got["number"])
        self.assertTrue(got["ambiguous"])
        clean = ab.check(t, "Расход 600 м3/ч по п. 7.2, стр. 14")
        self.assertTrue(clean["number"])
        self.assertFalse(clean["ambiguous"])

    def test_a_number_with_a_longer_unit_does_not_count(self):
        t = self._t(number=300, unit="м")
        self.assertFalse(ab.check(t, "длина 300 мм, итого 12 м")["number"])
        self.assertTrue(ab.check(t, "итого 300 м (12 мм запас)")["number"])

    def test_the_right_number_away_from_its_unit_is_left_to_a_person(self):
        t = self._t(number=150, unit="м²")
        got = ab.check(t, "Площадь определяется в м². Длина воздуховода составляет 150 метров.")
        self.assertFalse(got["number"])
        self.assertTrue(got["ambiguous"])
        self.assertFalse(ab.check(t, "Площадь 120 м²")["ambiguous"])
        self.assertTrue(ab.check(t, "Площадь 150 м2")["number"])

    def test_unfilled_fields_are_not_checked(self):
        got = ab.check(self._t(), "что угодно")
        self.assertTrue(all(v is None for v in got.values()))


FAKE_CLAUDE = textwrap.dedent('''\
    #!{python}
    import json, sys, os
    args = sys.argv[1:]
    if args == ["--version"]:
        print("9.9.9 (Claude Code)")
        sys.exit(0)
    prompt = args[args.index("-p") + 1]
    events = [
        {{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "Grep", "input": {{}}}}]}}}},
        {{"type": "result", "subtype": "success", "is_error": False,
          "result": "argv=" + json.dumps(args, ensure_ascii=False) + " cwd=" + os.getcwd()
                    + (" В документах ответа нет" if "ГЭСН" in prompt else " СП 7.13130 п. 7.2"),
          "num_turns": 2, "duration_ms": 1000, "usage": {{"input_tokens": 10, "output_tokens": 5}}}},
    ]
    for e in events:
        print(json.dumps(e, ensure_ascii=False))
''')


@unittest.skipIf(os.name == "nt", "the fake claude is a POSIX script")
class RunScoreReportTests(unittest.TestCase):
    def setUp(self):
        # Resolved: on macOS the temp dir is /var/..., a link to /private/var/...,
        # and the runner hands the subprocess the resolved path.
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.claude = self.tmp / "claude"
        self.claude.write_text(FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")
        self.claude.chmod(self.claude.stat().st_mode | stat.S_IEXEC)
        self.tasks = self.tmp / "tasks.json"
        self.tasks.write_text(json.dumps({"tasks": [
            {"id": "a", "group": "clause", "prompt": "Пункт 7.2 СП 7.13130",
             "expect": {"docs": ["СП 7.13130"], "clause": "7.2", "page": None, "number": None,
                        "unit": None, "absent": False}},
            {"id": "b", "group": "absent", "prompt": "ГЭСН 08-01-001",
             "expect": {"docs": [], "clause": None, "page": None, "number": None, "unit": None,
                        "absent": True}},
            {"id": "c", "group": "table", "prompt": "Сколько кабеля",
             "expect": {"docs": [], "clause": None, "page": None, "number": None, "unit": None,
                        "absent": False}},
        ]}, ensure_ascii=False), encoding="utf-8")
        self.corpus = self.tmp / "text"
        self.corpus.mkdir()
        self.mcp = self.tmp / "mcp.json"
        self.mcp.write_text('{"mcpServers": {}}', encoding="utf-8")

    def _run(self, variant, out):
        argv = ["run", "--variant", variant, "--out", str(out), "--tasks", str(self.tasks),
                "--claude", str(self.claude), "--corpus-text", str(self.corpus)]
        if variant == "flyingrag":
            argv += ["--mcp-config", str(self.mcp)]
        self.assertEqual(ab.main(argv), 0)

    def test_the_flyingrag_variant_gets_the_server_and_only_file_tools(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        rec = json.loads((out / "a.json").read_text(encoding="utf-8"))
        argv = json.loads(rec["answer"].split("argv=", 1)[1].split(" cwd=")[0])
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], str(self.mcp))
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob,mcp__flying-rag")
        self.assertIn("Bash", argv[argv.index("--disallowedTools") + 1])
        self.assertIn(f"cwd={self.corpus}", rec["answer"])
        self.assertEqual(rec["tool_calls_total"], 1)

    def test_the_grep_variant_has_no_server(self):
        out = self.tmp / "grep"
        self._run("grep", out)
        rec = json.loads((out / "a.json").read_text(encoding="utf-8"))
        argv = json.loads(rec["answer"].split("argv=", 1)[1].split(" cwd=")[0])
        self.assertNotIn("--mcp-config", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")

    def test_a_finished_task_is_not_run_again(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        (out / "a.json").write_text(json.dumps({"keep": 1}), encoding="utf-8")
        self._run("flyingrag", out)
        self.assertEqual(json.loads((out / "a.json").read_text(encoding="utf-8")), {"keep": 1})

    def test_a_relative_mcp_config_reaches_claude_as_an_absolute_path(self):
        out = self.tmp / "fr"
        old = os.getcwd()
        os.chdir(self.tmp)
        try:
            self.assertEqual(ab.main(["run", "--variant", "flyingrag", "--out", "fr", "--tasks",
                                      "tasks.json", "--claude", str(self.claude),
                                      "--corpus-text", "text", "--mcp-config", "mcp.json"]), 0)
        finally:
            os.chdir(old)
        rec = json.loads((out / "a.json").read_text(encoding="utf-8"))
        argv = json.loads(rec["answer"].split("argv=", 1)[1].split(" cwd=")[0])
        self.assertEqual(argv[argv.index("--mcp-config") + 1], str(self.mcp.resolve()))

    def test_answers_from_other_settings_are_not_mixed_in(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        data = json.loads(self.tasks.read_text(encoding="utf-8"))
        data["tasks"][0]["prompt"] += " (новая редакция)"
        self.tasks.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(SystemExit) as err:
            self._run("flyingrag", out)
        self.assertIn("tasks_sha256", str(err.exception))
        # --force reruns tasks, but never under other settings in the same folder
        with self.assertRaises(SystemExit):
            ab.main(["run", "--variant", "flyingrag", "--out", str(out), "--tasks",
                     str(self.tasks), "--claude", str(self.claude), "--corpus-text",
                     str(self.corpus), "--mcp-config", str(self.mcp), "--force"])

    def test_a_changed_mcp_config_or_corpus_is_a_new_run(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        self.mcp.write_text('{"mcpServers": {"flying-rag": {}}}', encoding="utf-8")
        with self.assertRaises(SystemExit) as err:
            self._run("flyingrag", out)
        self.assertIn("mcp_config_sha256", str(err.exception))
        other = self.tmp / "fr2"
        self._run("flyingrag", other)
        (self.corpus / "doc.txt").write_text("новый документ", encoding="utf-8")
        with self.assertRaises(SystemExit) as err:
            self._run("flyingrag", other)
        self.assertIn("corpus_text_sha256", str(err.exception))

    def test_the_run_manifest_records_what_the_answers_depend_on(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        run = json.loads((out / "run.json").read_text(encoding="utf-8"))
        for key in ("timeout", "mcp_config_sha256", "corpus_text_sha256", "rules_sha256",
                    "tasks_sha256", "claude_version", "run_id", "settings_sha256"):
            self.assertTrue(str(run[key]), key)
        self.assertEqual(run["claude_version"], "9.9.9 (Claude Code)")
        rec = json.loads((out / "a.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["run_id"], run["run_id"])
        self.assertEqual(rec["settings_sha256"], run["settings_sha256"])

    def test_score_refuses_answers_from_another_run(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        rec = json.loads((out / "a.json").read_text(encoding="utf-8"))
        rec["settings_sha256"] = "other"
        (out / "a.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(SystemExit) as err:
            ab.main(["score", "--out", str(out), "--tasks", str(self.tasks)])
        self.assertIn("a", str(err.exception))

    def test_score_keeps_manual_marks_and_report_compares_runs(self):
        out = self.tmp / "fr"
        self._run("flyingrag", out)
        ab.main(["score", "--out", str(out), "--tasks", str(self.tasks)])
        rows = list(csv.DictReader((out / "scores.csv").open(encoding="utf-8-sig"), delimiter=";"))
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["a"]["final"], "1")
        self.assertEqual(by_id["b"]["final"], "1")
        self.assertEqual(by_id["c"]["final"], "")  # nothing to check against
        # a manual mark survives the next score
        for r in rows:
            if r["id"] == "c":
                r["manual"] = "0"
        with (out / "scores.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
            w.writeheader()
            w.writerows(rows)
        ab.main(["score", "--out", str(out), "--tasks", str(self.tasks)])
        rows = {r["id"]: r for r in csv.DictReader((out / "scores.csv").open(encoding="utf-8-sig"), delimiter=";")}
        self.assertEqual(rows["c"]["final"], "0")
        other = self.tmp / "grep"
        self._run("grep", other)
        ab.main(["score", "--out", str(other), "--tasks", str(self.tasks)])
        ab.main(["report", "--out", str(out), "--compare", str(other)])
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("fr: верно", report)
        self.assertIn("grep: верно", report)
        self.assertIn("| всего | 2/3 |", report)

    def test_flyingrag_without_a_config_is_refused(self):
        with self.assertRaises(SystemExit):
            ab.main(["run", "--variant", "flyingrag", "--out", str(self.tmp / "x"),
                     "--tasks", str(self.tasks), "--claude", str(self.claude)])


class ExportTests(unittest.TestCase):
    def test_pdf_pages_are_marked_and_odd_files_listed(self):
        import fitz

        tmp = Path(tempfile.mkdtemp())
        src = tmp / "NTD"
        (src / "sub").mkdir(parents=True)
        doc = fitz.open()
        for text in ("first page smoke removal", "second page clause 7.2"):
            doc.new_page().insert_text((72, 72), text)
        doc.new_page()  # a page with no text, as in a scan
        doc.save(src / "sub" / "norm.pdf")
        (src / "notes.txt").write_text("Кратность воздухообмена", encoding="utf-8")
        (src / "drawing.dwg").write_bytes(b"\0")
        out = tmp / "text"
        m = eg.export([src], out)
        pdf = (out / "NTD" / "sub" / "norm.pdf.txt").read_text(encoding="utf-8")
        self.assertIn("=== Страница 2 ===\nsecond page clause 7.2", pdf)
        self.assertEqual(m["written"], 2)
        self.assertEqual(m["skipped"][0]["file"], str(Path("NTD") / "drawing.dwg"))
        self.assertEqual(m["scanned_pages_without_text"], [{"file": str(Path("NTD/sub/norm.pdf")), "pages": 1}])
        self.assertEqual(eg.export([src], out)["unchanged"], 2)

    def test_output_inside_the_corpus_is_refused(self):
        tmp = Path(tempfile.mkdtemp())
        with self.assertRaises(SystemExit):
            eg.main(["--src", str(tmp), "--out", str(tmp / "text")])


if __name__ == "__main__":
    unittest.main()
