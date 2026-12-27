"""Recognise a norm the query names outright.

A designation is document *identity*, and the lexical channel reads chunk text.
Measured on the corpus: СП 484.1311500 carries its own designation in 2% of its
chunks, while 93 other documents cite it — so a query that spells the number out
retrieves everything that references the norm and hardly ever the norm itself.
It sat at rank 40 for a query naming it.

What is extracted here is used as a document filter, so the surrounding
retrieval can run one extra restricted read and put the named document's own
best passages into the pool. Fusion still decides where they land.
"""
from __future__ import annotations

import re
from pathlib import PureWindowsPath

# Written the way file names are: "СП 484.1311500.2020.docx", "ГОСТ Р 59972-2021".
MARKERS = {
    "сп": "СП",
    "снип": "СНиП",
    "гост": "ГОСТ",
    "гост р": "ГОСТ Р",
    "санпин": "СанПиН",
    "всн": "ВСН",
    "рд": "РД",
    "сто": "СТО",
}

_MARKER_ALT = "гост\\s*р|гост|снип|санпин|всн|сп|сто|рд"
_DESIGNATION_RE = re.compile(
    rf"(?<![а-яa-z0-9])({_MARKER_ALT})\s*№?\s*(\d+(?:[.\-]\d+)*)",
    re.IGNORECASE,
)
# 123-ФЗ, 384-ФЗ — the number carries the identity, the suffix marks it as one.
_FEDERAL_LAW_RE = re.compile(r"(?<![\w.])(\d{1,4})\s*-\s*фз(?![\w])", re.IGNORECASE)


def _canonical_marker(raw: str) -> str:
    key = re.sub(r"\s+", " ", raw.casefold()).strip()
    return MARKERS.get(key, MARKERS.get(key.replace(" ", ""), raw.upper()))


def without_norm_designations(query: str) -> str:
    """Remove literal citations while leaving adjacent project codes intact."""
    return _FEDERAL_LAW_RE.sub(" ", _DESIGNATION_RE.sub(" ", query))


def extract_norm_designations(query: str) -> list[str]:
    """Designations named in the query, in order, without duplicates.

    A bare number is only a designation when a marker introduces it: "расход 60
    м3/ч" must not drag in СП 60, and "пункт 7.4.1" is a reference inside a
    document, not the name of one.
    """
    text = re.sub(r"\s+", " ", str(query or "").replace("ё", "е"))
    found: list[str] = []

    for match in _DESIGNATION_RE.finditer(text):
        designation = f"{_canonical_marker(match.group(1))} {match.group(2)}"
        if designation not in found:
            found.append(designation)

    for match in _FEDERAL_LAW_RE.finditer(text):
        designation = f"{match.group(1)}-ФЗ"
        if designation not in found:
            found.append(designation)

    return found


def _document_key(row):
    """Copies of the same designated edition can occur in PDF and DOCX."""
    stem = PureWindowsPath(row.get("file_name") or "").stem.strip()
    if _DESIGNATION_RE.fullmatch(stem) and re.search(r"[.-](?:19|20)\d{2}$", stem):
        return "edition", stem.casefold()
    return "path", row.get("source_path") or row.get("file_name")


def preserve_coverage(query: str, expansions: list[str], pool: list[dict],
                      ranked: list[dict]) -> list[dict]:
    """Keep one relevant primary source when the reranker favors documents citing it.

    Never change the leading answer. A route suggestion can only replace a
    duplicate source. Explicit user requests can also take the final slot.
    """
    if len(ranked) < 2:
        return ranked
    requested = extract_norm_designations(query)
    planned = extract_norm_designations(" ".join(expansions))
    if not requested and len(planned) != 1:
        return ranked
    guide = bool(re.search(r"\bметодическ\w*\s+рекомендац", query, re.I))
    output = list(ranked)

    def matches(row, designation):
        name = row.get("file_name") or ""
        if guide != bool(re.search(r"\bметодическ\w*\s+рекомендац", name, re.I)):
            return False
        if not guide and not name.casefold().startswith(designation.casefold()):
            return False
        return any(value == designation or value.startswith(designation + ".")
                   or value.startswith(designation + "-")
                   for value in extract_norm_designations(name))

    for designation in requested or planned:
        if any(matches(row, designation) for row in output):
            continue
        candidates = [row for row in pool if matches(row, designation)
                      and (row.get("rerank_score") or 0) >= 0.35]
        if not candidates:
            continue
        best = max(candidates, key=lambda row: row["rerank_score"])
        paths = [_document_key(row) for row in output]
        # A retrieved source can fill only one reserved slot. Preserve
        # distinct answers in the original order, including the first one.
        index = next((i for i in reversed(range(1, len(paths))) if paths[i] in paths[:i]), None)
        if index is None and requested:
            index = next((i for i in reversed(range(1, len(paths)))
                          if not any(matches(output[i], d) for d in requested)), None)
        if index is not None:
            output.pop(index)
            output.append(best)
    return output
