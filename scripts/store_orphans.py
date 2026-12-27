"""Сироты и дубли строк индекса: план только чтением, затем исправление по плану.

На снимке ASUS нашлись два вида расхождений SQLite и LanceDB:

- строки LanceDB документа, которого нет в таблице `files` (вместе с его
  записями `parent_chunks`) — «сироты»;
- одни и те же строки документа, записанные несколько раз: пара
  (`source_path`, `chunk_id`) встречается больше одного раза.

  plan   только чтение: что найдено и что будет сделано, в JSON-файл --out.
         Повторы `chunk_id` между разными путями план только считает: это
         старые идентификаторы с одинаковым текстом, их не трогают.
  apply  по плану и только с --yes, под блокировкой писателя индексатора
         (storage.write_lock). Сначала сверяет план с текущим состоянием —
         версия и число строк таблицы LanceDB, затем те же находки заново, —
         и при любом расхождении отказывается, ничего не меняя.

Как удаляется:

- сирота — тем же вызовом, каким индексатор заменяет документ
  (`storage.vector_store.replace_document` с пустым набором строк), затем
  её `parent_chunks` в SQLite. Только если все её строки с этим `doc_id`
  принадлежат этому пути: `doc_id` — 8 знаков sha256 пути и может совпасть;
- лишние копии — `table.delete` по `_rowid` в пределах пути. Путь считается
  дублем, только если строк в LanceDB больше, чем `files.chunk_count`, и
  удаляется не больше `строки - chunk_count`: сначала копии с наибольшим
  `_rowid` из групп одинаковых копий, у каждого `chunk_id` остаётся хотя бы
  одна. Одинаковые пары внутри `chunk_count` бывают и у живых документов
  (повторяющиеся строки таблиц) и не трогаются. Если `chunk_count` не
  записан, путь попадает в отчёт без удаления. Слияние `replace_document`
  дубли не убирает: оно обновляет все совпавшие строки. Копии с разным
  текстом, `doc_id` или `parent_id` не трогаются и попадают в отчёт как
  конфликт.

Удаление в LanceDB помечает строки удалёнными, индекс FTS остаётся
согласованным без пересборки — так же, как после замены документа
индексатором. Счётчик поколения корпуса в SQLite увеличивается, чтобы кэш
ответов не отдал прежний результат.

Для каждой сироты план отмечает `on_disk`: есть ли её файл на диске. Такой
документ из поиска лучше не убирать, а переиндексировать (`reindex_path`):
индексатор заменит его строки и запишет `files`. Затем план строится заново.

После apply печатается `scripts/acer_snapshot.py compare` по затронутым путям.

Коды выхода: 0 — сделано (или план построен), 1 — отказ без изменений
(план устарел, блокировка занята, план не от этого хранилища), 2 — нет --yes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

PLAN_FORMAT = 1
DELETE_BATCH = 1000
# Колонки, по которым копии одной пары (путь, chunk_id) должны совпадать.
IDENTITY = ("doc_id", "text", "parent_id")


class PlanRejected(RuntimeError):
    """План не соответствует хранилищу: ничего не изменено."""


# ── чтение ───────────────────────────────────────────────────────────────────

def _ro(path: Path):
    import sqlite3

    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _table_names(db) -> list[str]:
    names = db.list_tables() if hasattr(db, "list_tables") else db.table_names()
    return list(getattr(names, "tables", names))


def _open_table(lancedb_path: Path, table: str | None):
    import lancedb

    db = lancedb.connect(str(lancedb_path))
    names = [table] if table else [n for n in _table_names(db) if n.startswith("documents_")]
    if len(names) != 1:
        raise PlanRejected(f"ожидалась одна таблица documents_*, найдено: {names}")
    return names[0], db.open_table(names[0])


def _q(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _digest(row: dict) -> str:
    h = hashlib.sha256()
    for key in IDENTITY:
        h.update(str(row.get(key) or "").encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def _scan(handle) -> tuple[dict, dict, Counter]:
    """Один проход по таблице без векторов.

    Возвращает: путь -> число строк, путь -> множество doc_id,
    (путь, chunk_id) -> число строк.
    """
    rows: Counter = Counter()
    doc_ids: dict[str, set] = defaultdict(set)
    pairs: Counter = Counter()
    batches = handle.search().select(["source_path", "chunk_id", "doc_id"]).to_batches(batch_size=65536)
    for batch in batches:
        paths = batch.column("source_path").to_pylist()
        chunks = batch.column("chunk_id").to_pylist()
        docs = batch.column("doc_id").to_pylist()
        for path, chunk, doc in zip(paths, chunks, docs):
            rows[path] += 1
            doc_ids[path].add(doc)
            pairs[(path, chunk)] += 1
    return rows, doc_ids, pairs


def _path_rows(handle, source_path: str) -> list[dict]:
    """Строки одного пути с _rowid, без векторов, в порядке _rowid."""
    columns = ["chunk_id", *IDENTITY]
    out = (handle.search().where(f"source_path = {_q(source_path)}")
           .with_row_id(True).select(columns).limit(None).to_arrow().to_pylist())
    out.sort(key=lambda r: r["_rowid"])
    return out


def _duplicate_drops(handle, source_path: str,
                     chunk_count: int | None) -> tuple[list[int], list[str], int]:
    """Какие _rowid удалить в пути, не опускаясь ниже chunk_count.

    Кандидаты — копии одинаковых групп, кроме копии с наименьшим _rowid;
    из них берутся наибольшие _rowid, не больше `строки - chunk_count`.
    При неизвестном chunk_count не удаляется ничего.
    Возвращает (rowid к удалению, chunk_id с конфликтом, число повторённых chunk_id).
    """
    path_rows = _path_rows(handle, source_path)
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in path_rows:
        groups[row["chunk_id"]].append(row)
    spare: list[int] = []
    conflicts: list[str] = []
    repeated = 0
    for chunk_id, copies in groups.items():
        if len(copies) < 2:
            continue
        repeated += 1
        if len({_digest(c) for c in copies}) != 1:
            conflicts.append(chunk_id)
            continue
        spare.extend(c["_rowid"] for c in copies[1:])
    limit = 0 if chunk_count is None else max(0, len(path_rows) - chunk_count)
    drop = sorted(spare, reverse=True)[:limit]
    return sorted(drop), sorted(conflicts), repeated


def _exists(path: str) -> bool:
    try:
        return Path(path).is_file()
    except OSError:
        return False


def build_plan(metadata: Path, lancedb_path: Path, table: str | None = None) -> dict:
    """Находки и действия; хранилище только читается."""
    metadata, lancedb_path = Path(metadata).resolve(), Path(lancedb_path).resolve()
    name, handle = _open_table(lancedb_path, table)
    state = {"version": int(handle.version), "rows": int(handle.count_rows())}

    con = _ro(metadata)
    try:
        files = {p: (None if n is None else int(n))
                 for p, n in con.execute("SELECT source_path, chunk_count FROM files")}
        parents = Counter(dict(con.execute(
            "SELECT source_path, COUNT(*) FROM parent_chunks GROUP BY source_path")))
    finally:
        con.close()

    rows, doc_ids, pairs = _scan(handle)
    if sum(rows.values()) != state["rows"] or int(handle.version) != state["version"]:
        raise PlanRejected("таблица менялась во время чтения: идёт запись, повторите позже")

    owners: dict[str, set] = defaultdict(set)
    for path, docs in doc_ids.items():
        for doc in docs:
            owners[doc].add(path)

    orphans = []
    for path in sorted(p for p in rows if p not in files):
        shared = sorted(str(d) for d in doc_ids[path] if not d or owners[d] != {path})
        orphans.append({
            "source_path": path,
            "rows": rows[path],
            "parent_chunks": parents.get(path, 0),
            "doc_ids": sorted(str(d) for d in doc_ids[path]),
            # Файл на месте: такой документ лучше переиндексировать (reindex_path),
            # тогда он останется в поиске; apply его строки удалит.
            "on_disk": _exists(path),
            "deletable": not shared,
            "reason": (f"doc_id {', '.join(shared)} пуст или есть и у других путей" if shared else None),
        })

    orphan_paths = {o["source_path"] for o in orphans}
    repeat_paths = sorted({p for (p, _), n in pairs.items() if n > 1 and p not in orphan_paths})
    duplicates = []
    within_count = 0
    for path in repeat_paths:
        known = files.get(path)
        if known is not None and rows[path] <= known:
            # Повторы есть, но строк не больше, чем записал индексатор: так устроен документ.
            within_count += 1
            continue
        drop, conflicts, repeated = _duplicate_drops(handle, path, known)
        duplicates.append({
            "source_path": path,
            "rows": rows[path],
            "chunk_count": known,
            "unique_chunk_ids": sum(1 for (p, _) in pairs if p == path),
            "repeated_chunk_ids": repeated,
            "extra_rows": sum(n - 1 for (p, _), n in pairs.items() if p == path and n > 1),
            "rows_to_delete": len(drop),
            "conflicts": conflicts,
            "reason": ("chunk_count не записан: ничего не удаляется" if known is None else None),
        })

    by_chunk: dict[str, set] = defaultdict(set)
    for (path, chunk) in pairs:
        by_chunk[chunk].add(path)
    shared_chunks = {c: ps for c, ps in by_chunk.items() if len(ps) > 1}

    return {
        "format": PLAN_FORMAT,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metadata": str(metadata),
        "lancedb": str(lancedb_path),
        "table": name,
        "state": state,
        "orphans": orphans,
        "duplicates": duplicates,
        "cross_path_chunk_ids": {
            "chunk_ids": len(shared_chunks),
            "paths": len(set().union(*shared_chunks.values())) if shared_chunks else 0,
            "note": "только подсчёт: повторы chunk_id между разными путями не трогаются",
        },
        "summary": {
            "orphan_paths": len(orphans),
            "orphan_rows": sum(o["rows"] for o in orphans if o["deletable"]),
            "orphan_parent_chunks": sum(o["parent_chunks"] for o in orphans if o["deletable"]),
            "orphans_skipped": sum(1 for o in orphans if not o["deletable"]),
            "orphans_on_disk": sum(1 for o in orphans if o["on_disk"]),
            "duplicate_paths": len(duplicates),
            "duplicate_rows_to_delete": sum(d["rows_to_delete"] for d in duplicates),
            "duplicate_conflicts": sum(len(d["conflicts"]) for d in duplicates),
            "duplicate_paths_unknown_count": sum(1 for d in duplicates if d["chunk_count"] is None),
            "repeats_within_chunk_count": within_count,
        },
    }


# ── изменение ────────────────────────────────────────────────────────────────

_COMPARED = ("table", "state", "orphans", "duplicates")


def _check_current(plan: dict, metadata: Path, lancedb_path: Path) -> dict:
    """План соответствует хранилищу сейчас; иначе PlanRejected."""
    if plan.get("format") != PLAN_FORMAT:
        raise PlanRejected(f"неизвестный формат плана: {plan.get('format')!r}")
    name, handle = _open_table(lancedb_path, plan.get("table"))
    now = {"version": int(handle.version), "rows": int(handle.count_rows())}
    if now != plan.get("state"):
        raise PlanRejected(f"план устарел: таблица {name} сейчас {now}, в плане {plan.get('state')}")
    fresh = build_plan(metadata, lancedb_path, plan.get("table"))
    for key in _COMPARED:
        if fresh[key] != plan[key]:
            raise PlanRejected(f"план устарел: изменилось «{key}», постройте план заново")
    return fresh


def _dim(table_name: str) -> int:
    return int(table_name.rsplit("_", 1)[1])


def _apply_changes(plan: dict, metadata: Path, lancedb_path: Path) -> dict:
    from storage.metadata_db import _bump_corpus_generation, _connect
    from storage.vector_store import replace_document

    name = plan["table"]
    dim = _dim(name)
    done = {"orphan_paths": 0, "orphan_rows": 0, "parent_chunks": 0,
            "duplicate_paths": 0, "duplicate_rows": 0}

    removed_paths = []
    for orphan in plan["orphans"]:
        if not orphan["deletable"]:
            continue
        for doc_id in orphan["doc_ids"]:
            replace_document(lancedb_path, doc_id, [], [], dim=dim)
        removed_paths.append(orphan["source_path"])
        done["orphan_paths"] += 1
        done["orphan_rows"] += orphan["rows"]

    _, handle = _open_table(lancedb_path, plan["table"])  # после удалений выше
    for dup in plan["duplicates"]:
        drop, _, _ = _duplicate_drops(handle, dup["source_path"], dup["chunk_count"])
        for i in range(0, len(drop), DELETE_BATCH):
            ids = ",".join(str(int(r)) for r in drop[i:i + DELETE_BATCH])
            handle.delete(f"source_path = {_q(dup['source_path'])} AND _rowid IN ({ids})")
        if drop:
            done["duplicate_paths"] += 1
            done["duplicate_rows"] += len(drop)

    if removed_paths or done["duplicate_rows"]:
        with _connect(Path(metadata)) as conn:
            for path in removed_paths:
                done["parent_chunks"] += conn.execute(
                    "DELETE FROM parent_chunks WHERE source_path = ?", (path,)).rowcount
            _bump_corpus_generation(conn)
    return done


def _after(metadata: Path, lancedb_path: Path, table: str, plan: dict) -> dict:
    """compare из acer_snapshot по путям плана."""
    import acer_snapshot

    result = acer_snapshot.compare(metadata, lancedb_path, table, full=True)
    per_doc = result.pop("per_document", {}) or {}
    paths = [o["source_path"] for o in plan["orphans"]] + [d["source_path"] for d in plan["duplicates"]]
    for key in ("only_in_sqlite", "only_in_lancedb", "count_differs"):
        result[key] = (result.get(key) or [])[:20]
    result["paths"] = {p: (per_doc.get(p) or "нет ни в SQLite, ни в LanceDB") for p in paths}
    return result


def apply_plan(plan: dict, *, yes: bool, lock_wait: float = 0.0) -> tuple[int, dict]:
    from storage.write_lock import WriterBusy, writer_lock

    if not yes:
        return 2, {"applied": False,
                   "reason": "без --yes ничего не меняется",
                   "would_do": plan.get("summary")}
    metadata, lancedb_path = Path(plan["metadata"]), Path(plan["lancedb"])
    if not metadata.is_file() or not lancedb_path.is_dir():
        return 1, {"applied": False, "reason": f"хранилища из плана нет: {metadata}, {lancedb_path}"}
    try:
        with writer_lock(lancedb_path, owner="store_orphans apply", wait=lock_wait):
            _check_current(plan, metadata, lancedb_path)
            done = _apply_changes(plan, metadata, lancedb_path)
    except WriterBusy as busy:
        return 1, {"applied": False, "reason": f"хранилище занято писателем, ничего не изменено: {busy}"}
    except PlanRejected as rejected:
        return 1, {"applied": False, "reason": f"{rejected}; ничего не изменено"}
    return 0, {"applied": True, "done": done,
               "compare": _after(metadata, lancedb_path, plan["table"], plan)}


# ── командная строка ─────────────────────────────────────────────────────────

def _print(obj) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    try:
        print(text)
    except UnicodeEncodeError:  # консоль Windows без UTF-8
        print(json.dumps(obj, ensure_ascii=True, indent=1))


def cmd_plan(args) -> int:
    try:
        plan = build_plan(Path(args.metadata), Path(args.lancedb), args.table)
    except PlanRejected as rejected:
        _print({"ok": False, "reason": str(rejected)})
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    _print({"plan": str(out), "table": plan["table"], "state": plan["state"],
            "summary": plan["summary"], "cross_path_chunk_ids": plan["cross_path_chunk_ids"]})
    return 0


def cmd_apply(args) -> int:
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    code, report = apply_plan(plan, yes=args.yes, lock_wait=args.lock_wait)
    _print(report)
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="только чтение: сироты и дубли в JSON")
    p.add_argument("--metadata", required=True, help="metadata.db")
    p.add_argument("--lancedb", required=True, help="папка lancedb")
    p.add_argument("--out", required=True, help="файл плана .json")
    p.add_argument("--table", help="documents_<dim>, если таблиц несколько")
    p.set_defaults(func=cmd_plan)
    a = sub.add_parser("apply", help="исправить по плану (нужен --yes)")
    a.add_argument("--plan", required=True)
    a.add_argument("--yes", action="store_true", help="подтверждение изменений")
    a.add_argument("--lock-wait", type=float, default=0.0,
                   help="сколько секунд ждать блокировку писателя (по умолчанию не ждать)")
    a.set_defaults(func=cmd_apply)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
