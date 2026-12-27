# Flying RAG MCP

[![CI](https://github.com/Kritik37/FlyingRag-MCP/actions/workflows/ci.yml/badge.svg)](https://github.com/Kritik37/FlyingRag-MCP/actions/workflows/ci.yml)
![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[English](README.en.md) · **Русский**

Локальный MCP-сервер, который даёт Claude и другим ИИ-клиентам поиск по
строительным нормам и проектной документации. Документы и индекс остаются на
вашем компьютере.

- **Гибридный поиск** — по смыслу и по точным словам, с реранкером и ссылкой на
  документ и страницу.
- **Точные количества** — суммы по спецификациям и ведомостям считает код, а не
  языковая модель.
- **Разные форматы** — PDF, сканы (через Tesseract), DOCX, XLSX, IFC, DWG.
- **Русский язык** — распознаёт номера норм, шифры, марки и обозначения систем.
- **Ваши модели** — Lemonade, llama-server или Ollama.

## Установка

Нужен Python 3.12 или 3.13.

```sh
git clone https://github.com/Kritik37/FlyingRag-MCP.git
cd FlyingRag-MCP
```

**Windows (PowerShell)**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Скрипт создаёт среду `.venv` и каталог данных `%LOCALAPPDATA%\FlyingRAG` с
файлом `config.yaml`. Повторный запуск ваш конфиг не трогает.

**Linux и macOS**

```sh
pipx install --python python3.13 .
flying-rag-mcp --init "$HOME/Flying RAG"
```

Проверьте установку на вымышленных документах — модель для этого не нужна:

```powershell
.\.venv\Scripts\flying-rag-demo.exe
```

В ответе должна быть «Лазурь» из `pavilion.txt`. На Linux и macOS команда —
`flying-rag-demo`.

## Свои документы

1. Запустите сервер моделей. Для [Lemonade](https://lemonade-server.ai) адрес уже
   стоит в конфиге, осталось скачать модели:

   ```sh
   lemonade pull Qwen3-Embedding-0.6B-GGUF
   lemonade pull bge-reranker-v2-m3-GGUF
   ```

   Настройка llama-server и Ollama — в [docs/BACKENDS.md](docs/BACKENDS.md).

2. Проиндексируйте папку:

   ```powershell
   $env:FLYING_RAG_HOME = "$env:LOCALAPPDATA\FlyingRAG"
   $env:FLYING_RAG_CONFIG = "$env:FLYING_RAG_HOME\config.yaml"
   .\.venv\Scripts\flying-rag-index.exe "D:\Документы"
   ```

   Пока индекс пуст, сервер не запускается и сообщает `FTS_TABLE_MISSING`.

Для сканов поставьте [Tesseract](https://github.com/tesseract-ocr/tesseract) с
русским языком и пакет `ocr`:

```powershell
.\.venv\Scripts\python.exe -m pip install ".[ocr]"
```

На Linux и macOS: `pipx inject flying-rag-mcp pytesseract pypdfium2`.

## Подключение

Команда печатает готовый блок `mcpServers` с путями вашей установки:

```powershell
.\.venv\Scripts\flying-rag-mcp.exe --init "$env:LOCALAPPDATA\FlyingRAG"
```

| Клиент | Куда добавить запись `flying-rag` |
| --- | --- |
| Claude Code | `.mcp.json` в корне вашего проекта |
| Claude Desktop, Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| Claude Desktop, macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| LM Studio | Program → Install → Edit `mcp.json` |

Перезапустите клиент и спросите, например: «Какие документы есть в индексе?»

## Инструменты

| Инструмент | Что делает |
| --- | --- |
| `search_documents` | Ищет по документам, возвращает цитаты с источником |
| `sum_table_values` | Считает сумму или количество по таблицам |
| `get_table` | Показывает разобранную таблицу постранично |
| `extract_structured_values` | Находит значения параметров оборудования |
| `find_occurrences` | Находит все упоминания строки или шифра |
| `locate_quote` | Находит страницу PDF с цитатой |
| `search_drawings` | Ищет по изображениям чертежей, по умолчанию выключен |
| `list_indexed` | Показывает, какие документы в индексе |

При `mcp.tool_set: full` добавляются `search_rules`, `graph_neighbors`,
`reindex_path` и `reindex_status`.

## Приватность

По умолчанию сервер обращается только к моделям на вашем компьютере. Внешние
сервисы — распознавание, извлечение правил, визуальный поиск — выключены, и
каждый требует отдельного разрешения `allow_external: true` в конфиге.

## Документация

- [Серверы моделей](docs/BACKENDS.md)
- [Работа в режиме службы](docs/OPERATIONS.md)
- [Резервные копии и восстановление](docs/BACKUP_RUNBOOK.md)
- [Проверка качества поиска](docs/EVAL_RUNBOOK.md)
- [Устройство и разработка](docs/DEVELOPMENT.md)
- [История изменений и ограничения](CHANGELOG.md)

## Лицензия

[MIT](LICENSE)
