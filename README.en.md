# Flying RAG MCP

[![CI](https://github.com/Kritik37/FlyingRag-MCP/actions/workflows/ci.yml/badge.svg)](https://github.com/Kritik37/FlyingRag-MCP/actions/workflows/ci.yml)
![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**English** · [Русский](README.md)

A local MCP server that lets Claude and other AI clients search construction
norms and project documentation. Your documents and the index stay on your
machine. The search vocabulary is tuned for Russian documents.

- **Hybrid search** by meaning and by exact words, with a reranker and a link to
  the document and page.
- **Exact quantities**: totals from bills and specifications are computed by
  code, not by a language model.
- **Many formats**: PDF, scans (through Tesseract), DOCX, XLSX, IFC, DWG.
- **Your own models**: Lemonade, llama-server or Ollama.

## Install

You need Python 3.12 or 3.13.

```sh
git clone https://github.com/Kritik37/FlyingRag-MCP.git
cd FlyingRag-MCP
```

**Windows (PowerShell)**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The script creates `.venv` and the data folder `%LOCALAPPDATA%\FlyingRAG` with a
`config.yaml`. Running it again keeps your config.

**Linux and macOS**

```sh
pipx install --python python3.13 .
flying-rag-mcp --init "$HOME/Flying RAG"
```

Check the install on fictional documents. No model is needed:

```powershell
.\.venv\Scripts\flying-rag-demo.exe
```

Look for “Лазурь” from `pavilion.txt` in the answer. On Linux and macOS the
command is `flying-rag-demo`.

## Your documents

1. Start a model server. The config already points at
   [Lemonade](https://lemonade-server.ai), so you only need the models:

   ```sh
   lemonade pull Qwen3-Embedding-0.6B-GGUF
   lemonade pull bge-reranker-v2-m3-GGUF
   ```

   For llama-server and Ollama see [docs/BACKENDS.md](docs/BACKENDS.md).

2. Index a folder:

   ```powershell
   $env:FLYING_RAG_HOME = "$env:LOCALAPPDATA\FlyingRAG"
   $env:FLYING_RAG_CONFIG = "$env:FLYING_RAG_HOME\config.yaml"
   .\.venv\Scripts\flying-rag-index.exe "D:\Documents"
   ```

   While the index is empty, the server does not start and reports
   `FTS_TABLE_MISSING`.

For scans, install [Tesseract](https://github.com/tesseract-ocr/tesseract) with
the `rus` language data and the `ocr` extra:

```powershell
.\.venv\Scripts\python.exe -m pip install ".[ocr]"
```

On Linux and macOS: `pipx inject flying-rag-mcp pytesseract pypdfium2`.

## Connect a client

This prints a ready `mcpServers` block with the paths of your install:

```powershell
.\.venv\Scripts\flying-rag-mcp.exe --init "$env:LOCALAPPDATA\FlyingRAG"
```

| Client | Where to add the `flying-rag` entry |
| --- | --- |
| Claude Code | `.mcp.json` in the root of your project |
| Claude Desktop, Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| Claude Desktop, macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| LM Studio | Program → Install → Edit `mcp.json` |

Restart the client and ask, for example, “Which documents are in the index?”

## Tools

| Tool | What it does |
| --- | --- |
| `search_documents` | Searches the documents and returns quotes with sources |
| `sum_table_values` | Computes a sum or a count over tables |
| `get_table` | Shows a parsed table page by page |
| `extract_structured_values` | Finds values of equipment parameters |
| `find_occurrences` | Finds every mention of a string or a code |
| `locate_quote` | Finds the PDF page that holds a quote |
| `search_drawings` | Searches drawing images; off by default |
| `list_indexed` | Lists the documents in the index |

`mcp.tool_set: full` adds `search_rules`, `graph_neighbors`, `reindex_path` and
`reindex_status`.

## Privacy

By default the server talks only to models on your machine. External services
for OCR, rule extraction and visual search are off, and each one needs its own
`allow_external: true` in the config.

## Documentation

[Model backends](docs/BACKENDS.md) has an English summary. The other documents
are in Russian: [running as a service](docs/OPERATIONS.md),
[backup and restore](docs/BACKUP_RUNBOOK.md),
[measuring search quality](docs/EVAL_RUNBOOK.md),
[internals and development](docs/DEVELOPMENT.md),
[changes and known limits](CHANGELOG.md).

## License

[MIT](LICENSE)
