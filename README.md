# Flying RAG MCP

A local MCP server for hybrid search over construction norms and project
documentation: PDF, DOCX, XLSX, tables, IFC/DWG and drawings. Documents stay on
your machine. The norms, search vocabulary and most docs are Russian.

Локальный MCP-сервер для инженерного RAG-поиска по нормативной и проектной
документации: PDF/DOCX/XLSX, таблицы, текстовые файлы, IFC/DWG и чертежи.
Стек рассчитан на локальную Windows-машину: embeddings через OpenAI-compatible
Lemonade, векторное хранилище LanceDB, метаданные SQLite, MCP-инструменты для
Claude Desktop, Qwen Chat и других клиентов.

## Быстрый старт / Quick start

Нужен Python 3.12 или 3.13 и клон этого репозитория. Все команды ниже
выполняются из корня клона.
You need Python 3.12 or 3.13 and a clone of this repository. Run every
command below from the root of the clone.

```sh
git clone https://github.com/Kritik37/flying-rag.git
cd flying-rag
```

### 1. Установка одной командой / One-command install

Windows (PowerShell). Скрипт создаёт среду `.venv` в клоне, ставит пакет и
создаёт каталог данных `%LOCALAPPDATA%\FlyingRAG` с конфигом из примера.
Повторный запуск сохраняет существующий конфиг.
The script creates `.venv` in the clone, installs the package and creates the
data folder `%LOCALAPPDATA%\FlyingRAG` with a config from the example. Running
it again keeps an existing config.

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Linux и macOS / Linux and macOS:

```sh
pipx install --python python3.13 .
flying-rag-mcp --init "$HOME/Flying RAG"
```

Вместо pipx можно использовать uv: `uv tool install --python 3.13 .`
Either pipx or uv works: `uv tool install --python 3.13 .`

Для работающего сервиса сначала проверьте новую версию в отдельной среде и с
другим каталогом данных: у `install.ps1` есть параметры `-VenvPath` и
`-HomeDir`.
Try a new version next to a running service in its own environment and data
folder first: `install.ps1` takes `-VenvPath` and `-HomeDir`.

### 2. Демо / Demo

```powershell
.\.venv\Scripts\flying-rag-demo.exe
```

```sh
flying-rag-demo
# или без установки / or without installing:
uvx --python 3.13 --from . flying-rag-demo
```

Демо создаёт во временной папке два вымышленных документа, поднимает
локальную заглушку эмбеддингов, индексирует их и задаёт вопрос установленному
серверу через MCP stdio. В ответе должна быть «Лазурь» из `pavilion.txt`.
Модель и личные файлы не нужны, временный индекс удаляется после выхода.
Демо проверяет установку и протокол, а не качество поиска.

The demo puts two fictional documents in a temporary folder, starts a local
embedding stub, indexes them and asks the installed server one question over
MCP stdio. Look for “Лазурь” from `pavilion.txt`. It needs no model and no
personal files, and the temporary index is removed on exit. It checks the
install and the protocol, not search quality.

### 3. Свой индекс / Your own index

1. Запустите сервер моделей и скачайте модели, затем укажите его адрес в
   `config.yaml` каталога данных (см. [docs/BACKENDS.md](docs/BACKENDS.md)).
   Для Lemonade адрес уже стоит в примере. Оставьте `watched_folders: []`,
   пока не нужна фоновая индексация.
2. Задайте переменные окружения из вывода `--init` (`FLYING_RAG_HOME` и
   `FLYING_RAG_CONFIG`) и проиндексируйте папку:
   `flying-rag-index <папка>`.
3. Сервер не стартует без индекса: при пустом каталоге данных он сообщает
   `FTS_TABLE_MISSING`. Это ожидаемо.
4. Индексы обновляются не после каждой записи, а когда вне их накопится
   `indexing.optimize_unindexed_rows` строк (20 000) или пройдут сутки. Новые
   файлы находятся и до этого: такие строки просматриваются подряд. Их число
   сервер пишет в журнал при запуске: `FTS_READY unindexed_rows=…`.

1. Start a model server and download the models, then set its address in the
   data folder's `config.yaml` (see [docs/BACKENDS.md](docs/BACKENDS.md)). The
   example already points at Lemonade. Keep `watched_folders: []` until
   you want background indexing.
2. Set the two environment variables printed by `--init` (`FLYING_RAG_HOME`
   and `FLYING_RAG_CONFIG`) and index a folder: `flying-rag-index <folder>`.
3. The server does not start without an index: on an empty data folder it
   reports `FTS_TABLE_MISSING`. That is expected.
4. The indices are not refreshed after every write but when
   `indexing.optimize_unindexed_rows` rows (20,000) wait outside them or a day
   has passed. New files are found before that too: such rows are scanned. The
   server logs their number at start: `FTS_READY unindexed_rows=…`.

### 4. Подключение клиентов / Connecting clients

`flying-rag-mcp --init <каталог-данных>` печатает готовый блок
`mcpServers.flying-rag` с абсолютными путями к Python, `main.py` и конфигу.
Каталог и конфиг при повторном вызове не перезаписываются. Пути в этом блоке
личные: не публикуйте его.
`flying-rag-mcp --init <data-folder>` prints a ready `mcpServers.flying-rag`
block with absolute paths to Python, `main.py` and the config. A second call
overwrites neither the folder nor the config. The paths are personal: keep
the block out of public files.

- **Claude Code.** Сохраните блок как `.mcp.json` в корне своего проекта
  (если файла ещё нет) или добавьте запись `flying-rag` в существующий.
  Save the block as `.mcp.json` in your project root, or merge the
  `flying-rag` entry into an existing one:

  ```powershell
  .\.venv\Scripts\flying-rag-mcp.exe --init "$env:LOCALAPPDATA\FlyingRAG" | Set-Content -Encoding ascii .mcp.json
  ```

  ```sh
  flying-rag-mcp --init "$HOME/Flying RAG" > .mcp.json
  ```

  Затем `claude mcp list` должен показать `flying-rag`.
  Then `claude mcp list` shows `flying-rag`.

- **Claude Desktop.** Добавьте запись `flying-rag` в раздел `mcpServers`
  файла `claude_desktop_config.json` (Windows:
  `%APPDATA%\Claude\claude_desktop_config.json`, macOS:
  `~/Library/Application Support/Claude/claude_desktop_config.json`) и
  перезапустите приложение. Остальные записи сохраните.
  Merge the `flying-rag` entry into `mcpServers` of that file and restart
  the app. Keep the other entries.

- **LM Studio с локальной моделью / LM Studio with a local model.** Вкладка
  Program → Install → Edit `mcp.json`, добавьте ту же запись в `mcpServers`.
  Модели нужна поддержка вызова инструментов.
  Program tab → Install → Edit `mcp.json`, add the same entry under
  `mcpServers`. The model must support tool calling.

После подключения вызовите `list_indexed`, затем `search_documents`.
Once connected, call `list_indexed`, then `search_documents`.

### 5. Проверка в MCP Inspector / Checking with MCP Inspector

Проверено с Inspector 2.20.0, ему нужен Node.js 22.23.4+, 24.22.1+ или
26.12.1+. Inspector читает тот же `.mcp.json`. Командная строка:
Checked with Inspector 2.20.0, which needs Node.js 22.23.4+, 24.22.1+ or
26.12.1+. The Inspector reads the same `.mcp.json`. Command line:

```sh
npx @modelcontextprotocol/inspector@2.20.0 --cli --config .mcp.json --server flying-rag --method tools/list
npx @modelcontextprotocol/inspector@2.20.0 --cli --config .mcp.json --server flying-rag --method tools/call --tool-name list_indexed
npx @modelcontextprotocol/inspector@2.20.0 --cli --config .mcp.json --server flying-rag --method tools/call --tool-name search_documents --tool-arg "query=Где находится насосная?"
```

В режиме `reader` в списке восемь инструментов. Если сервер не запускается,
причина видна в выводе (например, `FTS_TABLE_MISSING` для каталога данных без
индекса).
The `reader` tool set lists eight tools. If the server does not start, the
output shows why (for example, `FTS_TABLE_MISSING` for a data folder with no
index yet).

Веб-интерфейс открывается той же командой без `--cli` и `--method`. Ключ
`--server` на него не действует: он показывает все серверы из файла.
The same command without `--cli` and `--method` opens the web UI. `--server`
has no effect there: it lists every server in the file.

### Модели / Models

Lemonade, llama-server и Ollama описаны в [docs/BACKENDS.md](docs/BACKENDS.md):
какие маршруты нужны, в каком формате, и что видно в trace, когда реранкера
нет. При смене модели эмбеддингов создайте отдельный индекс.
Lemonade, llama-server and Ollama are covered in
[docs/BACKENDS.md](docs/BACKENDS.md): the routes, their formats, and what the
trace shows without a reranker. Use a separate index for each embedding model.

## Схема работы P2

- Рабочая установка: один процесс P2 (`rag_server/persistent_service.py`) на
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

Известные ограничения перечислены в [CHANGELOG.md](CHANGELOG.md), раздел 1.0.0.
`VERIFIED` у сумм по таблицам не гарантирует, что в индексе есть все документы.

- Embeddings: `Qwen3-Embedding-0.6B-GGUF`, размерность 1024.
- OpenAI-compatible endpoint по умолчанию: `http://localhost:13305/api/v1`.
- Parent-child chunking: parent 1000 токенов, child 150 токенов.
- Гибридный поиск: vector + FTS/BM25, стандартный `alpha=0.7`.
- PDF-маршрут: `parsers.pdf_vision`.
- Сканированные PDF: локальный OCR. Внешний Vision/LLM OCR по умолчанию
  выключен и работает только при `vision_ocr.enabled: true` и
  `vision_ocr.allow_external: true`; тогда он идёт первым.
- Локальный OCR: Tesseract через `PATH`, `TESSERACT_CMD` или стандартные
  `Program Files` пути; персональные пути в коде не используются.
- Backfill правил поддерживает безопасную передачу ключа через переменную
  окружения или файл, без публикации ключа в CLI/history.
- Контракт индекса: модель сервера сверяется с `index_manifest.json`,
  несовпадение блокирует поиск вместо тихой деградации.
- Retrieval trace показывает фактические каналы, слияние, шкалу score и
  контракт реранка; одноканальный fallback помечается `degraded`.
- OCR fail-closed: ошибка распознавания не попадает в индекс как текст,
  сканированные страницы определяются постранично.

## Возможности

- `search_documents` — гибридный поиск с auto-routing, debug trace,
  optional rerank и optional visual results.
- `search_drawings` — визуальный поиск по страницам чертежей.
- `sum_table_values` — детерминированное суммирование/подсчет числовых колонок:
  Parquet-first, при отсутствии пригодного кеша используется разбор источника.
- `extract_structured_values` — извлечение label/value пар из parent chunks.
- `search_rules` — поиск по извлеченным инженерным правилам.
- `list_indexed`, `graph_neighbors`, `reindex_path`, `reindex_status` —
  обслуживание корпуса и графа документов.

## Дневное ускорение поиска на ASUS

Профиль включается отдельно. При свободном GPU, доступном Lemonade и
локальных llama-server Vulkan b12977 и BGE Q8_0 используйте ту же среду,
конфиг и закрытый каталог данных, что у испытательного сервера.

```powershell
python -m rag_server.day_reranker --model $BgeGguf --port 18098
```

`$BgeGguf` — путь к локальному файлу bge-reranker-v2-m3-Q8_0.gguf.
После сообщения Ready задайте `retrieval.day_gpu_port: 18098` в испытательной
конфигурации. При необходимости укажите Vulkan binary через
`embedder.night_gpu.server`. Процесс проверяет занятость GPU, слушает
только loopback, использует временный ключ и завершается по Ctrl+C,
при занятом GPU или в начале окна индексации. Если порт задан, а процесса
нет (нет файла сессии, процесс завершился, соединение отклонено или идёт
ночное окно), запрос оценивает обычный `retrieval.rerank_endpoint`, а trace
получает `fallback: lemonade` и `fallback_reason`. Неполные оценки от
дневного сервера остаются сбоем (`status: failed`) без отката. Файл сессии,
оставшийся после аварийного завершения, удаляется при следующем запуске;
если порт занят живой сессией, запуск останавливается с понятной ошибкой.
При `debug=true` проверяйте `debug.rerank.status` и `debug.timings_ms`. Проверьте скорость и качество на своём наборе запросов.
Дополнительные параметры `retrieval.ann_refine_factor` и
`retrieval.preserve_norm_coverage` влияют на состав выдачи.
Для проверки ссылок с пустым кэшем можно задать
`citation.page_budget_ms: 6000`. Этот параметр ограничивает запуск
последующих проверок в одном ответе. Уже открытый PDF может потребовать
больше времени. Страница записывается в поле `page`.
Дневной профиль не запускает индексатор.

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

Обычная установка сканы не читает: нужны пакет `ocr` и сам Tesseract с русским
языком (`rus`). Пакет ставится из корня клона:
Scans need the `ocr` extra and Tesseract itself with the `rus` language data.
Install the extra from the root of the clone:

```powershell
.\.venv\Scripts\python.exe -m pip install ".[ocr]"
```

```sh
pipx inject flying-rag-mcp pytesseract pypdfium2
```

Чтобы сервер нашёл Tesseract, достаточно одного из вариантов:

```powershell
$env:TESSERACT_CMD = "C:\Program Files\Tesseract-OCR\tesseract.exe"
python main.py
```

или добавить `tesseract.exe` в `PATH`. Если исполняемый файл не найден, OCR
provider остается `none`, а MCP не падает.

## Backfill правил

Безопасные варианты передачи ключа:

```powershell
python backfill_rules.py --api-key-env OPENROUTER_API_KEY
python backfill_rules.py --api-key-file .\secrets\openrouter.key
```

`--api-key` оставлен только для совместимости и не рекомендуется: значение
может попасть в историю shell или список процессов.

## MCP tools

В режиме reader доступны восемь инструментов. Четыре дополнительных
инструмента перечислены ниже с пометкой full. В P2 для изменения индекса
нужны права администратора.

| Tool | Назначение |
| --- | --- |
| `search_documents(query, folder_filter?, top_k?, dataset?, rerank?, include_visual?, detail?, use_les_db?)` | Гибридный поиск по документам |
| `search_drawings(query, dataset?, folder_filter?, top_k?)` | Визуальный поиск по чертежам; при `colpali.enabled: false` (по умолчанию) отвечает `enabled: false` |
| `sum_table_values(subject, field?, op?, source_like?, dataset?)` | Проверяемая сумма/количество по таблицам |
| `get_table(source_like, section?, subject?, group_by?, max_rows?, offset?, table?, dataset?)` | Разобранная таблица постранично: колонки, строки, разделы, разбивка по колонке |
| `extract_structured_values(label, source_like?, limit?, max_rows?)` | Извлечение структурированных значений |
| `find_occurrences(text, folder_filter?, dataset?, limit?, offset?)` | Упоминания строки с разбивкой по страницам результатов |
| `locate_quote(quote, source_path?, file_name?)` | Страницы PDF, на которых есть цитата |
| `search_rules(query, subject?, parameter?, limit?)` | full · Поиск инженерных правил |
| `list_indexed(folder_filter?, limit?, dataset?)` | Список файлов в индексе |
| `graph_neighbors(doc_id, top_k?)` | full · Семантические соседи документа |
| `reindex_path(path, force?, use_cache?)` | full · Фоновая переиндексация файла или папки |
| `reindex_status(job_id?, limit?)` | full · Статус задач индексации |

## Проверки

CI на pull request, push в `main` и теги `v*` гоняет тесты на Windows и Ubuntu, а установку в кириллический путь только на Windows. С macOS (её минуты в 10 раз дороже) CI запускают вручную: Actions → CI → Run workflow с галочкой «macos». Изменения только в `docs/**`, `**/*.md`, `golden/**` и `reports/**` CI не запускают.

Фокусный набор перед публикацией текущего состояния:

```powershell
python -m py_compile parsers\ocr.py parsers\pdf.py parsers\pdf_vision.py parsers\dispatcher.py embedder\contract.py embedder\client.py storage\index_manifest.py storage\vector_store.py rag_server\reranker.py rag_server\tools.py indexer.py backfill_rules.py
python -m unittest tests.test_backfill_rules_config tests.test_config_example tests.test_config_loader tests.test_embedding_contract tests.test_index_manifest tests.test_mcp_structured_values tests.test_ocr_failclosed tests.test_parent_child_pipeline tests.test_pdf_ocr_pipeline tests.test_production_readiness tests.test_query_planner tests.test_rag_eval tests.test_rerank_contract tests.test_rerank_policy tests.test_retrieval_quality tests.test_retrieval_trace tests.test_rules_maintenance tests.test_structured_values tests.test_vector_store_context -v
```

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
см. [docs/EVAL_RUNBOOK.md](docs/EVAL_RUNBOOK.md):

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

## Privacy

В Git не должны попадать:

- `config.yaml`, `.env`, ключи API и реальные CLI-команды с ключами;
- `data/`, LanceDB, SQLite runtime-базы, backup DB и логи;
- локальные рабочие папки с входными документами;
- персональные абсолютные пути и имена пользователей;
- результаты анализа, scratch-таблицы и временные файлы агентов.

Перед коммитом полезно запускать targeted scan по staged diff и публичным
файлам. Локальные инструкции агентов (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`,
`QWEN.md`) намеренно не публикуются.

## Структура

```text
main.py             MCP entrypoint + watchdog
indexer.py          индексатор файла или папки
reindex_all.py      полный проход по watched folders
rag_server/         MCP tools, routing, retrieval, rerank
chunker/            parent-child и табличное разбиение
parsers/            PDF/DOCX/XLSX/IFC/DWG/text/OCR
embedder/           Lemonade client, batching, thermal control
storage/            LanceDB, SQLite, graph, cache, rules
docs/               бэкенды моделей, эксплуатация, бэкап, замер качества
```

## Лицензия

MIT, см. [LICENSE](LICENSE).
