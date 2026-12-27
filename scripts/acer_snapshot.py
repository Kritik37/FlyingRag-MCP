"""Consistent test snapshot of a Flying RAG store, and the checks around it.

Used for trials on a copy of a working store (docs/LOCAL_ROLLOUT.md, section 8).
Nothing here writes to the source store: SQLite is read through the Online
Backup API, LanceDB is read and copied file by file.

  snapshot  copy metadata.db and lancedb into --out; refuse unless nothing
            changed in the source between the first and the last read and the
            copy holds what the source holds (the per-document picture below)
  compare   per document: chunk_count in SQLite = rows in LanceDB, chunk ids unique.
            A working store may already differ (Acer 008C writes chunk_count for
            every chunk but a LanceDB row only for chunks that got a vector, and
            its vector cache gives a repeated text the id of its first row), so
            for a copy the test is --against snapshot.json: the same picture as
            the source had, not a clean one
  sources   every indexed original still exists and has the indexed content
  access    which originals and data files the current account can open
            (run it as the account the cloud agent runs under: expect none)

Exit code 0 means the check passed; the report is printed as JSON.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# ── fingerprint ──────────────────────────────────────────────────────────────

def _file_state(path: Path) -> list | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def fingerprint(metadata: Path, lancedb_path: Path) -> dict:
    """What would change if anyone wrote to the store."""
    import lancedb

    # -shm is shared memory a reader may touch too, and a reader of a WAL
    # database leaves an empty -wal behind; data lives in the db and a non-empty WAL.
    out = {"sqlite": {s: _file_state(Path(str(metadata) + s)) for s in ("", "-wal", "-journal")},
           "lancedb": {}, "files": {}}
    for suffix in ("-wal", "-journal"):
        if out["sqlite"][suffix] and out["sqlite"][suffix][0] == 0:
            out["sqlite"][suffix] = None
    db = lancedb.connect(str(lancedb_path))
    for name in sorted(_table_names(db)):
        table = db.open_table(name)
        out["lancedb"][name] = {"version": table.version, "rows": table.count_rows()}
    for p in sorted(Path(lancedb_path).rglob("*")):
        if p.is_file():
            out["files"][p.relative_to(lancedb_path).as_posix()] = _file_state(p)
    return out


def _ro(path) -> sqlite3.Connection:
    """Read-only connection: the source store is never written."""
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _table_names(db) -> list[str]:
    names = db.list_tables() if hasattr(db, "list_tables") else db.table_names()
    return list(getattr(names, "tables", names))


# ── snapshot ─────────────────────────────────────────────────────────────────

def _reparse_points(folder: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()):
                found.append(str(p))
    return found


def _copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, symlinks=True)


def cmd_snapshot(args) -> int:
    src_meta, src_lance, out = Path(args.metadata), Path(args.lancedb), Path(args.out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} не пуста: снимок делается в новую папку.")
    links = _reparse_points(src_lance)
    if links:
        raise SystemExit(f"В исходной LanceDB есть ссылки (junction/symlink): {links[:5]}")
    out.mkdir(parents=True, exist_ok=True)
    report: dict = {"source": {"metadata": str(src_meta.resolve()), "lancedb": str(src_lance.resolve())}}

    def take() -> None:
        before = fingerprint(src_meta, src_lance)
        src = _ro(src_meta)
        dst = sqlite3.connect(out / "metadata.db")
        src.backup(dst)
        report["integrity_check"] = dst.execute("pragma integrity_check").fetchone()[0]
        dst.close()
        src.close()
        _copy_tree(src_lance, out / "lancedb")
        report["source_compare"] = compare(src_meta, src_lance)
        after = fingerprint(src_meta, src_lance)
        report["unchanged_during_copy"] = before == after
        report["before"] = before

    if args.hold_writer_lock:
        # Stores from asus/unified-p2 on take this lock for every write.
        from storage.write_lock import writer_lock
        with writer_lock(src_lance, owner="acer_snapshot", wait=args.lock_wait):
            take()
    else:
        take()
    report["copy_links"] = _reparse_points(out)
    report["compare"] = compare(out / "metadata.db", out / "lancedb")
    report["copy_matches_source"] = same_picture(report["compare"], report["source_compare"])
    report["copied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    # The store's own discrepancies are reported, not a reason to refuse: the
    # copy is right when it holds the same picture as the source.
    report["ok"] = bool(report["integrity_check"] == "ok" and report["unchanged_during_copy"]
                        and not report["copy_links"] and report["copy_matches_source"])
    (out / "snapshot.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    _print({k: ({kk: vv for kk, vv in v.items() if kk != "per_document"} if isinstance(v, dict) else v)
            for k, v in report.items() if k != "before"})
    if report["compare"].get("problems") or report["compare"].get("duplicate_chunk_ids"):
        print("Расхождения SQLite и LanceDB есть в самом источнике, копия их повторяет: "
              "это свойство рабочей базы, список в snapshot.json (compare --csv для полного).",
              file=sys.stderr)
    if not report["unchanged_during_copy"]:
        print("Во время копирования источник менялся: идёт запись. Удалите папку и повторите, "
              "когда писатель закончит.", file=sys.stderr)
    return 0 if report["ok"] else 1


# ── compare ──────────────────────────────────────────────────────────────────

def _under(path: str, prefixes: list[str]) -> bool:
    p = os.path.normcase(os.path.normpath(path))
    return any(p == q or p.startswith(q.rstrip("\\/") + os.sep) for q in prefixes)


def picture_diff(a: dict, b: dict, ignore: list[str] | None = None, limit: int = 20) -> list:
    """Documents whose [chunk_count, rows] differ between two compare() results.

    Paths under `ignore` (a test folder indexed after the snapshot) are left out;
    without them the duplicate-id count has to match as well."""
    if a.get("error") or b.get("error"):
        return [["error", a.get("error"), b.get("error")]]
    prefixes = [os.path.normcase(os.path.normpath(x)) for x in (ignore or [])]
    da, db = a.get("per_document") or {}, b.get("per_document") or {}
    diff = [[p, db.get(p), da.get(p)] for p in sorted(set(da) | set(db))
            if not _under(p, prefixes) and da.get(p) != db.get(p)]
    if not prefixes and a.get("duplicate_chunk_ids") != b.get("duplicate_chunk_ids"):
        diff.append(["duplicate_chunk_ids", b.get("duplicate_chunk_ids"), a.get("duplicate_chunk_ids")])
    return diff[:limit] if limit else diff


def same_picture(a: dict, b: dict, ignore: list[str] | None = None) -> bool:
    """Two compare() results describe the same store state, document by document."""
    return not picture_diff(a, b, ignore, limit=0)


def compare(metadata: Path, lancedb_path: Path, table: str | None = None, limit: int = 20,
            full: bool = False) -> dict:
    """Document by document: SQLite chunk_count against the rows LanceDB holds."""
    import lancedb

    con = _ro(Path(metadata))
    expected = {p: int(n or 0) for p, n in con.execute("select source_path, chunk_count from files")}
    con.close()
    db = lancedb.connect(str(lancedb_path))
    names = [table] if table else [n for n in _table_names(db) if n.startswith("documents_")]
    if len(names) != 1:
        return {"ok": False, "error": f"ожидалась одна таблица documents_*, найдено: {names}"}
    table_handle = db.open_table(names[0])
    batches = table_handle.search().select(["source_path", "chunk_id"]).to_batches(batch_size=65536)
    rows: dict[str, int] = {}
    seen_ids = set()
    row_count = 0
    for batch in batches:
        row_count += batch.num_rows
        seen_ids.update(batch.column("chunk_id").to_pylist())
        for path in batch.column("source_path").to_pylist():
            rows[path] = rows.get(path, 0) + 1
    dupes = row_count - len(seen_ids)
    only_sqlite = sorted(p for p, n in expected.items() if n and p not in rows)
    only_lance = sorted(p for p in rows if p not in expected)
    differ = sorted(p for p in rows if p in expected and rows[p] != expected[p])
    per_document = {p: [expected.get(p, 0), rows.get(p, 0)]
                    for p in sorted(set(expected) | set(rows))}
    if full:
        limit = None
    return {
        "ok": not (dupes or only_sqlite or only_lance or differ),
        "table": names[0], "documents_sqlite": len(expected), "documents_lancedb": len(rows),
        "chunks_sqlite": sum(expected.values()), "rows_lancedb": row_count, "duplicate_chunk_ids": dupes,
        "only_in_sqlite": only_sqlite[:limit], "only_in_lancedb": only_lance[:limit],
        "count_differs": [[p, expected[p], rows[p]] for p in differ[:limit]],
        "problems": len(only_sqlite) + len(only_lance) + len(differ),
        "rows_missing_in_lancedb": sum(max(0, expected[p] - rows.get(p, 0)) for p in expected),
        "per_document": per_document,
    }


def cmd_compare(args) -> int:
    result = compare(Path(args.metadata), Path(args.lancedb), args.table, full=bool(args.csv))
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["source_path", "problem", "chunk_count_sqlite", "rows_lancedb"])
            for p in result.get("only_in_sqlite", []):
                w.writerow([p, "only_in_sqlite", "", 0])
            for p in result.get("only_in_lancedb", []):
                w.writerow([p, "only_in_lancedb", "", ""])
            for p, n, r in result.get("count_differs", []):
                w.writerow([p, "count_differs", n, r])
        for k in ("only_in_sqlite", "only_in_lancedb", "count_differs"):
            result[k] = result.get(k, [])[:20]
    if args.against:
        recorded = json.loads(Path(args.against).read_text(encoding="utf-8"))
        source = recorded.get("source_compare") or recorded.get("compare") or {}
        diff = picture_diff(result, source, args.ignore)
        result["matches_snapshot"] = not diff
        result["differs_from_snapshot"] = diff
        result.pop("per_document", None)
        _print(result)
        return 0 if result["matches_snapshot"] else 1
    result.pop("per_document", None)
    _print(result)
    return 0 if result["ok"] else 1


# ── sources ──────────────────────────────────────────────────────────────────

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_sources(args) -> int:
    con = _ro(Path(args.metadata))
    rows = con.execute("select source_path, sha256 from files where coalesce(chunk_count, 0) > 0 "
                       "order by source_path").fetchall()
    con.close()
    problems = []
    for path, stored in rows:
        p = Path(path)
        if not p.is_file():
            problems.append((path, "нет файла"))
        elif stored and not _sha256(p).startswith(str(stored).lower()):
            problems.append((path, "содержимое изменилось после индексации"))
    if args.csv:
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["source_path", "problem"])
            w.writerows(problems)
    _print({"ok": not problems, "documents": len(rows), "problems": len(problems),
            "missing": sum(1 for _, k in problems if k == "нет файла"),
            "changed": sum(1 for _, k in problems if k != "нет файла"),
            "examples": problems[:10]})
    return 0 if not problems else 1


# ── access ───────────────────────────────────────────────────────────────────

def _readable(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def cmd_access(args) -> int:
    con = _ro(Path(args.metadata))
    originals = [Path(p) for (p,) in con.execute("select source_path from files order by source_path")]
    con.close()
    extra = []
    for folder in args.also or []:
        for dirpath, _dirs, files in os.walk(folder):
            extra += [Path(dirpath) / f for f in files[:50]]
    open_originals = [str(p) for p in originals if _readable(p)]
    open_extra = [str(p) for p in extra if _readable(p)]
    ok = not open_originals and not open_extra
    _print({"ok": ok, "account": os.environ.get("USERNAME") or os.environ.get("USER", ""),
            "originals": len(originals), "readable_originals": len(open_originals),
            "checked_extra": len(extra), "readable_extra": len(open_extra),
            "examples": (open_originals + open_extra)[:10]})
    return 0 if ok else 1


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="согласованный снимок в новую папку")
    s.add_argument("--metadata", required=True)
    s.add_argument("--lancedb", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--hold-writer-lock", action="store_true",
                   help="держать блокировку писателя (хранилища ASUS P2; на Acer 008C её нет)")
    s.add_argument("--lock-wait", type=float, default=60)
    s.set_defaults(func=cmd_snapshot)
    c = sub.add_parser("compare", help="SQLite и LanceDB по документам")
    c.add_argument("--metadata", required=True)
    c.add_argument("--lancedb", required=True)
    c.add_argument("--table")
    c.add_argument("--against", help="snapshot.json: копия должна совпасть с источником снимка "
                                      "(без него нужна база без расхождений)")
    c.add_argument("--csv", help="полный список расхождений в CSV")
    c.add_argument("--ignore", nargs="*", default=[],
                   help="с --against: папки, проиндексированные после снимка (C:\\FlyingRAG-acer-docs)")
    c.set_defaults(func=cmd_compare)
    o = sub.add_parser("sources", help="исходные файлы на месте и не менялись")
    o.add_argument("--metadata", required=True)
    o.add_argument("--csv", help="список проблем в CSV")
    o.set_defaults(func=cmd_sources)
    a = sub.add_parser("access", help="что может открыть текущая учётная запись")
    a.add_argument("--metadata", required=True)
    a.add_argument("--also", nargs="*", help="ещё папки, которые агенту читать нельзя")
    a.set_defaults(func=cmd_access)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
