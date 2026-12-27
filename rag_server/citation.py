"""Fields an agent needs to cite a result without a second call (plan item 20).

Each search result gains, where they can be told:

- norm: the norm's designation, read from the document's file name
  ("СП 7.13130.2013 …pdf" → "СП 7.13130.2013");
- clause: the clause number, from a section "Пункт N" or from a normative
  passage that opens with its number ("7.2 Системы …" → "7.2");
- page and verbatim: the PDF page the matched passage is on, and that the
  passage was found there word for word. The store has no page field and
  adding one means reindexing, so the page is looked up in the PDF
  (rag_server.locator) for the returned results only, remembered in a small
  cache next to the metadata database, and only while the search's page
  budget lasts (citation.page_budget_ms, default 1500). A result whose page
  was not looked up in time simply has no page; locate_quote finds it.

source_path is the stable source identifier: locate_quote and get_table take
it, so the agent can return to the document without a new search.

Whether a norm is in force today cannot be told without an outside register,
so there is no such field.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

DEFAULT_PAGE_BUDGET_MS = 1500
_CLAUSE_SECTION = re.compile(r"^\s*(?:пункт|п\.)\s*(\d+(?:\.\d+){0,4})", re.IGNORECASE)
# A clause number opening a normative passage: "7.2 ", "5.3.1 ". One level
# ("7 ") is a heading or a table row as often as a clause, so two or more.
_CLAUSE_OPENING = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,3}){1,4})\.?\s+[А-ЯЁA-Zа-яё]")
# The same number at the start of a line of the surrounding context, for a
# passage that begins inside a clause. A capital letter must follow, so a
# numbered list item or a table row in lower case does not pass for a clause.
_CLAUSE_LINE = re.compile(r"(?m)^[ \t]*(\d{1,2}(?:\.\d{1,3}){1,4})\.?[ \t]+[А-ЯЁA-Z]")
CACHE_NAME = "citation_pages.db"


def _settings(cfg: dict | None) -> tuple[bool, float]:
    section = (cfg or {}).get("citation") or {}
    if not isinstance(section, dict):
        section = {}
    enabled = section.get("pages", True) is not False
    try:
        budget = float(section.get("page_budget_ms", DEFAULT_PAGE_BUDGET_MS))
    except (TypeError, ValueError):
        budget = DEFAULT_PAGE_BUDGET_MS
    return enabled, max(0.0, budget) / 1000.0


def norm_of(item: dict) -> str:
    from rag_server.named_norms import extract_norm_designations

    found = extract_norm_designations(str(item.get("file_name") or ""))
    return found[0] if found else ""


def clause_of(item: dict, norm: str) -> str:
    match = _CLAUSE_SECTION.match(str(item.get("section") or ""))
    if match:
        return match.group(1)
    if not norm:
        return ""
    passage = str(item.get("child_text") or item.get("quote") or "")
    match = _CLAUSE_OPENING.match(passage)
    if match:
        return match.group(1)
    return _clause_before(str(item.get("text") or ""), passage)


def _clause_before(context: str, passage: str) -> str:
    """The last clause that opens in the context before the passage starts.

    Chunks overlap and often start in the middle of a clause, even of a word,
    so the passage itself rarely opens with its number. The parent context
    around it usually holds the line where that clause begins.
    """
    if not context or not passage:
        return ""
    at = context.find(passage[:80])
    if at <= 0:
        return ""
    last = ""
    for match in _CLAUSE_LINE.finditer(context, 0, min(len(context), at + 20)):
        if match.start(1) >= at:
            break
        last = match.group(1)
    return last


class _PageCache:
    def __init__(self, path: Path | None):
        self.path = path

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=2)
        conn.execute("""CREATE TABLE IF NOT EXISTS pages (
            source_path TEXT NOT NULL, chunk_id TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
            page INTEGER, PRIMARY KEY (source_path, chunk_id, mtime_ns))""")
        return conn

    def get(self, key: tuple) -> tuple[bool, int | None]:
        if self.path is None:
            return False, None
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT page FROM pages WHERE source_path=? AND chunk_id=? AND mtime_ns=?",
                    key).fetchone()
        except sqlite3.Error:
            return False, None
        return (True, row[0]) if row else (False, None)

    def put(self, key: tuple, page: int | None) -> None:
        if self.path is None:
            return
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO pages VALUES (?, ?, ?, ?)", (*key, page))
        except sqlite3.Error:
            pass


def _cache_key(item: dict) -> tuple | None:
    path = str(item.get("source_path") or "")
    chunk = str(item.get("chunk_id") or "")
    if not path.lower().endswith(".pdf") or not chunk:
        return None
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return None
    return (path, chunk, mtime)


def _lookup_page(item: dict) -> int | None:
    from rag_server.locator import locate_quote

    path = str(item["source_path"])
    passage = str(item.get("child_text") or item.get("text") or "")
    # Keep the longest-probe-first rule, but avoid scanning the remaining
    # pages for a second and third occurrence we would discard.
    answer = locate_quote(path, passage, allowed=[path], first_only=True)
    if answer.get("status", "").startswith(("unavailable:", "unreadable:")):
        raise OSError("PDF page lookup unavailable")
    pages = answer.get("pages") or []
    return int(pages[0]) if answer.get("status") == "found" and pages else None


def add_citations(results: Any, meta_path: Path | None = None, cfg: dict | None = None,
                  trace: dict | None = None) -> Any:
    """Results with norm, clause, page and verbatim where they can be told."""
    if not isinstance(results, list):
        return results
    pages_on, budget = _settings(cfg)
    cache = _PageCache(Path(meta_path).parent / CACHE_NAME if meta_path else None)
    deadline = time.monotonic() + budget
    stats = {"looked_up": 0, "cached": 0, "over_budget": 0}
    out = []
    for item in results:
        if not isinstance(item, dict) or not ({"text", "child_text"} & item.keys()):
            out.append(item)
            continue
        item = dict(item)
        norm = norm_of(item)
        if norm:
            item["norm"] = norm
        clause = clause_of(item, norm)
        if clause:
            item["clause"] = clause
        key = _cache_key(item) if pages_on else None
        if key is not None:
            hit, page = cache.get(key)
            if hit:
                stats["cached"] += 1
            elif time.monotonic() < deadline:
                stats["looked_up"] += 1
                try:
                    page = _lookup_page(item)
                    cache.put(key, page)
                    hit = True
                except Exception:
                    # A file that could not be opened this time (locked by a
                    # sync, being replaced) is not remembered as "no page":
                    # the next search tries again.
                    stats["failed"] = stats.get("failed", 0) + 1
            else:
                stats["over_budget"] += 1
            if hit:
                item["verbatim"] = page is not None
                if page is not None:
                    item["page"] = page
        out.append(item)
    if trace is not None:
        trace["citation_pages"] = stats
    return out
