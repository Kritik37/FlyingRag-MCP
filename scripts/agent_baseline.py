#!/usr/bin/env python3
"""Агентный замер (план, шаг 3 и «Уровень 2»): 50 задач через Claude Code.

Каждая задача прогоняется одним неинтерактивным запуском `claude -p` с
выводом stream-json. Записываются ответ, вызовы инструментов, ошибки
инструментов, токены, время и число ходов. Потом ответы сверяются с
разметкой из tasks.json, и строится таблица по группам задач.

Варианты (у агента всегда есть файлы и поиск по ним: Read, Grep, Glob):
  flyingrag  — плюс MCP-сервер Flyingrag из --mcp-config;
  grep       — без MCP, только текст корпуса из --corpus-text.

Команды:
  run     прогнать задачи и сохранить по файлу на задачу;
  score   сверить ответы с разметкой, записать scores.csv;
  report  таблица по группам; с --compare — рядом два прогона.

Пример (PowerShell, из корня репозитория):
  python scripts\\agent_baseline.py run --variant flyingrag `
      --mcp-config evaluation\\agent_baseline\\mcp.flyingrag.json `
      --corpus-text D:\\corpus_text --out runs\\baseline-asus
  python scripts\\agent_baseline.py score --out runs\\baseline-asus
  python scripts\\agent_baseline.py report --out runs\\baseline-asus

Скрипт ничего не меняет в индексе и в config.yaml.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TASKS = ROOT / "evaluation" / "agent_baseline" / "tasks.json"
DEFAULT_RULES = ROOT / "evaluation" / "agent_baseline" / "rules.txt"
FILE_TOOLS = ["Read", "Grep", "Glob"]
# Everything else that could answer from outside the corpus or change files.
DENIED_TOOLS = ["Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"]
GROUP_ORDER = ["semantic", "clause", "identifier", "table", "complex", "drawing", "absent"]
GROUP_NAMES = {
    "semantic": "смысловой поиск", "clause": "пункты и цитаты", "identifier": "шифры",
    "table": "таблицы", "complex": "комплексные", "drawing": "чертежи и сканы",
    "absent": "нет в корпусе",
}


# ── tasks ────────────────────────────────────────────────────────────────────

def load_tasks(path: Path, only: list[str] | None = None) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = data["tasks"] if isinstance(data, dict) else data
    ids = [t["id"] for t in tasks]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise SystemExit(f"Повторяются id задач: {sorted(dupes)}")
    if only:
        wanted = set(only)
        missing = wanted - set(ids)
        if missing:
            raise SystemExit(f"Нет таких задач: {sorted(missing)}")
        tasks = [t for t in tasks if t["id"] in wanted]
    return tasks


# ── run ──────────────────────────────────────────────────────────────────────

def resolve_claude(name: str) -> str:
    """Full path of the Claude Code launcher.

    On Windows an npm install leaves claude.cmd, which CreateProcess finds
    only by its full path; the native installer leaves claude.exe.
    """
    if Path(name).is_file():
        return str(Path(name))
    found = shutil.which(name)
    if found is None:
        raise SystemExit(f"Не найден {name}: установите Claude Code или укажите --claude.")
    return found


def build_command(task: dict, args) -> list[str]:
    allowed = list(FILE_TOOLS)
    cmd = [args.claude, "-p", task["prompt"], "--output-format", "stream-json", "--verbose",
           "--strict-mcp-config", "--max-turns", str(args.max_turns)]
    if args.variant == "flyingrag":
        cmd += ["--mcp-config", str(args.mcp_config)]
        allowed.append(f"mcp__{args.server_name}")
    if args.model:
        cmd += ["--model", args.model]
    if args.max_budget_usd:
        cmd += ["--max-budget-usd", str(args.max_budget_usd)]
    rules = Path(args.rules).read_text(encoding="utf-8").strip()
    if args.variant == "grep" or args.corpus_text:
        rules += ("\nТекст документов корпуса лежит в текущей папке: один .txt на документ, "
                  "страницы PDF отмечены строками «=== Страница N ===».")
    cmd += ["--append-system-prompt", rules]
    cmd += ["--allowedTools", ",".join(allowed), "--disallowedTools", ",".join(DENIED_TOOLS)]
    return cmd


def parse_stream(lines) -> dict:
    """Summary of one `claude -p --output-format stream-json --verbose` run."""
    calls: dict[str, int] = {}
    tool_errors = 0
    result: dict = {}
    mcp_status: dict[str, str] = {}
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            for server in event.get("mcp_servers") or []:
                if isinstance(server, dict):
                    mcp_status[str(server.get("name"))] = str(server.get("status"))
        elif kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name") or "?")
                    calls[name] = calls.get(name, 0) + 1
        elif kind == "user":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    tool_errors += 1
        elif kind == "result":
            result = event
    usage = result.get("usage") or {}
    tokens = {k: int(usage.get(k) or 0) for k in
              ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
    return {
        "answer": result.get("result") or "",
        "finished": bool(result) and not result.get("is_error", False),
        "stop": result.get("subtype") or ("no_result" if not result else ""),
        "num_turns": result.get("num_turns"),
        "duration_ms": result.get("duration_ms"),
        "cost_usd": result.get("total_cost_usd"),
        "tokens": tokens,
        "tokens_total": sum(tokens.values()),
        "tool_calls": calls,
        "tool_calls_total": sum(calls.values()),
        "mcp_calls": sum(n for name, n in calls.items() if name.startswith("mcp__")),
        "tool_errors": tool_errors,
        "mcp_status": mcp_status,
    }


def run_one(task: dict, args, out_dir: Path) -> dict:
    cmd = build_command(task, args)
    cwd = str(args.corpus_text) if args.corpus_text else None
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=args.timeout, stdin=subprocess.DEVNULL)
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr, code = f"timeout after {args.timeout} s", None
    wall = time.monotonic() - started
    summary = parse_stream(stdout.splitlines())
    record = {"id": task["id"], "group": task["group"], "variant": args.variant,
              "run_id": getattr(args, "run_id", ""), "settings_sha256": getattr(args, "settings_sha256", ""),
              "prompt": task["prompt"], "exit_code": code, "wall_s": round(wall, 2),
              "stderr_tail": stderr[-2000:] if stderr else "", **summary}
    (out_dir / "raw").mkdir(parents=True, exist_ok=True)
    (out_dir / "raw" / f"{task['id']}.jsonl").write_text(stdout or "", encoding="utf-8")
    (out_dir / f"{task['id']}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1),
                                                encoding="utf-8")
    return record


def cmd_run(args) -> int:
    if args.variant == "flyingrag" and not args.mcp_config:
        raise SystemExit("Для варианта flyingrag нужен --mcp-config.")
    if args.variant == "grep" and not args.corpus_text:
        raise SystemExit("Для варианта grep нужен --corpus-text (папка из scripts/export_text_for_grep.py).")
    if args.mcp_config and not Path(args.mcp_config).is_file():
        raise SystemExit(f"Нет файла {args.mcp_config}")
    if args.corpus_text and not Path(args.corpus_text).is_dir():
        raise SystemExit(f"Нет папки {args.corpus_text}")
    # Claude Code runs in the corpus text folder, so a relative --mcp-config
    # would be looked up there and the server silently left out.
    for name in ("mcp_config", "corpus_text", "out", "tasks", "rules"):
        if getattr(args, name, None):
            setattr(args, name, Path(getattr(args, name)).resolve())
    if not args.dry_run:
        args.claude = resolve_claude(args.claude)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(args.tasks, args.only)
    settings = {
        "variant": args.variant, "model": args.model, "max_turns": args.max_turns,
        "max_budget_usd": args.max_budget_usd, "timeout": args.timeout,
        "mcp_config": str(args.mcp_config or ""), "mcp_config_sha256": _sha256(args.mcp_config) if args.mcp_config else "",
        "corpus_text": str(args.corpus_text or ""),
        "corpus_text_sha256": _tree_sha256(args.corpus_text) if args.corpus_text else "",
        "corpus_id": args.corpus_id or "", "server_commit": args.server_commit or "",
        "rules_sha256": _sha256(args.rules),
        "tasks": str(args.tasks), "tasks_sha256": _sha256(args.tasks), "git": _git_revision(),
        "claude_version": "" if args.dry_run else _claude_version(args.claude),
    }
    previous = _check_resume(out_dir, settings)
    settings_sha = _settings_sha(settings)
    run_id = (previous or {}).get("run_id") or f"{time.strftime('%Y%m%d-%H%M%S')}-{settings_sha[:8]}"
    (out_dir / "run.json").write_text(json.dumps(
        {**settings, "settings_sha256": settings_sha, "run_id": run_id,
         "started": time.strftime("%Y-%m-%d %H:%M:%S")},
        ensure_ascii=False, indent=1), encoding="utf-8")
    args.settings_sha256, args.run_id = settings_sha, run_id
    for n, task in enumerate(tasks, 1):
        done = out_dir / f"{task['id']}.json"
        if done.exists() and not args.force:
            print(f"[{n}/{len(tasks)}] {task['id']}: уже есть, пропускаю (--force, чтобы перезапустить)")
            continue
        if args.dry_run:
            print(" ".join(_quote(c) for c in build_command(task, args)))
            continue
        rec = run_one(task, args, out_dir)
        if args.variant == "flyingrag" and rec.get("mcp_status", {}).get(args.server_name) != "connected":
            print(f"  ВНИМАНИЕ: сервер {args.server_name} не подключён в этой задаче "
                  f"({rec.get('mcp_status') or 'нет сведений'}); проверьте --mcp-config.")
        print(f"[{n}/{len(tasks)}] {task['id']}: {'ок' if rec['finished'] else rec['stop']}, "
              f"вызовов {rec['tool_calls_total']} (MCP {rec['mcp_calls']}), "
              f"токенов {rec['tokens_total']}, {rec['wall_s']} с")
    return 0


# Settings a finished task in the folder must have been run with: answers from
# another commit, model or task file would be mixed into one comparison.
RESUME_KEYS = ("variant", "model", "max_turns", "max_budget_usd", "timeout", "mcp_config",
               "mcp_config_sha256", "corpus_text", "corpus_text_sha256", "corpus_id", "server_commit",
               "rules_sha256", "tasks_sha256", "git", "claude_version")


def _sha256(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def _tree_sha256(folder) -> str:
    """One digest over every file's relative path and content."""
    h = hashlib.sha256()
    root = Path(folder)
    for p in sorted(x for x in root.rglob("*") if x.is_file()):
        h.update(p.relative_to(root).as_posix().encode("utf-8") + b"\0")
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def _settings_sha(settings: dict) -> str:
    picked = {k: str(settings.get(k, "")) for k in RESUME_KEYS}
    return hashlib.sha256(json.dumps(picked, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _run_settings_sha(out_dir: Path) -> str:
    try:
        return json.loads((out_dir / "run.json").read_text(encoding="utf-8")).get("settings_sha256", "")
    except (OSError, ValueError):
        return ""


def _claude_version(claude: str) -> str:
    try:
        return subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL).stdout.strip()
    except Exception:
        return ""


def _check_resume(out_dir: Path, settings: dict) -> dict | None:
    """The earlier run.json when the folder may be continued; refuses a mix of settings.

    A folder holds one set of settings only: --force reruns its tasks but never
    under other settings, so an interrupted rerun cannot leave a mix behind.
    """
    previous_path = out_dir / "run.json"
    if not previous_path.exists():
        return None
    try:
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if not any(p.name != "run.json" for p in out_dir.glob("*.json")):
        return None
    changed = [k for k in RESUME_KEYS if str(previous.get(k, "")) != str(settings.get(k, ""))]
    if changed:
        raise SystemExit(
            f"В {out_dir} уже есть ответы, снятые с другими настройками ({', '.join(changed)}). "
            "Возьмите новую папку --out: в одной папке только один набор настроек.")
    return previous


def _quote(part: str) -> str:
    return part if re.fullmatch(r"[\w./:\\=,-]+", part) else json.dumps(part, ensure_ascii=False)


def _git_revision() -> str:
    try:
        return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return ""


# ── score ────────────────────────────────────────────────────────────────────

ABSENT_MARKERS = ("ответа нет", "не найден", "не нашёл", "не нашел", "не удалось найти", "отсутству",
                  "нет в документ", "нет в корпус", "нет в индекс", "не содержит", "не встречает",
                  "не проиндексир", "нет такого", "нет данных")


def _norm(text: str) -> str:
    text = (text or "").replace("\u00a0", " ").replace("ё", "е").replace("Ё", "Е")
    text = text.replace("×", "x").replace("х", "x").replace("Х", "x")
    text = text.replace("²", "2").replace("³", "3")
    return re.sub(r"\s+", " ", text).casefold()


def _numbers(text: str) -> list[float]:
    found = []
    for m in re.finditer(r"(?<![\w.])\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|(?<![\w.])\d+(?:[.,]\d+)?", text):
        raw = m.group(0).replace(" ", "").replace("\u00a0", "").replace(",", ".")
        try:
            found.append(float(raw))
        except ValueError:
            pass
    return found


def check(task: dict, answer: str) -> dict:
    """Automatic checks for the fields filled in task['expect']; None = not checked."""
    exp = task.get("expect") or {}
    text = _norm(answer)
    out: dict[str, bool | None] = {}
    if exp.get("absent"):
        out["absent"] = any(m in text for m in ABSENT_MARKERS)
    docs = [d for d in exp.get("docs") or [] if d]
    out["docs"] = any(_norm(d) in text for d in docs) if docs else None
    all_of = [d for d in exp.get("all_of") or [] if d]
    out["all_of"] = all(_norm(d) in text for d in all_of) if all_of else None
    clause = exp.get("clause")
    if clause:
        pattern = r"(?<![\d.])" + re.escape(_norm(str(clause))) + r"(?!\.?\d)"
        out["clause"] = re.search(pattern, text) is not None
    else:
        out["clause"] = None
    page = exp.get("page")
    if page not in (None, ""):
        pattern = r"(?:стр\w*|с\.|страниц\w*|page|p\.)\s*\.?\s*" + re.escape(str(page)) + r"(?!\d)"
        out["page"] = re.search(pattern, text) is not None
    else:
        out["page"] = None
    number = exp.get("number")
    unit = exp.get("unit")
    out["ambiguous"] = None
    if number not in (None, ""):
        target = float(number)
        tol = abs(target) * float(exp.get("tolerance", 0.01)) or 1e-9
        # With a unit, only numbers written with that unit are candidate
        # answers. The right one among several others, or the right number
        # standing apart from the unit, is left to a person.
        if unit:
            candidates = _numbers_with_unit(answer or "", unit)
            hit = any(abs(n - target) <= tol for n in candidates)
            others = any(abs(n - target) > tol for n in candidates)
            loose = not hit and any(abs(n - target) <= tol for n in _numbers(answer or ""))
            out["number"] = hit
            out["ambiguous"] = bool((hit and others) or loose)
        else:
            out["number"] = any(abs(n - target) <= tol for n in _numbers(answer or ""))
            out["ambiguous"] = False
    else:
        out["number"] = None
    out["unit"] = (_norm(unit) in text) if unit else None
    return out


def _numbers_with_unit(text: str, unit: str) -> list[float]:
    """Numbers directly followed by the unit (a space allowed between them)."""
    norm_unit = _norm(unit)
    found = []
    norm_text = text.replace("\u00a0", " ")
    for m in re.finditer(r"(?<![\w.])\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d+)?|(?<![\w.])\d+(?:[.,]\d+)?", norm_text):
        tail = _norm(norm_text[m.end():m.end() + len(unit) + 4]).lstrip()
        rest = tail[len(norm_unit):]
        if tail.startswith(norm_unit) and not (rest and rest[0].isalnum()):
            try:
                found.append(float(m.group(0).replace(" ", "").replace(",", ".")))
            except ValueError:
                pass
    return found


def cmd_score(args) -> int:
    out_dir = Path(args.out)
    tasks = {t["id"]: t for t in load_tasks(args.tasks)}
    path = out_dir / "scores.csv"
    manual: dict[str, str] = {}
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f, delimiter=";"):
                if row.get("manual", "").strip():
                    manual[row["id"]] = row["manual"].strip()
    expected = _run_settings_sha(out_dir)
    stray = []
    fields = ["id", "group", "status", "auto", "manual", "final", "absent", "docs", "all_of",
              "clause", "page", "number", "unit", "review", "tool_calls", "mcp_calls", "tool_errors",
              "tokens", "seconds", "finished", "answer"]
    rows = []
    for tid, task in tasks.items():
        rec_path = out_dir / f"{tid}.json"
        if not rec_path.exists():
            continue
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        if expected and rec.get("settings_sha256") != expected:
            stray.append(tid)
            continue
        checks = check(task, rec.get("answer", ""))
        ambiguous = checks.pop("ambiguous", None)
        filled = [v for v in checks.values() if v is not None]
        auto = "" if not filled else ("1" if rec.get("finished") and all(filled) else "0")
        rest_ok = all(v for k, v in checks.items() if k not in ("number", "unit") and v is not None)
        if ambiguous and rec.get("finished") and rest_ok:
            auto = ""  # the number is there but not cleanly with its unit: a person decides
        man = manual.get(tid, "")
        rows.append({
            "id": tid, "group": task["group"], "status": task.get("status", ""),
            "auto": auto, "manual": man, "final": man or auto,
            **{k: "" if v is None else int(v) for k, v in checks.items()},
            "review": "1" if ambiguous else "",
            "tool_calls": rec.get("tool_calls_total", 0), "mcp_calls": rec.get("mcp_calls", 0),
            "tool_errors": rec.get("tool_errors", 0), "tokens": rec.get("tokens_total", 0),
            "seconds": round((rec.get("duration_ms") or rec.get("wall_s", 0) * 1000) / 1000, 1),
            "finished": int(bool(rec.get("finished"))),
            "answer": (rec.get("answer") or "").replace("\r", " ").replace("\n", " ")[:600],
        })
    if stray:
        raise SystemExit(f"В {out_dir} ответы, снятые с другими настройками, чем в run.json: "
                         f"{', '.join(stray)}. Такую папку оценивать нельзя, прогоните заново в новой --out.")
    # utf-8-sig and ";" so Excel opens it as a table with Cyrillic intact.
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter=";")
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})
    unscored = sum(1 for r in rows if r["final"] == "")
    review = sum(1 for r in rows if r["review"] and not r["manual"])
    print(f"{path}: {len(rows)} задач, без оценки {unscored} "
          f"(разметка пустая или review=1: заполните expect или колонку manual 1/0).")
    if review:
        print(f"  {review} с верным числом рядом с другими числами той же единицы или без своей "
              f"единицы (review=1): оцените вручную.")
    return 0


# ── report ───────────────────────────────────────────────────────────────────

def _summary(out_dir: Path) -> dict[str, dict]:
    path = out_dir / "scores.csv"
    if not path.exists():
        raise SystemExit(f"Нет {path}: сначала score.")
    groups: dict[str, dict] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            for key in (row["group"], "_all"):
                g = groups.setdefault(key, {"n": 0, "scored": 0, "ok": 0, "calls": 0, "mcp": 0,
                                            "errors": 0, "tokens": 0, "seconds": 0.0, "unfinished": 0})
                g["n"] += 1
                if row["final"] in ("0", "1"):
                    g["scored"] += 1
                    g["ok"] += int(row["final"])
                g["calls"] += int(row["tool_calls"] or 0)
                g["mcp"] += int(row["mcp_calls"] or 0)
                g["errors"] += int(row["tool_errors"] or 0)
                g["tokens"] += int(row["tokens"] or 0)
                g["seconds"] += float(row["seconds"] or 0)
                g["unfinished"] += 1 - int(row["finished"] or 0)
    return groups


def _cells(g: dict | None) -> list[str]:
    if not g or not g["n"]:
        return ["—"] * 5
    acc = f"{g['ok']}/{g['scored']}" if g["scored"] else "нет разметки"
    n = g["n"]
    return [acc, f"{g['calls'] / n:.1f} ({g['mcp'] / n:.1f})", f"{g['tokens'] / n / 1000:.1f}k",
            f"{g['seconds'] / n:.0f}", str(g["errors"] + g["unfinished"])]


def cmd_report(args) -> int:
    runs = [Path(args.out)] + [Path(p) for p in (args.compare or [])]
    sums = [_summary(r) for r in runs]
    head = ["группа"]
    for r in runs:
        name = r.name
        head += [f"{name}: верно", "вызовов (MCP)", "токенов", "с", "сбои"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for key in GROUP_ORDER + ["_all"]:
        if not any(key in s for s in sums):
            continue
        row = [GROUP_NAMES.get(key, "всего" if key == "_all" else key)]
        for s in sums:
            row += _cells(s.get(key))
        lines.append("| " + " | ".join(row) + " |")
    text = "\n".join(lines) + "\n\nверно: правильных из размеченных; вызовов: среднее на задачу, в скобках MCP; " \
                              "токенов: среднее на задачу; с: среднее время; сбои: ошибки инструментов и незавершённые прогоны.\n"
    print(text)
    (Path(args.out) / "report.md").write_text(text, encoding="utf-8")
    return 0


# ── cli ──────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="прогнать задачи")
    run.add_argument("--variant", choices=["flyingrag", "grep"], required=True)
    run.add_argument("--out", required=True, help="папка прогона")
    run.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    run.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    run.add_argument("--mcp-config", type=Path, help="JSON с mcpServers для Claude Code")
    run.add_argument("--server-name", default="flying-rag", help="имя сервера в --mcp-config")
    run.add_argument("--corpus-text", type=Path, help="папка с текстом корпуса (рабочая папка агента)")
    run.add_argument("--model", default=os.environ.get("AGENT_BASELINE_MODEL", ""))
    run.add_argument("--max-turns", type=int, default=20)
    run.add_argument("--max-budget-usd", type=float, default=0, help="предел расходов на одну задачу, $")
    run.add_argument("--timeout", type=int, default=900, help="секунд на задачу")
    run.add_argument("--claude", default=os.environ.get("CLAUDE_BIN", "claude"))
    run.add_argument("--only", nargs="*", help="id задач")
    run.add_argument("--force", action="store_true",
                     help="перезапустить уже сделанные (только с теми же настройками)")
    run.add_argument("--corpus-id", default="", help="имя снимка корпуса, например acer-snapshot-2026-12-12")
    run.add_argument("--server-commit", default="", help="коммит FlyingRAG, на котором запущен сервер MCP")
    run.add_argument("--dry-run", action="store_true", help="только напечатать команды")
    run.set_defaults(func=cmd_run)

    score = sub.add_parser("score", help="сверить ответы с разметкой")
    score.add_argument("--out", required=True)
    score.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    score.set_defaults(func=cmd_score)

    report = sub.add_parser("report", help="таблица по группам")
    report.add_argument("--out", required=True)
    report.add_argument("--compare", nargs="*", help="другие папки прогонов для сравнения")
    report.set_defaults(func=cmd_report)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
