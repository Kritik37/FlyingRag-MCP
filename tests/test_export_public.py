"""scripts/export_public.py на временном репозитории: список, проверка, отказ.

Пути с именами, адреса и токены собираются из частей во время теста: этот
файл сам попадает в публичную выгрузку и не должен её блокировать.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import export_public  # noqa: E402

HAVE_GIT = shutil.which("git") is not None
BS = "\\"
USER_PATH = "C:" + BS + "Users" + BS + "ivanov" + BS + "Documents" + BS + "отчёт.txt"
MANIFEST = """\
*.py
pkg/
README*
docs/
!docs/*-acceptance/
golden/
!golden/real_queries*.json
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class ExportPublicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.out = self.tmp / "выгрузка"
        self.manifest = self.tmp / "public_manifest.txt"
        self.manifest.write_text(MANIFEST, encoding="utf-8")
        self.dictionary = self.tmp / "local.yaml"
        _git(self.repo, "init", "-q")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _commit(self, files: dict[str, str], tag: str = "v1.0.0") -> None:
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "test")
        _git(self.repo, "tag", tag)

    def _export(self, tag: str = "v1.0.0", dictionary: Path | None = None) -> dict:
        return export_public.export(tag, self.out, repo=self.repo, manifest=self.manifest,
                                    dictionary=dictionary)

    def test_only_allowlisted_files_are_exported(self):
        self._commit({
            "main.py": "print('ok')\n",
            "pkg/mod.py": "X = 1\n",
            "README.md": "# Проект\n",
            "docs/guide.md": "Руководство\n",
            "docs/p2-acceptance/receipt.md": "квитанция приёмки\n",
            "golden/questions.json": "{}\n",
            "golden/real_queries.json": "[]\n",
            "results.json": "{}\n",
            "manual.html": "<html></html>\n",
        })
        # Файл в рабочей папке, но не в теге, тоже не выгружается.
        (self.repo / "pkg" / "untracked.py").write_text("Y = 2\n", encoding="utf-8")
        report = self._export()
        self.assertEqual(report["result"], "EXPORT_OK")
        exported = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*") if p.is_file())
        self.assertEqual(exported, ["README.md", "docs/guide.md", "golden/questions.json", "main.py", "pkg/mod.py"])
        self.assertFalse((self.out / ".git").exists())
        self.assertEqual(report["files"], 5)
        self.assertEqual(report["not_exported"], 4)
        self.assertEqual(report["bytes"], sum((self.out / p).stat().st_size for p in exported))
        self.assertEqual(report["source_tree"], _git(self.repo, "rev-parse", "v1.0.0^{tree}"))

    def test_tree_hash_matches_git(self):
        self._commit({"main.py": "print('ok')\n", "pkg/a.py": "A = 1\n", "pkg/sub/b.py": "B = 2\n",
                      "pkg-extra.py": "C = 3\n"})
        report = self._export()
        check = self.tmp / "check"
        shutil.copytree(self.out, check)
        _git(check, "init", "-q")
        _git(check, "add", "-A")
        if os.name != "nt":  # на Windows git не хранит бит исполнения
            self.assertEqual(report["tree"], _git(check, "write-tree"))
        self.assertRegex(report["tree"], r"^[0-9a-f]{40}$")

    def test_a_path_with_a_user_name_blocks(self):
        self._commit({"main.py": "print('ok')\n",
                      "docs/notes.md": "Строка один\nДанные лежат в " + USER_PATH + "\n"})
        report = self._export()
        self.assertEqual(report["result"], "EXPORT_BLOCKED")
        self.assertEqual(report["blocked_files"], ["docs/notes.md"])
        hit = report["findings"][0]
        self.assertEqual((hit["file"], hit["line"], hit["kind"]), ("docs/notes.md", 2, "windows_user_path"))
        self.assertNotIn("ivanov", json.dumps(report, ensure_ascii=False))
        self.assertFalse(self.out.exists(), "заблокированная выгрузка удаляется")

    def test_other_user_paths_mail_and_tokens_block(self):
        lines = [
            "/" + "home" + "/petrov/data",
            "/" + "Users" + "/sidorov/Desktop",
            "C:/" + "Users" + "/smirnov/x",
            "письмо: ivan.petrov" + "@" + "mail.ru",
            "token = '" + "gh" + "p_" + "a1" * 15 + "'",
            "key: " + "s" + "k-" + "Z9" * 12,
        ]
        self._commit({"pkg/conf.py": "\n".join(lines) + "\n"})
        report = self._export()
        kinds = [(f["line"], f["kind"]) for f in report["findings"]]
        self.assertEqual(kinds, [(1, "unix_user_path"), (2, "unix_user_path"), (3, "windows_user_path"),
                                 (4, "email"), (5, "token"), (6, "token")])

    def test_placeholders_and_reserved_addresses_pass(self):
        text = "\n".join([
            "C:" + BS + "Users" + BS + "<имя>" + BS + "data",
            "C:" + BS + "Users" + BS + "%USERNAME%",
            "/" + "home" + "/…",
            "user" + "@" + "example.com",
            "t" + "@" + "example.invalid",
            "https://example.org/home/page",
            "sk-learn, sk-12345",
        ]) + "\n"
        self._commit({"docs/ok.md": text})
        report = self._export()
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["result"], "EXPORT_OK")

    def test_a_dictionary_word_blocks_in_any_case(self):
        self.dictionary.write_text("public_export:\n  forbidden_words:\n    - ЗаказчикОмега\n    - Ёлка-7\n",
                                   encoding="utf-8")
        self._commit({"docs/a.md": "Объект заказчикомега, корпус 2\n",
                      "docs/b.md": "Первая строка\nОБЪЕКТ ЗАКАЗЧИКОМЕГА\n",
                      "docs/c.md": "шифр ёлка-7 тут\n",
                      "docs/clean.md": "Ничего лишнего\n"})
        report = self._export(dictionary=self.dictionary)
        self.assertEqual(report["result"], "EXPORT_BLOCKED")
        self.assertEqual(report["dictionary"]["words"], 2)
        hits = sorted((f["file"], f["line"], f["kind"]) for f in report["findings"])
        self.assertEqual(hits, [("docs/a.md", 1, "dictionary"), ("docs/b.md", 2, "dictionary"),
                                ("docs/c.md", 1, "dictionary")])
        # Слово словаря в отчёт не попадает целиком.
        self.assertNotIn("заказчикомега", json.dumps(report, ensure_ascii=False).casefold())

    def test_a_dictionary_word_in_a_file_name_blocks(self):
        self.dictionary.write_text("public_export:\n  forbidden_words: [ЗаказчикОмега]\n", encoding="utf-8")
        self._commit({"docs/заказчикомега-план.md": "текст\n"})
        report = self._export(dictionary=self.dictionary)
        self.assertEqual([(f["file"], f["where"]) for f in report["findings"]],
                         [("docs/заказчикомега-план.md", "path")])

    def test_without_a_dictionary_file_only_the_patterns_run(self):
        self._commit({"docs/a.md": "заказчикомега\n"})
        report = self._export(dictionary=self.tmp / "нет.yaml")
        self.assertEqual(report["result"], "EXPORT_OK")
        self.assertEqual(report["dictionary"], {"path": None, "words": 0})

    def test_cli_lines_and_exit_codes(self):
        self._commit({"main.py": "print('ok')\n", "docs/n.md": USER_PATH + "\n"})
        ok_out = self.tmp / "ok"
        argv = ["v1.0.0", "--repo", str(self.repo), "--manifest", str(self.manifest),
                "--dictionary", str(self.tmp / "нет.yaml")]
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = export_public.main(argv + ["--out", str(self.out), "--report", str(self.tmp / "r.json")])
        self.assertEqual(code, 1)
        self.assertTrue(buf.getvalue().strip().splitlines()[-1].startswith("EXPORT_BLOCKED findings=1 files=1"))
        self.assertIn("docs/n.md:1:", buf.getvalue())
        self.assertEqual(json.loads((self.tmp / "r.json").read_text(encoding="utf-8"))["result"], "EXPORT_BLOCKED")

        self.manifest.write_text("*.py\n", encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = export_public.main(argv + ["--out", str(ok_out)])
        self.assertEqual(code, 0)
        self.assertRegex(buf.getvalue().strip().splitlines()[-1], r"^EXPORT_OK files=1 bytes=12 tree=[0-9a-f]{40}$")

    def test_a_non_empty_out_dir_or_unknown_tag_is_refused(self):
        self._commit({"main.py": "print('ok')\n"})
        self.out.mkdir()
        (self.out / "old.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(export_public.ExportError):
            self._export()
        self.assertTrue((self.out / "old.txt").exists())
        shutil.rmtree(self.out)
        with self.assertRaises(export_public.ExportError):
            self._export(tag="v9.9.9")


@unittest.skipUnless(export_public.DEFAULT_MANIFEST.exists(), "публичная копия: списка выгрузки в ней нет")
class ShippedManifestTests(unittest.TestCase):
    def test_the_shipped_manifest_keeps_private_parts_out(self):
        rules = export_public.load_manifest(export_public.DEFAULT_MANIFEST)
        for path in ("main.py", "rag_server/server.py", "tests/test_x.py", "README.md", "LICENSE",
                     "CHANGELOG.md", "config.example.yaml", "docs/OPERATIONS.md",
                     "docs/BACKENDS.md", "docs/BACKUP_RUNBOOK.md", "docs/EVAL_RUNBOOK.md",
                     "deploy/asus_service.py",
                     "golden/questions.json", "scripts/export_public.py"):
            self.assertTrue(export_public.allowed(path, rules), path)
        for path in ("docs/PRODUCTION_PLAN.md", "docs/RAG_NOREINDEX_PLAN.md", "docs/LOCAL_ROLLOUT.md",
                     "docs/LES_RESEARCH_2026-08-30.md", "docs/SESSION_HANDOFF_2026-06-20.md",
                     "docs/GEMINI_REVIEW_2026-09-17.md", "docs/superpowers/plans/a.md",
                     "docs/superpowers/specs/a.md", "docs/a_new_document.md", "deploy/FR-UM-008C.md",
                     "docs/p2-acceptance/receipt.md", "docs/x/y-acceptance/a.md", "golden/real_queries.json",
                     "golden/flying_rag_golden.json", "config.yaml", "local.yaml", "local/receipt.json",
                     "tests/data/local.yaml", "baseline_55_results.json", "claude_desktop_config.json",
                     "release/public_manifest.txt", "manual.html", "data/metadata.db",
                     "scripts/acer/health_all.py", "scripts/compare_paired_55.py",
                     "deploy/codex_headers.cmd", "deploy/select_codex_transport.py"):
            self.assertFalse(export_public.allowed(path, rules), path)

    def test_this_repository_files_do_not_trip_the_check(self):
        for rel in ("scripts/export_public.py", "tests/test_export_public.py", "release/public_manifest.txt"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertEqual(export_public.scan_text(text, []), [], rel)


if __name__ == "__main__":
    unittest.main()
