"""Сверка наблюдаемых папок с индексом — то, что наблюдатель не мог увидеть.

Наблюдатель знает только о событиях файловой системы, пока он работает.
Файл, изменённый, пока сервер был остановлен, и очередь, потерянная при
остановке, следа не оставляют: 7 декабря 2026 из 4 909 документов в
наблюдаемых папках в индексе не было 2 558, из них настоящих пропусков 2 101
(остальное — намеренно удалённые pdf-близнецы docx, см. dedup_plan).

Сверка проходит по корням из `watched_folders` и сравнивает каждый документ с
таблицей `files`:

- нет записи, запись незавершена (`reindexing`) или дата изменения на диске
  не та, что в индексе — в очередь на индексацию;
- запись есть, а файла нет — в очередь на удаление, но только если корень
  доступен и пропало не больше `max_delete_share` его документов: диск H:,
  не смонтированный при входе, не должен стереть весь норматив;
- запись есть, файла нет, а те же байты (имя и SHA) лежат по новому пути —
  это перенос. Пока новый путь не проиндексирован, старая запись остаётся:
  индексатор берёт из её строк готовые векторы (кэш по тексту фрагмента), а
  удаление вперёд индексации заставило бы пересчитать их все. Когда новый путь
  в индексе, старая запись удаляется, и порог `max_delete_share` её не держит:
  содержимое уже ищется по новому пути. Если новый путь прочитан не целиком
  (OCR не справился) или попал в другой датасет (поиск с маршрутом по
  датасету его не увидит), старая запись остаётся.

Записи вне наблюдаемых папок сверка не трогает. После переезда корпуса их
показывает `--outside`, а `--remove-covered` удаляет те, чьи байты целиком
проиндексированы по другому пути: иначе общий поиск выдаёт старые пути.

`delete=False` (настройка `indexing.reconcile_deletes: false`) — режим «только
сообщать»: сверка ничего не удаляет и пишет, сколько удалила бы.

Индексатор сам пропускает файл с прежним SHA, так что лишняя постановка в
очередь стоит хеширования, а не переиндексации.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

# Документы, которые корпус держит. Как в scripts/corpus_gap.py: py/json/dwg
# попадали в индекс случайно, и гоняться за ними — шум.
DOCUMENT_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".xls", ".txt", ".csv", ".md"})
MTIME_TOLERANCE_SECONDS = 2.0
DEFAULT_MAX_DELETE_SHARE = 0.2
_INCOMPLETE = {"reindexing", "failed"}


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


@dataclass
class ReconcilePlan:
    to_index: list[Path] = field(default_factory=list)
    to_delete: list[Path] = field(default_factory=list)
    skipped_roots: list[str] = field(default_factory=list)
    held_deletes: dict[str, int] = field(default_factory=dict)
    excluded: int = 0
    # (old record, new path): the new path waits for indexing, the old record
    # stays so its vectors are reused.
    moves_pending: list[tuple[Path, Path]] = field(default_factory=list)
    # (old record, indexed path): the content is searchable at the new path,
    # so the old record goes; these are also in to_delete.
    moves_done: list[tuple[Path, Path]] = field(default_factory=list)
    # (old record, new path): the new copy is indexed only in part (OCR
    # failed or partial) or into another dataset, so the old record stays.
    moves_kept: list[tuple[Path, Path]] = field(default_factory=list)
    # Report-only mode: what would have been deleted.
    deletes_off: list[Path] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"index {len(self.to_index)}", f"delete {len(self.to_delete)}",
                 f"excluded {self.excluded}"]
        if self.moves_pending or self.moves_done:
            parts.append(f"moved {len(self.moves_pending) + len(self.moves_done)}"
                         f" (waiting for index {len(self.moves_pending)})")
        if self.moves_kept:
            parts.append(f"old kept, copy in part or other dataset {len(self.moves_kept)}")
        if self.deletes_off:
            parts.append(f"deletes off, would delete {len(self.deletes_off)}")
        if self.skipped_roots:
            parts.append(f"unavailable roots {len(self.skipped_roots)}")
        if self.held_deletes:
            parts.append("deletes held " + ", ".join(
                f"{Path(r).name}: {n}" for r, n in self.held_deletes.items()))
        return "; ".join(parts)

    def to_dict(self, limit: int | None = None) -> dict:
        def cut(items):
            items = list(items)
            return items if limit is None else items[:limit]

        return {
            "summary": self.summary(),
            "to_index": len(self.to_index),
            "to_delete": len(self.to_delete),
            "excluded": self.excluded,
            "moves_pending": len(self.moves_pending),
            "moves_done": len(self.moves_done),
            "moves_kept": len(self.moves_kept),
            "deletes_off": len(self.deletes_off),
            "skipped_roots": self.skipped_roots,
            "held_deletes": self.held_deletes,
            "index_paths": [str(p) for p in cut(self.to_index)],
            "delete_paths": [str(p) for p in cut(self.to_delete)],
            "would_delete_paths": [str(p) for p in cut(self.deletes_off)],
            "moves": [{"old": str(o), "new": str(n), "indexed": False}
                      for o, n in cut(self.moves_pending)]
                     + [{"old": str(o), "new": str(n), "indexed": True}
                        for o, n in cut(self.moves_done)]
                     + [{"old": str(o), "new": str(n), "indexed": "in part"}
                        for o, n in cut(self.moves_kept)],
        }


def is_document(path: Path) -> bool:
    name = path.name
    if name.startswith(("~", ".")):
        return False
    return path.suffix.lower() in DOCUMENT_EXTENSIONS


def dedup_exclusions(data_dir: Path) -> set[str]:
    """Пути, удалённые из индекса намеренно (pdf-близнецы docx)."""
    excluded: set[str] = set()

    def walk(value):
        if isinstance(value, str):
            if ":\\" in value or value.startswith("\\\\") or value.startswith("/"):
                excluded.add(_norm(value))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for plan in sorted(Path(data_dir).glob("dedup_plan*.json")):
        try:
            data = json.loads(plan.read_text(encoding="utf-8"))
        except Exception:
            continue
        # Only the side that was removed: each entry also names the kept copy.
        # scripts/dedup_sources.py writes {"plan": [{"keep": .., "drop": ..}]}.
        entries = data.get("plan", []) if isinstance(data, dict) else []
        for entry in entries:
            if isinstance(entry, dict):
                walk(entry.get("drop") or [])
    return excluded


def is_pdf_twin(path: Path) -> bool:
    """pdf рядом с docx того же имени: норматив держим в docx (чище текст)."""
    if path.suffix.lower() != ".pdf":
        return False
    return any(path.with_suffix(ext).exists() for ext in (".docx", ".doc"))


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp()
    except ValueError:
        return None


def _indexed(meta_path: Path) -> dict[str, dict]:
    uri = Path(meta_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(files)")}
        sha = "sha256" if "sha256" in columns else "NULL"
        count = "chunk_count" if "chunk_count" in columns else "NULL"
        dataset = "dataset" if "dataset" in columns else "NULL"
        rows = con.execute(
            f"SELECT source_path, modified_at, status, {sha}, {count}, {dataset} FROM files"
        ).fetchall()
    finally:
        con.close()
    return {_norm(p): {"path": p, "modified_at": m, "status": s,
                       "sha16": (h or "")[:16] or None, "chunks": n, "dataset": d}
            for p, m, s, h, n, d in rows if p}


def _same_dataset(old: dict, new: dict) -> bool:
    """A copy in another dataset is not the same document for search: a query
    routed to the old record's dataset never reaches it. On Acer, 2026-12-13,
    3 of 5 moved documents were missing from general search after their old
    records were removed."""
    a, b = old.get("dataset"), new.get("dataset")
    return a is None or b is None or a == b


def sha16(path: Path) -> str | None:
    """The indexer's file fingerprint: first 16 hex of sha256 of the bytes."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()[:16]


def _searchable(rec: dict) -> bool:
    """Fully indexed, so an older record of the same bytes can go.

    Not `indexed_partial_ocr` or `indexed_ocr_failed`: on Acer, 2026-12-13,
    15 of 50 moved PDFs came back that way while their old records held the
    whole text. A record with no fragments does not count either.
    """
    if rec.get("status") != "indexed":
        return False
    return int(rec.get("chunks") or 0) > 0


def _walk(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "lancedb"]
        for name in filenames:
            yield Path(dirpath) / name


def _order(paths: list[Path], priority: list[str]) -> list[Path]:
    """Priority substrings first (in their order), then smaller files first:
    more documents become searchable per night."""
    marks = [m.casefold() for m in priority or []]

    def key(path: Path):
        text = str(path).casefold()
        rank = next((i for i, m in enumerate(marks) if m in text), len(marks))
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return rank, size

    return sorted(paths, key=key)


def plan(roots: Iterable[str | Path], meta_path: Path, *, data_dir: Path | None = None,
         max_delete_share: float = DEFAULT_MAX_DELETE_SHARE,
         priority: list[str] | None = None, delete: bool = True) -> ReconcilePlan:
    result = ReconcilePlan()
    indexed = _indexed(meta_path)
    excluded = dedup_exclusions(data_dir) if data_dir else set()
    # root -> (gone records, records under root, documents on disk)
    per_root: list[tuple[Path, list[Path], int, bool]] = []

    for raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            result.skipped_roots.append(str(root))
            continue
        root_key = _norm(root)
        on_disk: set[str] = set()
        documents = [p for p in _walk(root) if is_document(p)]
        # Names outside service folders (a leading "_", like ПД_PDF/_originals):
        # a copy kept there of a document filed elsewhere is the same document.
        filed_names = {p.name.casefold() for p in documents
                       if not any(part.startswith("_") for part in p.relative_to(root).parts[:-1])}
        for path in documents:
            key = _norm(path)
            on_disk.add(key)
            in_service_dir = any(part.startswith("_") for part in path.relative_to(root).parts[:-1])
            if (key in excluded or is_pdf_twin(path)
                    or (in_service_dir and path.name.casefold() in filed_names)):
                result.excluded += 1
                continue
            rec = indexed.get(key)
            if rec is None or rec["status"] in _INCOMPLETE:
                result.to_index.append(path)
                continue
            stored = _parse_ts(rec["modified_at"])
            try:
                actual = path.stat().st_mtime
            except OSError:
                continue
            if stored is None or abs(actual - stored) > MTIME_TOLERANCE_SECONDS:
                result.to_index.append(path)

        under_root = [rec for key, rec in indexed.items()
                      if key.startswith(root_key + os.sep)]
        # A commit cut short (power loss, a killed indexer) leaves the file
        # marked `reindexing` whatever its format, .dwg included: redo it.
        for rec in under_root:
            if (rec["status"] in _INCOMPLETE and _norm(rec["path"]) not in on_disk
                    and Path(rec["path"]).exists()):
                result.to_index.append(Path(rec["path"]))
        gone = [Path(rec["path"]) for rec in under_root
                if _norm(rec["path"]) not in on_disk and not Path(rec["path"]).exists()]
        per_root.append((root, gone, len(under_root), bool(on_disk)))

    moves = _find_moves([g for _, gone, _, _ in per_root for g in gone],
                        indexed, result.to_index)

    for root, gone, under_count, has_files in per_root:
        if not gone:
            continue
        plain = [g for g in gone if _norm(g) not in moves]
        if not has_files or len(plain) > max_delete_share * max(1, under_count):
            # A root that suddenly lost most of its files is more likely
            # unmounted or mid-sync than emptied on purpose.
            result.held_deletes[str(root)] = len(gone)
            continue
        for old in gone:
            move = moves.get(_norm(old))
            if move is None:
                (result.to_delete if delete else result.deletes_off).append(old)
                continue
            new, done = move
            if done is None:
                result.moves_kept.append((old, new))
                continue
            if not done:
                # Keep the old rows until the new path is indexed: the
                # indexer reuses their vectors instead of embedding again.
                result.moves_pending.append((old, new))
                continue
            result.moves_done.append((old, new))
            (result.to_delete if delete else result.deletes_off).append(old)
    result.to_index = _order(result.to_index, priority or [])
    return result


def _find_moves(gone: list[Path], indexed: dict[str, dict],
                to_index: list[Path]) -> dict[str, tuple[Path, bool | None]]:
    """Gone records whose bytes now live at another path.

    Returns {old key: (new path, state)}: state True when the new path is
    fully indexed, False while it waits for indexing, None when it was read
    only in part or into another dataset (the old record stays). A record without a
    stored SHA is never a move. Only files with the same name are hashed, so
    the cost is one read of each candidate, which the indexer does anyway.
    """
    wanted: dict[str, list[Path]] = {}
    for old in gone:
        rec = indexed.get(_norm(old))
        if rec and rec.get("sha16"):
            wanted.setdefault(rec["sha16"], []).append(old)
    if not wanted:
        return {}

    gone_keys = {_norm(g) for g in gone}
    searchable: dict[str, Path] = {}
    partial: dict[str, Path] = {}
    for key, rec in indexed.items():
        if (key in gone_keys or rec.get("sha16") not in wanted
                or not str(rec.get("status") or "").startswith("indexed")
                or not Path(rec["path"]).exists()):
            continue
        if _searchable(rec):
            searchable.setdefault(rec["sha16"], rec)
        else:
            partial.setdefault(rec["sha16"], rec)

    names = {old.name.casefold() for olds in wanted.values() for old in olds}
    pending: dict[str, Path] = {}
    for path in to_index:
        if path.name.casefold() not in names:
            continue
        digest = sha16(path)
        if digest in wanted:
            pending.setdefault(digest, path)

    moves: dict[str, tuple[Path, bool | None]] = {}
    for digest, olds in wanted.items():
        for old in olds:
            old_rec = indexed.get(_norm(old)) or {}
            if digest in searchable:
                new_rec = searchable[digest]
                state = True if _same_dataset(old_rec, new_rec) else None
                moves[_norm(old)] = (Path(new_rec["path"]), state)
            elif digest in partial:
                moves[_norm(old)] = (Path(partial[digest]["path"]), None)
            elif digest in pending and pending[digest].name.casefold() == old.name.casefold():
                moves[_norm(old)] = (pending[digest], False)
    return moves


def remove_covered(covered: list[dict], meta_path: Path, lance_path: Path,
                   limit: int | None = None) -> list[dict]:
    """Delete old records whose bytes are fully indexed at another path.

    Run by hand after a corpus moved (`--remove-covered`), never by the scan:
    on Acer the old records outranked the new paths in general search (0 of 5
    queries showed the new path, 3 of 5 the old one). Each record is checked
    again just before it goes: still missing on disk, its copy still on disk
    and fully indexed.
    """
    from storage.metadata_db import delete_file
    from storage.vector_store import delete_source
    from storage.write_lock import writer_lock

    removed: list[dict] = []
    for item in covered[:limit] if limit else covered:
        with writer_lock(lance_path, owner=f"reconcile remove {Path(item['old']).name}"):
            indexed = _indexed(meta_path)
            new = indexed.get(_norm(item["new"]))
            old = indexed.get(_norm(item["old"]))
            if (old is None or Path(old["path"]).exists() or new is None
                    or not _searchable(new) or not _same_dataset(old, new)
                    or not old.get("sha16")
                    or new.get("sha16") != old["sha16"]
                    or sha16(Path(new["path"])) != old["sha16"]):
                continue
            delete_source(lance_path, old["path"])
            delete_file(meta_path, old["path"])
        removed.append({"old": old["path"], "new": new["path"]})
    return removed


def outside_roots(roots: Iterable[str | Path], meta_path: Path) -> dict:
    """Records under none of the watched roots. Read-only: reconcile never
    deletes them. After a corpus moves to new folders, the old records stay
    here; those whose bytes are searchable at another path can be removed by
    hand without losing anything."""
    indexed = _indexed(meta_path)
    root_keys = [_norm(r) + os.sep for r in roots]
    outside = [rec for key, rec in indexed.items()
               if not any(key.startswith(r) for r in root_keys)]
    missing = [rec for rec in outside if not Path(rec["path"]).exists()]
    by_sha: dict[str, list[dict]] = {}
    for rec in indexed.values():
        if rec.get("sha16") and _searchable(rec) and Path(rec["path"]).exists():
            by_sha.setdefault(rec["sha16"], []).append(rec)
    covered: list[dict] = []
    other_dataset: list[dict] = []
    for rec in missing:
        copies = by_sha.get(rec.get("sha16") or "", [])
        if not copies:
            continue
        same = [c for c in copies if _same_dataset(rec, c)]
        if same:
            covered.append({"old": rec["path"], "new": same[0]["path"]})
        else:
            other_dataset.append({"old": rec["path"], "new": copies[0]["path"],
                                  "old_dataset": rec.get("dataset"),
                                  "new_dataset": copies[0].get("dataset")})
    return {"records": len(outside), "missing_on_disk": len(missing),
            "content_searchable_elsewhere": len(covered), "covered": covered,
            "copy_in_other_dataset": len(other_dataset), "other_dataset": other_dataset}


def enqueue(result: ReconcilePlan, index_queue) -> None:
    """Поставить план в очередь наблюдателя с обычными приоритетами."""
    from parsers.dispatcher import should_defer
    from watcher.queue import IndexTask, Priority

    for path in result.to_delete:
        index_queue.push(IndexTask(priority=Priority.IMMEDIATE, path=path, action="delete"))
    for path in result.to_index:
        priority = Priority.DEFERRED if should_defer(path) else Priority.IMMEDIATE
        index_queue.push(IndexTask(priority=priority, path=path, action="reindex"))


def main(argv: list[str] | None = None) -> int:
    """Dry run: print what the scan would queue, change nothing."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="config.yaml (default: FLYINGRAG_CONFIG or ./config.yaml)")
    parser.add_argument("--meta", help="metadata.db, overrides storage.metadata_db")
    parser.add_argument("--root", action="append", help="watched folder, overrides watched_folders")
    parser.add_argument("--json", dest="json_path", help="write the full plan here")
    parser.add_argument("--outside", action="store_true",
                        help="also count records outside the watched folders")
    parser.add_argument("--remove-covered", action="store_true",
                        help="delete records outside the watched folders whose file is gone "
                             "and whose bytes are fully indexed at another path (needs --config)")
    parser.add_argument("--limit", type=int, help="with --remove-covered: at most this many")
    args = parser.parse_args(argv)
    if args.remove_covered and not args.config:
        parser.error("--remove-covered needs --config: it writes to that config's stores")

    import config_loader
    from config_loader import data_dir, resolve

    cfg: dict = {}
    if args.config or not (args.meta and args.root):
        if args.config:
            os.environ[config_loader.CONFIG_ENV] = str(Path(args.config).resolve())
        cfg = config_loader.require_config()

    roots = args.root or cfg.get("watched_folders", [])
    meta = Path(args.meta) if args.meta else resolve(cfg["storage"]["metadata_db"])
    settings = reconcile_settings(cfg)
    result = plan(roots, meta, data_dir=data_dir() if cfg else None,
                  max_delete_share=settings["max_delete_share"],
                  priority=settings["priority"], delete=settings["delete"])
    report = result.to_dict()
    report["deletes_enabled"] = settings["delete"]
    report["max_delete_share"] = settings["max_delete_share"]
    if args.outside or args.remove_covered:
        report["outside_roots"] = outside_roots(roots, meta)
    if args.remove_covered:
        lance = resolve(cfg["storage"]["lancedb_path"])
        report["removed"] = remove_covered(report["outside_roots"]["covered"], meta, lance,
                                           limit=args.limit)
        report["removed_count"] = len(report["removed"])
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    brief = {k: v for k, v in report.items() if not isinstance(v, list)}
    if "outside_roots" in brief:
        brief["outside_roots"] = {k: v for k, v in brief["outside_roots"].items()
                                  if not isinstance(v, list)}
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 0


def reconcile_settings(cfg: dict) -> dict:
    indexing = (cfg or {}).get("indexing") or {}
    share = indexing.get("reconcile_max_delete_share", DEFAULT_MAX_DELETE_SHARE)
    try:
        share = float(share)
    except (TypeError, ValueError):
        raise ValueError(f"indexing.reconcile_max_delete_share must be a number, got {share!r}")
    if not 0.0 <= share <= 1.0:
        raise ValueError(f"indexing.reconcile_max_delete_share must be 0..1, got {share}")
    deletes = indexing.get("reconcile_deletes", True)
    if not isinstance(deletes, bool):
        raise ValueError(f"indexing.reconcile_deletes must be true or false, got {deletes!r}")
    return {"delete": deletes, "max_delete_share": share,
            "priority": [str(p) for p in indexing.get("reconcile_priority") or []]}


if __name__ == "__main__":
    raise SystemExit(main())
