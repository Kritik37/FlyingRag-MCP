"""Выгрузка тега для публикации — только локально, ничего не публикует.

  python -B scripts/export_public.py <тег> --out <папка> [--report <файл>.json]

Что делает:

1. Берёт дерево тега через `git archive` (без `.git`).
2. Оставляет только файлы из списка `release/public_manifest.txt`; всё, что
   в список не попало, не выгружается. Правила списка описаны в его шапке.
3. Проверяет выгруженное на личные данные:
   - абсолютные пути с именем пользователя: `C:\\Users\\…`, `/Users/…`,
     `/home/…` (заглушки вида `<имя>`, `%USERNAME%`, `$env:…` не считаются);
   - адреса почты (кроме зарезервированных example.com/.org/.net и доменов
     .invalid, .test, .localhost);
   - токены `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`, `sk-`;
   - слова из словаря `local.yaml` рядом с репозиторием, если он есть
     (ключ `public_export.forbidden_words`, список строк; файл в .gitignore).
     Сравнение через `str.casefold()`, поэтому регистр не важен и для
     кириллицы. «ё» и «е» — разные буквы: если нужны обе, впишите обе.
   Проверяются содержимое файлов и их пути.
4. Любая находка — отказ: список файлов и строк, папка выгрузки удаляется.

Ничего не отправляет: ни push, ни создания репозитория, ни сети.

Вывод: JSON-отчёт, затем одна строка
`EXPORT_OK files=… bytes=… tree=…` или `EXPORT_BLOCKED findings=… files=…`.
`tree` — хеш дерева git для выгруженных файлов: `git add -A && git write-tree`
в этой папке даст тот же хеш.
Коды выхода: 0 — EXPORT_OK, 1 — EXPORT_BLOCKED, 2 — ошибка запуска.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # nothing written beside the code

import argparse  # noqa: E402
import hashlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402
import unicodedata  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from pathlib import Path, PurePosixPath  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = ROOT / "release" / "public_manifest.txt"
DEFAULT_DICTIONARY = ROOT / "local.yaml"

EXIT_OK, EXIT_BLOCKED, EXIT_ERROR = 0, 1, 2


class ExportError(RuntimeError):
    """Ошибка запуска: тега нет, папка занята, список не читается."""


# ---------------------------------------------------------------- allowlist

@dataclass(frozen=True)
class Rule:
    pattern: str
    exclude: bool
    regex: re.Pattern


def _glob_to_regex(pattern: str) -> re.Pattern:
    directory = pattern.endswith("/")
    pattern = pattern.strip("/")
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    body = "".join(out)
    return re.compile(f"^{body}/.*$" if directory else f"^{body}$")


def load_manifest(path: Path) -> list[Rule]:
    rules = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        exclude = line.startswith("!")
        pattern = line[1:].strip() if exclude else line
        if not pattern or pattern.startswith("/") or ".." in PurePosixPath(pattern).parts:
            raise ExportError(f"строка списка не подходит: {raw!r}")
        rules.append(Rule(pattern, exclude, _glob_to_regex(pattern)))
    if not any(not r.exclude for r in rules):
        raise ExportError(f"в списке {path} нет ни одной разрешающей строки")
    return rules


def allowed(path: str, rules: list[Rule]) -> bool:
    verdict = False
    for rule in rules:
        if rule.regex.match(path):
            verdict = not rule.exclude
    return verdict


# ------------------------------------------------------------------ checks

_NAME = r"(?![<%${]|\.\.\.|…)[^\s\\/\"'`<>|:*?,;()\[\]]+"
PATTERNS = {
    "windows_user_path": re.compile(r"\b[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)" + _NAME, re.IGNORECASE),
    "unix_user_path": re.compile(r"(?<![\w.~:-])/(?:Users|home)/" + _NAME),
    "email": re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"),
    "token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})"),
}
_RESERVED_MAIL = re.compile(r"@(?:[\w-]+\.)*(?:example\.(?:com|org|net)|[\w-]+\.(?:invalid|test|localhost))$", re.IGNORECASE)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def load_dictionary(path: Path | None) -> list[str]:
    if path is None or not path.exists():
        return []
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    words = ((data.get("public_export") or {}) if isinstance(data, dict) else {}).get("forbidden_words") or []
    if not isinstance(words, list):
        raise ExportError(f"{path}: public_export.forbidden_words должен быть списком")
    return sorted({_norm(str(w)).strip() for w in words if str(w).strip()})


def _mask(text: str) -> str:
    return text[:1] + "…" if len(text) > 1 else "…"


def scan_text(text: str, words: list[str]) -> list[dict]:
    """Находки в тексте: строка, столбец, вид и замаскированный фрагмент."""
    found = []
    for lineno, line in enumerate(text.splitlines() or [""], 1):
        for kind, rx in PATTERNS.items():
            for m in rx.finditer(line):
                if kind == "email" and _RESERVED_MAIL.search(m.group(0)):
                    continue
                found.append({"line": lineno, "column": m.start() + 1, "kind": kind, "match": _mask(m.group(0))})
        if words:
            folded = _norm(line)
            for word in words:
                start = folded.find(word)
                if start >= 0:
                    found.append({"line": lineno, "column": start + 1, "kind": "dictionary",
                                  "match": _mask(word)})
    return found


def scan_tree(out: Path, files: list[str], words: list[str]) -> list[dict]:
    findings = []
    for rel in files:
        for hit in scan_text(rel, words):
            findings.append({"file": rel, "where": "path", **hit})
        data = (out / rel).read_bytes()
        binary = b"\0" in data[:8192]
        for hit in scan_text(data.decode("utf-8", errors="replace"), words):
            findings.append({"file": rel, "where": "binary" if binary else "text", **hit})
    return findings


# --------------------------------------------------------------------- git

def _git(repo: Path, *args: str, binary: bool = False):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if proc.returncode != 0:
        raise ExportError(f"git {' '.join(args)}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout if binary else proc.stdout.decode("utf-8").strip()


def _git_tree_hash(entries: dict[str, tuple[str, bytes]]) -> str:
    """Хеш дерева git (sha1) для {путь: (режим, содержимое)}."""
    def blob(data: bytes) -> bytes:
        return hashlib.sha1(b"blob %d\0" % len(data) + data).digest()

    def build(prefix: str, names: dict) -> bytes:
        items = []
        for name, value in names.items():
            if isinstance(value, dict):
                items.append((name + "/", b"40000 " + name.encode() + b"\0" + build(prefix + name + "/", value)))
            else:
                mode, data = value
                items.append((name, mode.encode() + b" " + name.encode() + b"\0" + blob(data)))
        body = b"".join(entry for _, entry in sorted(items, key=lambda kv: kv[0].encode()))
        return hashlib.sha1(b"tree %d\0" % len(body) + body).digest()

    tree: dict = {}
    for path, value in entries.items():
        node = tree
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return build("", tree).hex()


def _safe_member(name: str) -> str:
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise ExportError(f"в архиве тега странный путь: {name!r}")
    return p.as_posix()


# ------------------------------------------------------------------ export

def export(tag: str, out: Path, *, repo: Path = ROOT, manifest: Path = DEFAULT_MANIFEST,
           dictionary: Path | None = DEFAULT_DICTIONARY) -> dict:
    out = Path(out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ExportError(f"папка выгрузки {out} уже есть и не пуста")
    rules = load_manifest(manifest)
    words = load_dictionary(dictionary)
    commit = _git(repo, "rev-parse", "--verify", f"{tag}^{{commit}}")
    source_tree = _git(repo, "rev-parse", f"{tag}^{{tree}}")
    # Без перевода концов строк: выгрузка повторяет содержимое тега байт в байт.
    archive = _git(repo, "-c", "core.autocrlf=false", "-c", "core.eol=lf",
                   "archive", "--format=tar", commit, binary=True)

    entries: dict[str, tuple[str, bytes]] = {}
    skipped: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar:
            if member.isdir() or member.name == "pax_global_header":
                continue
            rel = _safe_member(member.name)
            if not allowed(rel, rules):
                skipped.append(rel)
                continue
            if not member.isfile():  # symlink или особый файл: не выгружается
                skipped.append(rel)
                continue
            mode = "100755" if member.mode & 0o111 else "100644"
            entries[rel] = (mode, tar.extractfile(member).read())

    out.mkdir(parents=True, exist_ok=True)
    try:
        for rel, (mode, data) in entries.items():
            target = out / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if mode == "100755":
                target.chmod(target.stat().st_mode | 0o111)
        files = sorted(entries)
        findings = scan_tree(out, files, words)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise

    report = {
        "tag": tag,
        "commit": commit,
        "source_tree": source_tree,
        "manifest": str(manifest),
        "manifest_sha256": hashlib.sha256(Path(manifest).read_bytes()).hexdigest(),
        "dictionary": {"path": str(dictionary) if dictionary and Path(dictionary).exists() else None,
                       "words": len(words)},
        "out": str(out),
        "files": len(files),
        "bytes": sum(len(d) for _, d in entries.values()),
        "tree": _git_tree_hash(entries),
        "not_exported": len(skipped),
        "findings": findings,
        "result": "EXPORT_OK" if not findings else "EXPORT_BLOCKED",
    }
    if findings:
        shutil.rmtree(out, ignore_errors=True)
        report["out"] = None
        report["blocked_files"] = sorted({f["file"] for f in findings})
    return report


def one_line(report: dict) -> str:
    if report["result"] == "EXPORT_OK":
        return f"EXPORT_OK files={report['files']} bytes={report['bytes']} tree={report['tree']}"
    return (f"EXPORT_BLOCKED findings={len(report['findings'])} "
            f"files={len(report['blocked_files'])}")


def _print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:  # консоль Windows без UTF-8
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tag", help="тег, например v1.0.0")
    ap.add_argument("--out", required=True, help="папка выгрузки (не должна существовать или быть пустой)")
    ap.add_argument("--repo", default=str(ROOT), help="репозиторий (по умолчанию тот, где лежит скрипт)")
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="список того, что публикуется")
    ap.add_argument("--dictionary", default=str(DEFAULT_DICTIONARY),
                    help="local.yaml со словами, которых не должно быть (если файла нет, проверка словаря пропускается)")
    ap.add_argument("--report", help="записать отчёт JSON сюда")
    args = ap.parse_args(argv)
    try:
        report = export(args.tag, Path(args.out), repo=Path(args.repo), manifest=Path(args.manifest),
                        dictionary=Path(args.dictionary) if args.dictionary else None)
    except ExportError as exc:
        _print(f"EXPORT_ERROR: {exc}")
        return EXIT_ERROR
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    _print(text)
    for f in report["findings"]:
        _print(f"  {f['file']}:{f['line']}:{f['column']} {f['kind']} ({f['where']})")
    _print(one_line(report))
    return EXIT_OK if report["result"] == "EXPORT_OK" else EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
