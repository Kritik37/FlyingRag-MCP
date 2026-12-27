"""One answer shape per tool, declared as an MCP outputSchema (plan item 19).

search_documents used to answer in four shapes: a list of results, an object
with results and visual, an object with debug and results, and a list holding
one error. The agent had to guess which came back. Now every tool answers with
an object:

- search_documents, search_rules and graph_neighbors: {"results": [...]} plus,
  when they apply, "visual", "debug" and, for an error or a refusal, "error",
  "error_code", "status" and "action" next to an empty "results".
- every other tool: the object it already returned.

The schemas name the fields an agent reads and stay open (additionalProperties)
so a field added later does not make a valid answer fail a client's check. An
open schema also lets a field nobody returns pass unnoticed, so
tests/test_tool_contract.py checks that every field named here does occur.
A field whose type is not fixed in every code path is described without a type.
"""
from __future__ import annotations

from typing import Any


def error_result(error_code: str, error: str, action: str) -> dict:
    """The shape of every failure the agent receives, the same as blocked_result:
    a readable `error`, a stable `error_code`, `status` and the `action` that
    clears it."""
    return {"error": error, "error_code": error_code, "status": "error", "action": action}


LIST_TOOLS = frozenset({"search_documents", "search_rules", "graph_neighbors"})

_ERROR_PROPERTIES: dict[str, dict] = {
    "error": {"description": "What went wrong, without local paths. Present only on an error or a refusal."},
    "error_code": {"description": "Stable code of the error or refusal, e.g. norm_not_found, invalid_argument."},
    "status": {"description": "error or blocked on an error or refusal; some tools also report their own status here."},
    "action": {"description": "What to do next after an error or refusal."},
}

_SEARCH_RESULT = {
    "type": "object",
    "properties": {
        "file_name": {"description": "Document file name."},
        "source_path": {"description": "Stable source identifier: the indexed path. Pass it to locate_quote or get_table."},
        "doc_id": {"description": "Document id in the index (detail: full)."},
        "section": {"description": "Section or 'Пункт N' when a named clause was cut from the norm."},
        "quote": {"type": "string", "description": "The passage that matched (brief answers)."},
        "text": {"type": "string", "description": "The surrounding context (detail: full)."},
        "child_text": {"type": "string", "description": "The passage that matched (detail: full)."},
        "score": {"description": "Relevance score, higher is better."},
        "norm": {"type": "string", "description": "Designation of the norm the document is, e.g. СП 7.13130.2013."},
        "clause": {"type": "string", "description": "Clause number of the passage, e.g. 7.2."},
        "page": {"type": "integer", "description": "PDF page the passage is on."},
        "verbatim": {"type": "boolean", "description": "true: the passage was found word for word in the PDF; false: looked up and not found."},
        "match_quality": {"enum": ["strong", "weak", "none"],
                          "description": "First result only: how well the whole answer matches the question."},
        "match_hint": {"type": "string", "description": "First result only: what to do next when match_quality is not strong."},
        "evidence_status": {"description": "partial when a norm, clause or number asked for was not confirmed in the text."},
    },
}


def _list_schema(item: dict | None = None, **extra: dict) -> dict:
    return {
        "type": "object",
        "properties": {
            "results": {"type": "array", "items": item or {"type": "object"},
                        "description": "Results, best first. Empty on an error or when nothing was found."},
            **extra,
            **_ERROR_PROPERTIES,
        },
        "required": ["results"],
        "additionalProperties": True,
    }


def _object_schema(**properties: str) -> dict:
    return {
        "type": "object",
        "properties": {
            # The tool's own words win: `status` means more than "error" here.
            **_ERROR_PROPERTIES,
            **{name: {"description": text} for name, text in properties.items()},
        },
        "additionalProperties": True,
    }


OUTPUT_SCHEMAS: dict[str, dict] = {
    "search_documents": _list_schema(
        _SEARCH_RESULT,
        visual={"type": "array", "description": "Drawing hits, when include_visual was set."},
        debug={"type": "object", "description": "Retrieval trace, when debug was set."}),
    "search_rules": _list_schema(),
    "graph_neighbors": _list_schema(),
    "list_indexed": _object_schema(
        summary="Totals over every file that matches the filter: total_files, total_chunks, "
                "showing, filter.",
        files="One page of files: file_name, format, chunk_count, status and, for a scan, ocr_method.",
        hint="Says that more files match than are shown; empty when all are shown."),
    "locate_quote": _object_schema(
        source_path="The file the quote was looked up in.",
        pages="Page numbers the quote is on; empty unless status is found.",
        status="found, not_found, not_indexed, unsupported_format (not a PDF), missing, too_large, "
               "unreadable or unavailable with the reason, no_document_given.",
        probe_words="How many words of the quote were matched on the page; 0 when nothing was.",
        page_count="Pages in the PDF, when it was opened."),
    "extract_structured_values": _object_schema(
        summary="label, source_like, scanned_parent_chunks, total_rows, returned_rows, note.",
        rows="Values found for the label: record, label, value, unit, confidence, evidence, "
             "line_no, source_path.",
        hint="Why there are no rows although the label is in the text."),
    "search_drawings": _object_schema(
        enabled="false when the visual index is turned off on this server.",
        results="Drawing hits.",
        scope="The dataset and folder filter that were applied.",
        hint="How to turn the visual index on, when it is off."),
    "sum_table_values": _object_schema(
        matched="Whether any table row matched the subject.",
        operation="sum, count, or list when the matching rows have no number or unit to add up.",
        field="The column that was added up.",
        total="The computed total.",
        total_formatted="The same total with thousands separated.",
        unit="Unit of a quantity total.",
        count="How many rows were counted.",
        rows_matched="How many rows matched the subject.",
        sources="Names of the files the rows came from.",
        status="VERIFIED, PARTIAL or MIXED_UNITS; error on an error.",
        totals_by_unit="With MIXED_UNITS: a total for each unit.",
        coverage="Which files were counted: parsed, unreadable, unreadable_reasons, set_aside, "
                 "hit_file_limit.",
        rows="A sample of the matching rows.",
        reason="Why there is no total.",
        candidate_files="With matched: false: files that were looked at.",
        hint="What to try next when nothing matched."),
    "get_table": _object_schema(
        matched="Whether a table was found and has rows left after the filters.",
        file="Name of the file the table is from.",
        source_path="The indexed path of that file.",
        columns="Column headers of the table.",
        rows="Rows of the current page.",
        total_rows="Rows in the table.",
        truncated="Whether more rows follow.",
        next_offset="Offset of the next page, when truncated.",
        sections="Section titles with the number of rows under each.",
        tables="Every table of the file, when there is more than one.",
        groups="With group_by: how many rows carry each value of the column.",
        status="VERIFIED next to groups; error on an error.",
        reason="Why no table was returned.",
        hint="What to try next when no file matched."),
    "find_occurrences": _object_schema(
        text="The text that was looked for.",
        total_matches="Every match in the corpus.",
        documents="Matches per document.",
        matches="One page of matches with snippets.",
        offset="Where this page starts.",
        returned="Matches on this page.",
        next_offset="Offset of the next page, when more follow."),
    "reindex_path": _object_schema(
        job_id="Id to pass to reindex_status.",
        status="started, or error when nothing was started.",
        path="The file or folder being indexed.",
        message="What happened, in words."),
    "reindex_status": _object_schema(
        job="One job, when job_id was given.",
        jobs="Recent jobs, when it was not."),
}

_GENERIC = _object_schema()


def output_schema(name: str) -> dict:
    return OUTPUT_SCHEMAS.get(name, _GENERIC)


def _is_error_item(item: Any) -> bool:
    return isinstance(item, dict) and bool(item.get("error")) and len(item) <= 6 \
        and not ({"text", "quote", "child_text", "file_name"} & item.keys())


def structured(name: str, result: Any) -> dict:
    """The tool's answer as one object of the tool's declared shape."""
    if name in LIST_TOOLS:
        if isinstance(result, list):
            if len(result) == 1 and _is_error_item(result[0]):
                return {**result[0], "results": []}
            return {"results": result}
        if isinstance(result, dict):
            return result if isinstance(result.get("results"), list) else {**result, "results": []}
        return {"results": []}
    if isinstance(result, dict):
        return result
    if isinstance(result, list):
        return {"results": result}
    return {"result": result}
