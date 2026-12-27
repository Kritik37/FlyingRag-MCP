#!/usr/bin/env python3
"""Текст корпуса для варианта «только файлы и grep» агентного замера.

Каждый документ из --src становится одним .txt в --out с тем же
относительным путём. В PDF перед текстом каждой страницы стоит строка
«=== Страница N ===», чтобы агент мог назвать страницу. DOCX и XLSX
выгружаются через python-docx и openpyxl, TXT и MD копируются. Остальное
пропускается и попадает в manifest.json с причиной.

Скрипт только читает --src; индекс Flyingrag он не трогает.

  python scripts\\export_text_for_grep.py --src D:\\Docs\\NTD --src D:\\Work --out D:\\corpus_text
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PAGE_MARK = "=== Страница {n} ==="


def pdf_text(path: Path) -> tuple[str, int]:
    import fitz

    parts, empty = [], 0
    with fitz.open(path) as doc:
        for n, page in enumerate(doc, 1):
            text = page.get_text("text").strip()
            if not text:
                empty += 1
            parts.append(PAGE_MARK.format(n=n) + "\n" + text)
    return "\n\n".join(parts) + "\n", empty


def docx_text(path: Path) -> str:
    import docx

    d = docx.Document(str(path))
    lines = [p.text for p in d.paragraphs]
    for table in d.tables:
        for row in table.rows:
            lines.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(lines) + "\n"


def xlsx_text(path: Path) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    lines = []
    try:
        for ws in wb.worksheets:
            lines.append(f"=== Лист {ws.title} ===")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if any(cells):
                    lines.append(" | ".join(cells).rstrip(" |"))
    finally:
        wb.close()
    return "\n".join(lines) + "\n"


def export(sources: list[Path], out: Path, force: bool = False) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"written": 0, "unchanged": 0, "skipped": [], "scanned_pages_without_text": []}
    for src in sources:
        for path in sorted(p for p in src.rglob("*") if p.is_file()):
            rel = Path(src.name) / path.relative_to(src)
            target = out / rel.with_name(rel.name + ".txt")
            ext = path.suffix.lower()
            if target.exists() and not force and target.stat().st_mtime >= path.stat().st_mtime:
                manifest["unchanged"] += 1
                continue
            try:
                if ext == ".pdf":
                    text, empty = pdf_text(path)
                    if empty:
                        manifest["scanned_pages_without_text"].append({"file": str(rel), "pages": empty})
                elif ext == ".docx":
                    text = docx_text(path)
                elif ext in (".xlsx", ".xlsm"):
                    text = xlsx_text(path)
                elif ext in (".txt", ".md"):
                    text = path.read_text(encoding="utf-8", errors="replace")
                else:
                    manifest["skipped"].append({"file": str(rel), "reason": f"формат {ext or 'без расширения'}"})
                    continue
            except Exception as exc:  # one broken file must not stop the export
                manifest["skipped"].append({"file": str(rel), "reason": f"{type(exc).__name__}: {exc}"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            manifest["written"] += 1
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def _watched_folders() -> list[Path]:
    """watched_folders from the server's config, if it can be read."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import config_loader

        cfg = config_loader.load_config() or {}
        return [Path(str(p)).resolve() for p in cfg.get("watched_folders") or []]
    except Exception:
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", type=Path, action="append", required=True, help="папка корпуса (можно несколько)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--force", action="store_true", help="перевыгрузить всё")
    args = ap.parse_args(argv)
    for src in args.src:
        if not src.is_dir():
            raise SystemExit(f"Нет папки {src}")
    if any(args.out.resolve() == s.resolve() or s.resolve() in args.out.resolve().parents for s in args.src):
        raise SystemExit("--out не должна быть внутри папки корпуса: агент grep найдёт там копии.")
    for watched in _watched_folders():
        if watched == args.out.resolve() or watched in args.out.resolve().parents:
            raise SystemExit(f"--out внутри наблюдаемой папки {watched}: watcher проиндексирует копии.")
    m = export(args.src, args.out, args.force)
    print(f"Записано {m['written']}, без изменений {m['unchanged']}, пропущено {len(m['skipped'])}, "
          f"PDF со страницами без текста {len(m['scanned_pages_without_text'])}. Подробно: {args.out / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
