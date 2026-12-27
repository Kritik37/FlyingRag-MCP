# -*- coding: utf-8 -*-
"""HyDE (Hypothetical Document Embeddings) — pre-retrieval query expansion.

DORMANT BY DEFAULT. Controlled entirely by config.yaml -> hyde.enabled (false).
When disabled (or on ANY error) generate_hypothetical() returns None and the
caller transparently falls back to the raw query, so behaviour is unchanged and
the live index / MCP server are never at risk.

Idea: instead of embedding the user's short question, ask an LLM to write a
short *hypothetical answer passage* in the language of the corpus (normative
Russian) and embed THAT. The hypothetical passage lives much closer to the real
document chunks in embedding space, which lifts recall on paraphrased / lay
queries (e.g. "роторный рекуператор" -> "утилизация теплоты вытяжного воздуха").

Backends (config hyde.backend):
  * "off"  — disabled (default).
  * "npu"  — local lemonade LLM on the NPU (no network, no rate limit).
             Reuses the rules model (qwen3.5-9b-FLM) already loaded on backend.
  * "api"  — external OpenAI-compatible provider (OpenRouter etc.), key from
             env HYDE_API_KEY or OPENROUTER_API_KEY. The query text goes to
             the provider, so an address off this machine also needs
             hyde.allow_external: true; without it nothing is sent.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent

_PROMPT = (
    "Ты — инженер-нормоконтролёр. Напиши один короткий абзац (3–5 предложений) "
    "так, как он мог бы выглядеть в тексте российского нормативного или проектного "
    "документа (СП, ГОСТ, рабочая документация), отвечающего на запрос ниже. "
    "Пиши терминами норматива, без вводных слов и без ссылок на источник.\n\n"
    "Запрос: {q}\n\nФрагмент:"
)


def _hyde_cfg() -> dict:
    """The hyde section of the config the runtime uses (FLYING_RAG_CONFIG,
    FLYING_RAG_HOME), not of a config.yaml that happens to sit next to the
    code. A config that cannot be read means HyDE is off."""
    try:
        from config_loader import load_config
        section = load_config().get("hyde") or {}
    except Exception:
        return {}
    return section if isinstance(section, dict) else {}


def _endpoint(cfg: dict, backend: str) -> str:
    if backend == "npu":
        return str(cfg.get("base_url") or "http://localhost:13305/api/v1")
    return str(cfg.get("base_url") or "https://openrouter.ai/api/v1")


def _allowed(cfg: dict, url: str) -> bool:
    """The query text leaves this machine only with hyde.allow_external: true."""
    from http_local import is_local
    return is_local(url) or cfg.get("allow_external") is True


def is_enabled() -> bool:
    cfg = _hyde_cfg()
    from config_loader import backend_name, flag
    backend = backend_name(cfg)
    if not flag(cfg, "enabled") or backend not in ("npu", "api"):
        return False
    return _allowed(cfg, _endpoint(cfg, backend))


def _chat(url: str, model: str, prompt: str, api_key: str | None,
          max_tokens: int, timeout: float) -> str | None:
    import json
    import urllib.request

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.3,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip() or None


def generate_hypothetical(query: str) -> str | None:
    """Return a hypothetical passage for `query`, or None if disabled/failed."""
    cfg = _hyde_cfg()
    from config_loader import backend_name, flag
    if not flag(cfg, "enabled"):
        return None
    backend = backend_name(cfg)
    if backend not in ("npu", "api"):
        return None
    url = _endpoint(cfg, backend)
    if not _allowed(cfg, url):
        print("[hyde] the endpoint is not on this machine and hyde.allow_external is not "
              "set; the query is not sent", file=sys.stderr)
        return None

    query = (query or "").strip()
    if not query:
        return None

    prompt = _PROMPT.format(q=query)
    max_tokens = int(cfg.get("max_tokens", 200))
    timeout = float(cfg.get("timeout_sec", 20))

    try:
        if backend == "npu":
            model = cfg.get("model") or "qwen3.5-9b-FLM"
            return _chat(url, model, prompt, api_key=None,
                         max_tokens=max_tokens, timeout=timeout)
        if backend == "api":
            model = cfg.get("model") or "google/gemma-4-31b-it:free"
            key = (cfg.get("api_key") or os.getenv("HYDE_API_KEY")
                   or os.getenv("OPENROUTER_API_KEY"))
            if not key:
                print("[hyde] api backend has no API key; skipping", file=sys.stderr)
                return None
            return _chat(url, model, prompt, api_key=key,
                         max_tokens=max_tokens, timeout=timeout)
    except Exception as e:  # network / model / timeout — never break search
        print(f"[hyde] generation skipped: {e}", file=sys.stderr)
        return None
    return None
