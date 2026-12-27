"""Длина очереди индексации и состояние индексатора — только чтение.

  python -B deploy/queue_status.py --config config.yaml [--out <файл>.json]

Очереди как отдельной сущности, которую можно прочитать снаружи, нет. Задачи
наблюдателя живут в памяти процесса службы (`main.CoalescingIndexQueue`) и
при остановке теряются. Их заново находит сверка (`watcher.reconcile`):
при каждом старте службы и в начале ночного окна она сравнивает наблюдаемые
папки с таблицей `files` и ставит в очередь всё, что не проиндексировано,
изменилось на диске, осталось незавершённым (`reindexing`, `failed`) или
пропало с диска. Поэтому длина очереди здесь строится теми же правилами:
это то, что сверка поставила бы в очередь сейчас, с теми же настройками
(`indexing.reconcile_*`, исключения `dedup_plan*.json`). Файл, который уже
лежит в очереди службы, но ещё не обработан, сюда тоже входит.

Что выводится:

  waiting        сколько документов ждёт индексации: всего, днём (мелкие
                 файлы) и ночью (форматы и размеры из parsers.dispatcher,
                 ждут ночного окна), удаления, переносы
  errors         записи `files` со статусом `failed` или `indexed_ocr_failed`;
                 `indexed_partial_ocr` показан отдельно. Сбой индексатора,
                 который не дошёл до записи, в `files` не попадает — такой
                 файл виден в `waiting`
  failed_jobs    записи `reindex_jobs` со статусом `failed`: сюда служба пишет
                 запуски индексатора, которые зависли или вышли по таймауту
                 (`watcher-…`), и неудачные `reindex_path`. Это журнал за всё
                 время: файл мог потом проиндексироваться
  last_indexed   последний `files.indexed_at` и его путь
  writer_lock    занята ли блокировка писателя (`<lancedb>.writer.lock`):
                 занята, пока индексатор, удаление или обслуживание фиксирует
                 изменения. Индексатор держит её секунды на запись документа,
                 а не всё время разбора и эмбеддинга
  watcher_lock   работает ли наблюдатель папок (`<lancedb>.watcher.lock`)
  progress       последняя строка `indexing_progress`

Чтобы узнать, занята ли блокировка, она на мгновение берётся и сразу
отпускается; файл блокировки не создаётся и не меняется. Если в этот момент
писатель начнёт фиксацию, он подождёт долю секунды.

Ничего не пишет, кроме --out. Вывод: JSON, затем одна строка
`QUEUE waiting=… now=… night=… delete=… errors=… failed_jobs=… last_indexed=…
writer=… watcher=…`.
Код выхода 0; 2 — нет конфига или хранилища.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # nothing written beside the code

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ERROR_STATUSES = ("failed", "indexed_ocr_failed")
PARTIAL_STATUSES = ("indexed_partial_ocr",)


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def probe_lock(store: Path, kind: str) -> dict:
    """Занята ли блокировка `<store>.<kind>.lock`; файл не создаётся и не меняется."""
    from storage import write_lock

    path = store.with_name(f"{store.name}.{kind}.lock")
    if not path.exists():
        return {"busy": False, "lock_file": False}
    try:
        handle = open(path, "rb")
    except OSError as exc:
        return {"busy": None, "error": f"{type(exc).__name__}: {exc}"}
    try:
        if write_lock._try_lock(handle):
            write_lock._unlock(handle)
            return {"busy": False, "lock_file": True}
    finally:
        handle.close()
    return {"busy": True, "lock_file": True, "holder": write_lock.holder(store, kind)}


def file_states(meta: Path, now: datetime | None = None) -> dict:
    con = _ro(meta)
    try:
        statuses = dict(con.execute("SELECT COALESCE(status, ''), COUNT(*) FROM files GROUP BY status"))
        last = con.execute("SELECT indexed_at, source_path FROM files "
                           "WHERE indexed_at IS NOT NULL AND indexed_at <> '' "
                           "ORDER BY indexed_at DESC LIMIT 1").fetchone()
        progress = None
        try:
            row = con.execute("SELECT path, total_files, processed_files, status, last_file, updated_at "
                              "FROM indexing_progress ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row:
                progress = dict(zip(("path", "total_files", "processed_files", "status",
                                     "last_file", "updated_at"), row))
        except sqlite3.OperationalError:
            pass
        failed_jobs = {"count": 0, "last": None}
        try:
            failed_jobs["count"] = con.execute(
                "SELECT COUNT(*) FROM reindex_jobs WHERE status = 'failed'").fetchone()[0]
            row = con.execute("SELECT job_id, path, updated_at, error FROM reindex_jobs "
                              "WHERE status = 'failed' ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row:
                failed_jobs["last"] = dict(zip(("job_id", "path", "at", "error"), row))
        except sqlite3.OperationalError:
            pass
    finally:
        con.close()
    last_indexed = None
    if last:
        last_indexed = {"at": last[0], "path": last[1]}
        try:
            at = datetime.fromisoformat(str(last[0]).replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            last_indexed["ago_seconds"] = int(((now or datetime.now(timezone.utc)) - at).total_seconds())
        except ValueError:
            pass
    return {
        "statuses": statuses,
        "errors": {"total": sum(statuses.get(s, 0) for s in ERROR_STATUSES),
                   "by_status": {s: statuses.get(s, 0) for s in ERROR_STATUSES}},
        # Запуски индексатора, которые зависли или вышли по таймауту (watcher-…), и
        # переиндексации через reindex_path. Это журнал, файл мог потом пройти.
        "failed_jobs": failed_jobs,
        "partial_ocr": sum(statuses.get(s, 0) for s in PARTIAL_STATUSES),
        "last_indexed": last_indexed,
        "progress": progress,
    }


def waiting(roots: list, meta: Path, data_dir: Path | None, settings: dict) -> dict:
    """То, что сверка поставила бы в очередь сейчас (как main._reconcile_once)."""
    from parsers.dispatcher import should_defer
    from watcher import reconcile

    plan = reconcile.plan(roots, meta, data_dir=data_dir, priority=settings["priority"],
                          delete=settings["delete"], max_delete_share=settings["max_delete_share"])
    night = sum(1 for p in plan.to_index if should_defer(p))
    return {
        "total": len(plan.to_index),
        "now": len(plan.to_index) - night,
        "night": night,
        "delete": len(plan.to_delete),
        "moves_pending": len(plan.moves_pending),
        "held_deletes": plan.held_deletes,
        "skipped_roots": plan.skipped_roots,
        "summary": plan.summary(),
    }


def status(roots: list, meta: Path, lance: Path, *, data_dir: Path | None = None,
           settings: dict | None = None, now: datetime | None = None) -> dict:
    from watcher import reconcile

    settings = settings or reconcile.reconcile_settings({})
    report: dict = {
        "source": "watcher.reconcile: очередь службы живёт в памяти, длина построена "
                  "по правилам сверки",
        "metadata": str(meta),
        "lancedb": str(lance),
        "roots": [str(r) for r in roots],
        "waiting": waiting(roots, meta, data_dir, settings),
    }
    report.update(file_states(meta, now))
    report["writer_lock"] = probe_lock(Path(lance), "writer")
    report["watcher_lock"] = probe_lock(Path(lance), "watcher")
    report["indexer_writing"] = report["writer_lock"].get("busy")
    return report


def _word(busy, yes: str, no: str) -> str:
    return "unknown" if busy is None else (yes if busy else no)


def one_line(report: dict) -> str:
    w = report["waiting"]
    last = (report.get("last_indexed") or {}).get("at") or "never"
    return (f"QUEUE waiting={w['total']} now={w['now']} night={w['night']} delete={w['delete']} "
            f"errors={report['errors']['total']} failed_jobs={report['failed_jobs']['count']} "
            f"last_indexed={last} "
            f"writer={_word(report['writer_lock'].get('busy'), 'busy', 'free')} "
            f"watcher={_word(report['watcher_lock'].get('busy'), 'running', 'absent')}")


def _print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:  # консоль Windows без UTF-8
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="config.yaml (по умолчанию FLYING_RAG_CONFIG или config.yaml рядом с кодом)")
    ap.add_argument("--meta", help="metadata.db вместо storage.metadata_db")
    ap.add_argument("--lancedb", help="папка lancedb вместо storage.lancedb_path")
    ap.add_argument("--root", action="append", help="наблюдаемая папка вместо watched_folders")
    ap.add_argument("--out", help="записать отчёт JSON сюда")
    args = ap.parse_args(argv)

    import config_loader
    from watcher import reconcile

    cfg: dict = {}
    if args.config or not (args.meta and args.lancedb and args.root):
        if args.config:
            os.environ[config_loader.CONFIG_ENV] = str(Path(args.config).resolve())
        try:
            cfg = config_loader.require_config()
        except Exception as exc:
            _print(f"QUEUE_ERROR: конфиг не прочитан: {type(exc).__name__}: {exc}")
            return 2
    storage = cfg.get("storage") or {}
    meta = Path(args.meta) if args.meta else config_loader.resolve(storage.get("metadata_db", ""))
    lance = Path(args.lancedb) if args.lancedb else config_loader.resolve(storage.get("lancedb_path", ""))
    if not meta.is_file():
        _print(f"QUEUE_ERROR: нет базы метаданных {meta}")
        return 2
    roots = args.root or cfg.get("watched_folders", []) or []
    report = status(roots, meta, lance, data_dir=config_loader.data_dir() if cfg else None,
                    settings=reconcile.reconcile_settings(cfg))
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    _print(text)
    _print(one_line(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
