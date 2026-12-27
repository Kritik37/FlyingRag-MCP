# -*- coding: utf-8 -*-
"""How much a file's move changes its ranking score, by the path alone.

WHY THIS EXISTS
---------------
After a move the chunks of a file keep their text and their vectors, but the
ranker still reads the path: `lexical_bonus` counts query words found in the
file name and folders, and `path_bonus` rewards or penalises a project
discipline (ОВ, ВК, ЭОМ, СПЗ) by what the path says. On the Acer rehearsal
(ACER-15, move-1) the moved copy sat at places 19 and 31 of the pool where the
old copy had been in the answer. This script shows whether the path explains
that: it scores the same chunk under the old and the new path and prints the
difference. A positive delta means the old folder names were worth that much
score to this query; compare it with the gap to the third document in the
search trace (`concentrate_sources` keeps three).

Nothing is read from the index; the result depends only on the inputs.

    python scripts/move_score_delta.py --query "..." --old "D:/Work/.../a.pdf" \
        --new "E:/Archive/.../a.pdf" [--dataset project] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rag_server.query_router import route_query  # noqa: E402
from rag_server.retrieval_quality import lexical_bonus, path_bonus  # noqa: E402


def _row(path: str) -> dict:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    # No text: the chunk text is the same before and after a move, so only the
    # file name and folders can make the two scores differ.
    return {"source_path": path, "file_name": name, "text": ""}


def path_score(query: str, path: str, dataset: str | None) -> dict:
    row = _row(path)
    lex = lexical_bonus(query, row)
    pb = path_bonus(query, row, dataset)
    return {"path": path, "lexical_from_path": lex, "path_bonus": pb,
            "total": round(lex + pb, 4)}


def compare(query: str, old: str, new: str, dataset: str | None = None) -> dict:
    route = route_query(query, explicit_dataset=dataset)
    used = route.dataset
    before = path_score(query, old, used)
    after = path_score(query, new, used)
    return {
        "query": query,
        "route": route.route,
        "dataset": used,
        "folder_filter": route.folder_filter,
        "old": before,
        "new": after,
        "delta_old_minus_new": round(before["total"] - after["total"], 4),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--query", required=True)
    ap.add_argument("--old", required=True, help="path before the move")
    ap.add_argument("--new", required=True, help="path after the move")
    ap.add_argument("--dataset", default=None, help="as passed to search_documents")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = compare(args.query, args.old, args.new, args.dataset)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"route {out['route']}, dataset {out['dataset']}, folder {out['folder_filter']}")
        for side in ("old", "new"):
            s = out[side]
            print(f"{side}: lexical {s['lexical_from_path']:+.4f}  path {s['path_bonus']:+.4f}"
                  f"  total {s['total']:+.4f}  {s['path']}")
        print(f"old - new: {out['delta_old_minus_new']:+.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
