# Эксплуатация Flying RAG 1.0

Памятка для ввода в эксплуатацию и ежедневной работы службы P2. Каждая
команда ниже сверена с кодом 1.0.0rc2. Где
готовой команды в репозитории нет, это сказано прямо.

ASUS и Acer — две машины, на которых проверялся выпуск. У каждой свой сценарий
управления службой, поэтому их имена остались в названиях разделов и скриптов.

Обозначения:

- `<корень>` — рабочая копия репозитория, из которой запущена служба;
- `<среда>` — среда Python службы. На ASUS это `<корень>\local\runtime\p2`,
  её базовый интерпретатор — `<корень>\local\runtime\python\python.exe`;
- `<данные>` — папка с `metadata.db` и `lancedb` (пути берутся из
  `storage.metadata_db` и `storage.lancedb_path` в `config.yaml`, по
  умолчанию `<корень>\data`);
- `<бэкапы>`, `<снимок>`, `<отчёт>` — папки, которые выбирает оператор.

Все команды — PowerShell, из `<корень>`.

## 1. Запуск, остановка, состояние

### ASUS: `deploy\asus_service.py`

Служба слушает `127.0.0.1:38093`, состояние и журналы — в
`<корень>\local\p2-state`, конфиг — `<корень>\config.yaml`.

```powershell
New-Item -ItemType Directory -Force local\p2-state   # один раз: контроллер папку не создаёт
<среда>\Scripts\python.exe -I -B deploy\asus_service.py verify
<среда>\Scripts\python.exe -I -B deploy\asus_service.py start
<среда>\Scripts\python.exe -I -B deploy\asus_service.py status
<среда>\Scripts\python.exe -I -B deploy\asus_service.py restart
<среда>\Scripts\python.exe -I -B deploy\asus_service.py stop
<среда>\Scripts\python.exe -I -B deploy\asus_service.py watchdog
```

- `verify` ничего не запускает. Он проверяет, что рабочая копия наследует
  выпуск `b9470c6` (если такой коммит есть в истории) и что в папках кода нет незакоммиченных правок; `start`
  делает ту же проверку и без неё не запускает службу.
- `start` возвращает JSON из `/health`, если служба уже работает. Если
  процесс жив, но не слушает порт, `start` сначала его останавливает.
- `status` печатает `/health` (`pid`, `status`, `listener_restarts`,
  `watcher_active`, `active_workers`, версии) или
  `{"status": "listener_down", ...}`, если процесс жив без слушателя. Если
  службы нет, печатается `null`.
- `stop` отказывается, пока идёт запрос (`FlyingRAG has a request in flight`).
  Служба получает файл остановки, ждёт до 120 с, затем процесс и его
  дочерние процессы снимаются принудительно (`"forced": true` в ответе).
  Прерванный индексатор документ не записывает; сверка при следующем старте
  вернёт его в очередь.
- `restart` — `stop`, затем `start`.
- `watchdog` перезапускает только процесс в состоянии `listener_down`,
  в остальных случаях печатает состояние.

Журналы: `local\p2-state\service.log` (служба), `local\p2-state\launcher.log`
(вывод процесса при запуске), `<корень>\data\watcher_indexer.log` (индексатор,
который запускает наблюдатель).

Проверить конфиг перед перезапуском:

```powershell
$env:FLYING_RAG_CONFIG = "<корень>\config.yaml"
<среда>\Scripts\python.exe -B -c "import config_loader as c; c.load_config(); print('config ok')"
```

### Acer: `deploy\service_ctl.ps1`

Действия: `start`, `stop`, `status`, `rotate-token`. Действия `restart` нет:
`stop`, затем `start`.

```powershell
.\deploy\service_ctl.ps1 -Action status
.\deploy\service_ctl.ps1 -Action stop
.\deploy\service_ctl.ps1 -Action start -PythonExe <среда>\Scripts\python.exe -ConfigPath <корень>\config.yaml
.\deploy\service_ctl.ps1 -Action rotate-token
```

- Порт по умолчанию 18091, состояние — `%LOCALAPPDATA%\FlyingRAG\persistent_mcp`
  (журналы в `logs\`).
- Значения по умолчанию `-PythonExe` и `-ConfigPath` в скрипте — пути одной
  конкретной машины. Их стоит передавать явно при каждом `start`.
- `rotate-token` переписывает файл токена; работающая служба держит прежний
  токен до перезапуска.
- Коды выхода `start`: 1 — уже работает, 3 — процесс не запустился,
  4 — не стал здоровым за `-WaitReadySec` (45 с). `stop`: 2 — процесс не
  завершился за `-StopTimeoutSec` (25 с), файл остановки оставлен.

### Автозапуск

- ASUS: готового задания автозапуска в репозитории нет. Действие `watchdog`
  рассчитано на периодический вызов из планировщика, но команды регистрации
  такого задания в коде нет. Заводить ли его, решает владелец.
- Acer: `deploy\start_at_logon.py` ждёт, пока сервер эмбеддингов ответит
  `ok` на `127.0.0.1:8089/health` (до 150 с), и запускает службу на 18091.
  Как он зарегистрирован в планировщике, в репозитории не описано.

## 2. Ночное окно, GPU и реранкер

### Ночное окно

`indexing.night_window` (по умолчанию `"01:00-07:00"`). Днём наблюдатель
индексирует только мелкие файлы и удаления; документы из
`indexing.deferred_formats` и крупнее `deferred_threshold_mb` (10 МБ) ждут
окна. В начале окна и при каждом старте службы папки сверяются с индексом.
`night_window: off` выключает окно: крупные документы ждут в очереди, сверка
идёт только при старте.

### GPU ночью: `embedder.night_gpu`

Если iGPU свободен (в Lemonade нет модели на GPU и нет чужого GPU-сервера
llama.cpp), наблюдатель поднимает отдельный Vulkan llama-server на
`embedder.night_gpu.port` (18097), сверяет его векторы с CPU
(`min_parity`, 0.999) и эмбеддит на нём. Иначе — на CPU.

`profile: max-throughput` требует сборку llama-server `12977` и модель
`qwen3-embedding-0.6b-q8_0.gguf`, шлёт четыре параллельных запроса по 16
текстов и не уходит на CPU: если проверенного GPU нет, документы остаются в
очереди. После неудачного запуска или сверки GPU-сервера следующая попытка —
не раньше чем через час. Переменные
`FLYING_RAG_EMBED_URL` и `FLYING_RAG_EMBED_PARALLEL` выставляет сама служба
для индексатора; оператору их задавать не нужно.

Что видно в `service.log`:

| Строка | Значит |
|---|---|
| `[watcher] monitoring N folder(s); night window ...` | наблюдатель запущен, окно прочитано |
| `[watcher] reconcile: ...` | итог сверки: сколько поставлено в очередь, перемещено, удалено |
| `[night-gpu] GPU embedder ready on :18097, parity 0.99..` | GPU проверен и работает |
| `[night-gpu] parity ... below ...` | векторы GPU не совпали с CPU |
| `[night-gpu] releasing GPU: ...` | GPU занят другой моделью, отпущен |
| `[worker] indexing <файл> [GPU]` | документ индексируется на GPU (без `[GPU]` — на CPU) |
| `[worker] indexing waits for the required GPU: <причина>` | max-throughput ждёт GPU, документ в очереди |
| `[worker] required GPU unavailable: ...` | max-throughput не получил GPU |
| `[watcher] reconcile failed: ...` | сверка не прошла |

### Дневной GPU-реранкер

```powershell
<среда>\Scripts\python.exe -B -m rag_server.day_reranker --model <путь к bge-reranker-v2-m3-q8_0.gguf> --port 18098
```

Запускается в отдельном окне и работает, пока его не остановят (Ctrl+C).
Требует `embedder.night_gpu.server` (путь к Vulkan llama-server) и файл
модели, в имени которого есть `bge-reranker-v2-m3-q8_0`. Порт 38093 он не
занимает. В ночное окно и при занятом GPU не стартует, а уже работающий
завершается; утром его надо запустить снова. Готовой команды для запуска по
расписанию нет.

Чтобы поиск шёл в него, в `config.yaml`:

```yaml
retrieval:
  day_gpu_port: 18098
```

### Что видно в trace

`search_documents` с `debug: true`, поле `debug.rerank`:

- `status: applied` без `fallback` — оценил дневной реранкер (если задан
  `day_gpu_port`) или `retrieval.rerank_endpoint`;
- `fallback: lemonade` и `fallback_reason: <причина>` — дневной реранкер
  недоступен (нет файла сессии, процесс не слушает порт, соединение
  отклонено, ночное окно), оценил обычный `rerank_endpoint`;
- `status: failed` и `reason` — реранк не удался, порядок поиска сохранён.
  Неполные оценки живого дневного сервера дают `failed` без отката;
- `decision: false`, `decision_reason: auto_disabled`, `status: not_applied` —
  реранк выключен (`auto_rerank: false`).

Длительности этапов — в `debug.timings_ms`.

## 3. Утренняя проверка после ночного окна

1. Состояние службы:

   ```powershell
   <среда>\Scripts\python.exe -I -B deploy\asus_service.py status
   ```

   `status: ok`, `watcher_active: true`. Рост `listener_restarts` за ночь —
   повод посмотреть журнал.

2. Журнал ночи:

   ```powershell
   Select-String -Path local\p2-state\service.log -Pattern "reconcile|\[night-gpu\]|\[worker\]" | Select-Object -Last 50
   ```

   Ищутся строки из таблицы раздела 2, прежде всего `reconcile failed`,
   `parity ... below`, `waits for the required GPU`.

3. Очередь. Очередь индексации живёт в памяти службы, в `/health` её длины
   нет. Её показывает `deploy/queue_status.py`: он только читает и строит
   длину очереди по тем же правилам, что сверка (что не проиндексировано,
   изменилось, осталось `reindexing`/`failed` или пропало с диска). Его можно
   запускать при работающей службе:

   ```powershell
   <среда>\Scripts\python.exe -B deploy\queue_status.py --config config.yaml --out <отчёт>\queue.json
   ```

   Последняя строка вывода:
   `QUEUE waiting=… now=… night=… delete=… errors=… failed_jobs=… last_indexed=… writer=busy|free watcher=running|absent`.
   `waiting` — сколько документов ждёт индексации, из них `night` ждут
   ночного окна; `errors` — записи `files` со статусом `failed` или
   `indexed_ocr_failed`; `failed_jobs` — задания со статусом `failed`,
   в том числе сбои индексатора, запущенного наблюдателем (`watcher-…`),
   за всё время; `writer=busy` значит, что индексатор или обслуживание
   прямо сейчас фиксирует изменения. Подробности (пути, последнее задание
   со сбоем, строка `indexing_progress`) — в JSON. Те же задания показывает
   инструмент `reindex_status`, доступный по токену администратора.

   Полный план сверки, если нужен список файлов, по-прежнему даёт режим
   «только посмотреть» (ничего не меняет, пишет только файл плана):

   ```powershell
   $env:FLYING_RAG_CONFIG = "<корень>\config.yaml"
   <среда>\Scripts\python.exe -B -m watcher.reconcile --config config.yaml --json <отчёт>\reconcile-plan.json
   ```

4. Согласованность хранилища:

   ```powershell
   <среда>\Scripts\python.exe -I -B scripts\acer_snapshot.py compare --metadata <данные>\metadata.db --lancedb <данные>\lancedb --csv <отчёт>\store-differs.csv
   ```

   Без `--against` команда сверяет SQLite и LanceDB по документам; код 0 —
   расхождений нет. Если база расходилась и раньше, код будет 1, и важны
   числа: их сравнивают с прошлым утром. `--against <снимок>\snapshot.json`
   имеет смысл только для копии, которая должна совпасть со снимком (например,
   после восстановления), а не для рабочей базы после ночной индексации.

5. Контрольный прогон (только чтение):

   ```powershell
   $t = Get-Content -Raw local\p2-state\flyingrag_mcp_38093.token.json | ConvertFrom-Json
   $env:FLYING_RAG_MCP_TOKEN = $t.token
   $env:FLYING_RAG_MCP_ADMIN_TOKEN = $t.admin_token   # если в файле есть admin_token
   <среда>\Scripts\python.exe -B deploy\cutover_check.py --port 38093 --code-dir <корень> --python <корень>\local\runtime\python\python.exe --commit (git rev-parse HEAD) --queries <контрольные запросы>.json --out <отчёт>
   ```

   Последняя строка — `CUTOVER_OK` или `CUTOVER_FAIL: <причины>`, код 0 или 1,
   отчёт — `<отчёт>\cutover.json`. Файл контрольных запросов хранится вне
   репозитория. Без `admin_token` проверка администраторских инструментов
   пропускается. С `mcp.tool_set: full` токен чтения видит 10 инструментов, а
   не 8: тогда нужен `--reader-tools 10`.

Длительный замер задержек (25 серий раз в 10 минут) делает
`scripts\soak.py`:

```powershell
<среда>\Scripts\python.exe -B scripts\soak.py --url http://127.0.0.1:38093/mcp --queries <запросы>.json --profile idle --out <отчёт>
```

Пример формата запросов — `scripts\soak_queries.example.json`. Код 0 — пороги
выдержаны, 1 — нет, 2 — замер не состоялся. Прерванный замер продолжается
той же командой с той же папкой `--out`.

## 4. Откат

Готового скрипта отката нет. Порядок взят из внутренней инструкции по
внедрению и кода контроллеров.

Перед обновлением:

```powershell
git rev-parse HEAD > local\rollback-commit.txt
Copy-Item config.yaml local\rollback-config.yaml
<среда>\Scripts\python.exe -I -B scripts\backup_store.py backup --dest <бэкапы> --keep 3
```

- `config.yaml` в git не хранится; сохранить прежний конфиг — обычная копия
  файла, отдельной команды в коде нет.
- `backup_store.py backup` снимает SQLite и LanceDB между коммитами
  индексатора, проверяет снимок и пишет `backup.json`. Его можно делать при
  работающей службе. Кэш таблиц в снимок не входит.
- Для снимка с проверкой «копия совпадает с источником» есть
  `scripts\acer_snapshot.py snapshot --metadata ... --lancedb ... --out <снимок>`
  (папка `--out` должна быть новой или пустой); он нужен, если потом сравнивать копию
  через `compare --against`.

Откат, по шагам:

1. `<среда>\Scripts\python.exe -I -B deploy\asus_service.py stop`, затем
   `status` — должно быть `null`.
2. Код: `git switch --detach (Get-Content local\rollback-commit.txt)`.
   Контроллер запустит службу, только если этот коммит наследует `b9470c6`.
   В публичном репозитории этого коммита нет, и проверка пропускается.
3. Конфиг: `Copy-Item local\rollback-config.yaml config.yaml`.
4. Данные — только если новая версия их испортила:

   ```powershell
   <среда>\Scripts\python.exe -I -B scripts\backup_store.py list --dest <бэкапы>
   <среда>\Scripts\python.exe -I -B scripts\backup_store.py restore --from <бэкапы>\store-<время> --yes
   ```

   `restore` ищет запущенные серверы по `main.py` в командной строке и
   службу P2 (`-m rag_server.persistent_service`) не распознаёт, поэтому шаг 1
   обязателен. Текущее хранилище не удаляется, а переименовывается в
   `*.pre-restore-<время>`.
5. `start`, `status`, затем `cutover_check.py` с `--commit` из
   `local\rollback-commit.txt`.

Индекс `idx_parent_chunks_source` после отката остаётся в `metadata.db`;
удалять его не нужно.

## 5. Обновление на 1.0

### Индекс `idx_parent_chunks_source`

Индекс по исходному файлу в таблице `parent_chunks` создаётся
`storage.metadata_db.init_db` (`CREATE INDEX IF NOT EXISTS`), а её служба
вызывает при каждом старте. Отдельной команды нет: первый `start` после
обновления строит индекс сам, и на большой базе этот старт дольше обычного.
Векторы и содержимое документов для этого не нужны. Перед первым стартом
нужен проверенный бэкап (раздел 4) и свободное место на диске под индекс.

Есть ли индекс:

```powershell
<среда>\Scripts\python.exe -B -c "import sqlite3; print(sqlite3.connect(r'<данные>\metadata.db').execute(\"select name from sqlite_master where name='idx_parent_chunks_source'\").fetchall())"
```

### Кэш таблиц (отпечаток rc2)

С rc2 отпечаток исходника в кэше Parquet включает mtime в наносекундах и, для
файлов до 16 МБ, sha256 содержимого. Кэш старого формата считается
непроверенным: при первом запросе к таблице файл разбирается заново, дальше
кэш используется. Делать ничего не обязательно.

Чтобы разобрать всё заранее, а не на первых запросах:

```powershell
<среда>\Scripts\python.exe -B build_table_parquet.py
```

Без `--force` скрипт пропускает только актуальные файлы кэша и переписывает
устаревшие. Он берёт `metadata.db` из `<корень>\config.yaml` (не из
`FLYING_RAG_CONFIG`), только читает базу и пишет в `data\table_parquet\`.
Ключ `--max-mb` пропускает файлы крупнее заданного размера.

## 6. Что решает владелец

| Настройка | Где | По умолчанию | Что меняет |
|---|---|---|---|
| `reconcile_deletes` | `indexing` | `true` | Удаляет ли сверка записи пропавших файлов. `false` — только пишет в журнал `deletes off, would delete N`. Удаления корня держатся, если пропало больше `reconcile_max_delete_share` (0.2) его документов. |
| `allow_external` | `rules_extraction`, `vision_ocr`, `colpali`, `hyde` | `false` | Разрешает отправлять куски документов, страницы или запросы на адрес не на этой машине. Без `true` внешний адрес не вызывается. |
| `mcp.tool_set` | `mcp` | `reader` | `reader` — 8 инструментов чтения. `full` — ещё `graph_neighbors` и `search_rules` для токена чтения; `reindex_path` и `reindex_status` в службе видит только токен администратора. |

Посмотреть, что сверка удалила бы, не меняя данных:

```powershell
<среда>\Scripts\python.exe -B -m watcher.reconcile --config config.yaml --json <отчёт>\reconcile-plan.json --outside
```

После переезда папок старые записи вне наблюдаемых папок, чьё содержимое
целиком проиндексировано по новому пути, убирает
`python -m watcher.reconcile --config config.yaml --remove-covered`. Эта
команда пишет в хранилище; перед ней нужен бэкап, а план стоит сначала
посмотреть командой выше.

## Чего в репозитории нет

- задания автозапуска ASUS и регистрации `start_at_logon.py`;
- действия `restart` в `service_ctl.ps1`;
- скрипта отката и сохранения конфига;
- отдельной команды построения `idx_parent_chunks_source`;
- `scripts/store_recovery.py` (общая проверка и уборка хранилища) и
  `scripts/db_maintenance.py` (сжатие по команде); что их заменяет, сказано
  в `docs/BACKUP_RUNBOOK.md`.
