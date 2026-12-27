# Устройство и разработка

## Состав

```text
main.py             запуск MCP-сервера
indexer.py          индексатор файла или папки
reindex_all.py      полный проход по watched_folders
rag_server/         инструменты MCP, поиск, реранкер, служба
chunker/            разбиение текста и таблиц
parsers/            PDF, DOCX, XLSX, IFC, DWG, текст, OCR
embedder/           клиент сервера эмбеддингов
storage/            LanceDB, SQLite, граф, кэш, правила
watcher/            наблюдение за папками, ночное окно
```

- Эмбеддинги по умолчанию: `Qwen3-Embedding-0.6B-GGUF`, размерность 1024.
- Разбиение: родительский фрагмент 1000 токенов, дочерний 150.
- Поиск: векторный и полнотекстовый (BM25), вес векторного `alpha=0.7`.
- Новые строки попадают в индексы, когда их накопится
  `indexing.optimize_unindexed_rows` (20 000) или пройдут сутки. До этого они
  находятся прямым просмотром, их число видно в журнале:
  `FTS_READY unindexed_rows=…`.

## Служба P2

- Служба P2 — один процесс (`rag_server/persistent_service.py`) на
  loopback, клиенты подключаются через `rag_server/stdio_bridge.py`. MCP-сессий
  нет (stateless HTTP), поэтому перезапуск P2 не требует перезапуска клиентов;
  если слушающий сокет пропадёт, P2 сам пересоздаёт его (`listener_restarts`
  в `/health`). Управление: `deploy/asus_service.py status|restart|watchdog`.
- Watcher живёт в P2. Мелкие файлы индексируются сразу, большие — в ночном
  окне `indexing.night_window`. При старте и каждую ночь папки сверяются с
  индексом (`watcher/reconcile.py`): пропущенные, изменённые и незавершённые
  документы встают в очередь, дубли (pdf-близнецы docx, копии в служебных
  папках `_…`, побайтные двойники) пропускаются.
- Ночью, если iGPU свободен, эмбеддинг идёт на отдельном Vulkan llama-server с
  той же моделью после сверки векторов с CPU (`watcher/night_gpu.py`).
- Тесты не пишут в боевое хранилище: интеграция индексатора идёт только под
  `FLYING_RAG_CONFIG`, указывающим на временную конфигурацию.

Команды и настройка — в [OPERATIONS.md](OPERATIONS.md).

## Контракт индекса

Размерность вектора не является идентичностью модели: Qwen3-Embedding-0.6B и
bge-m3 оба дают 1024. Поэтому индекс несёт `data/lancedb/index_manifest.json`
с моделью, размерностью и чанкером, а клиент сверяет модель, которую сервер
реально отработал, с моделью индекса.

- Несовпадение моделей — `search_documents` возвращает `status=blocked` и
  `error_code=embedding_contract_mismatch` с действием оператора; `indexer.py`
  отказывается дописывать в такой store.
- Сервер не сообщил модель — статус `unverified` в трейсе; чтобы блокировать и
  такой ответ, поставьте `embedder.require_model_report: true`.
- Смена чанкера — `chunker_contract_mismatch`.

`debug=true` у `search_documents` показывает фактический контур: `channels`,
`fusion`, `score_kind`, `status`, контракт реранка (`pool_count`,
`candidate_limit`, `input_count`, `returned_count`, `head_changed`) и
`parent_hydration` (сколько результатов получили parent-контекст, а сколько
откатились на child). Гибрид, упавший в один канал, помечается
`status=degraded`, а не выдаётся за гибрид.

## OCR и PDF

PDF обрабатываются через guarded pipeline:

1. PyMuPDF извлекает текстовый слой.
2. Таблицы и страницы проверяются через существующие парсеры.
3. Если текстового слоя нет и внешний Vision/LLM OCR разрешён в конфиге
   (`vision_ocr.enabled` и `vision_ocr.allow_external`), вызывается он.
4. Если Vision не разрешён, недоступен или вернул пустой результат, включается
   локальный OCR.

Решение «страница сканированная» принимается по каждой странице отдельно
(`PDF_MIN_CHARS_PER_PAGE`, по умолчанию 50), поэтому смешанный документ не
теряет свои сканы. Ошибка распознавания никогда не попадает в индекс текстом:
провайдер поднимает `OCRProcessingError` со стабильным кодом, а файл получает
статус `indexed_partial_ocr` или `indexed_ocr_failed` со списком
невосстановленных страниц.

Tesseract ищется в `TESSERACT_CMD`, в `PATH` и в `Program Files`. Если его нет,
сервер работает, но сканы не читает.

## Извлечение правил

По умолчанию выключено. Ключ внешнего сервиса передавайте через переменную
окружения или файл:

```powershell
python backfill_rules.py --api-key-env OPENROUTER_API_KEY
python backfill_rules.py --api-key-file .\secrets\openrouter.key
```

Ключ `--api-key` лучше не использовать: значение останется в истории команд.

## Проверка в MCP Inspector

Проверено с Inspector 2.20.0, ему нужен Node.js 22.23.4+, 24.22.1+ или 26.12.1+.

```sh
npx @modelcontextprotocol/inspector@2.20.0 --cli --config .mcp.json --server flying-rag --method tools/list
npx @modelcontextprotocol/inspector@2.20.0 --cli --config .mcp.json --server flying-rag --method tools/call --tool-name search_documents --tool-arg "query=Где находится насосная?"
```

Без `--cli` и `--method` откроется веб-интерфейс.

## Проверки

CI на pull request, push в `main` и теги `v*` гоняет тесты на Windows и Ubuntu, а установку в кириллический путь только на Windows. На macOS CI запускают вручную: Actions → CI → Run workflow с галочкой «macos». Изменения только в `docs/**`, `**/*.md`, `golden/**` и `reports/**` CI не запускают.

Одна команда, проверяющая всю локальную установку — окружение, вся сюита,
сквозной round-trip настоящего `indexer.py` и поиска через временный стор
со стаб-сервером, отказ индексатора при подмене модели:

```powershell
python scripts\verify_local.py           # офлайн, боевой config.yaml не трогается
python scripts\verify_local.py --live    # плюс живые Lemonade и индекс
```

Временный прогон использует `FLYING_RAG_CONFIG`, поэтому ваш `config.yaml`,
индекс и `metadata.db` остаются нетронутыми.

Замер качества поиска по живому индексу — отдельная процедура,
см. [EVAL_RUNBOOK.md](EVAL_RUNBOOK.md):

```powershell
python scripts\rag_eval.py preflight
python scripts\rag_eval.py bootstrap --questions golden\questions.json
python scripts\rag_eval.py run --gold golden\flying_rag_golden.json
```

Сквозной offline-гейт поднимает локальный стаб OpenAI-совместимого эндпоинта,
индексирует временный корпус в настоящий LanceDB и проверяет контракты на нём —
Lemonade и GPU не нужны:

```powershell
python -m unittest tests.test_e2e_contracts -v
```

Интеграционный smoke по живому индексу запускайте отдельно, только когда
индексация не пишет в runtime-базы:

```powershell
$env:FLYING_RAG_RUN_INTEGRATION = "1"
python -m unittest tests.test_search_quality_integration -v
```

## Что не попадает в Git

`config.yaml`, `.env`, ключи, каталог `data/`, журналы, входные документы и
личные пути.
