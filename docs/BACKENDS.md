# Бэкенды моделей / Model backends

Flying RAG ходит к двум HTTP-маршрутам: эмбеддинги в формате OpenAI и
реранкинг в формате Cohere. Любой сервер, который отвечает так, как описано
ниже, подходит. Оба контракта проверяются в CI на локальной заглушке
(`tests/test_backend_contract.py`), без настоящих моделей.

Flying RAG calls two HTTP routes: OpenAI-format embeddings and Cohere-format
reranking. Any server that answers as described below works. CI checks both
contracts against a local stub (`tests/test_backend_contract.py`) with no real
model.

## Эмбеддинги / Embeddings

Адрес: `embedder.url`, иначе `embedder.base_url` + `/embeddings`.

```http
POST <base_url>/embeddings
{"model": "<embedder.model>", "input": ["текст 1", "текст 2"]}
```

Ожидаемый ответ:

```json
{"model": "<имя модели на сервере>",
 "data": [{"index": 0, "embedding": [0.01, ...]}, {"index": 1, "embedding": [...]}]}
```

- Векторы сортируются по `index`, порядок элементов в `data` не важен.
- Поле `model` ответа сверяется с `embedder.model` и с манифестом индекса.
  Другая модель той же размерности блокирует поиск
  (`embedding_contract_mismatch`). Если сервер не сообщает модель, статус —
  `unverified`; `embedder.require_model_report: true` превращает это в отказ.
- Ответ с полем `error` и HTTP-ошибки считаются сбоем; запрос повторяется до
  трёх раз.
- Если сервер так и не ответил, `search_documents` возвращает
  `embedding_server_unavailable`, а при HTTP-ошибке — `embedding_server_error`
  с её кодом. В обоих случаях указаны адрес сервера и что сделать. `indexer.py`
  пишет то же в журнал и завершается с кодом 1, ничего не добавив в индекс.

## Реранкинг / Reranking

Адрес: `retrieval.rerank_endpoint`, модель: `retrieval.rerank_model`.

```http
POST <rerank_endpoint>
{"model": "<rerank_model>", "query": "вопрос", "documents": ["док 1", "док 2"]}
```

`top_n` не передаётся: нужна оценка каждого документа. Ожидаемый ответ:

```json
{"results": [{"index": 1, "relevance_score": 3.2}, {"index": 0, "relevance_score": -7.9}]}
```

- Ровно одна конечная оценка (`relevance_score`, логит) на каждый
  отправленный документ, индексы `0..N-1` без пропусков и повторов. Иначе
  ответ считается неполным: `debug.rerank.status = failed`, порядок поиска
  сохраняется, результат не кэшируется.
- Если сервер отвечает, что вход слишком велик (`too large`, `batch size`),
  запрос повторяется один раз с вдвое меньшим бюджетом на документ.
- В пуле до `retrieval.rerank_candidate_limit` кандидатов (по умолчанию 64),
  хвост остаётся в исходном порядке.

## Серверы / Servers

### Lemonade

Установите сервер с [lemonade-server.ai](https://lemonade-server.ai) и скачайте
две модели, примерно по 0,6 ГБ:
Install the server from [lemonade-server.ai](https://lemonade-server.ai) and
download two models, about 0.6 GB each:

```sh
lemonade pull Qwen3-Embedding-0.6B-GGUF
lemonade pull bge-reranker-v2-m3-GGUF
```

Значения по умолчанию в `config.example.yaml`:

```yaml
embedder:
  base_url: http://localhost:13305/api/v1      # → /api/v1/embeddings
  model: Qwen3-Embedding-0.6B-GGUF
retrieval:
  rerank_endpoint: http://localhost:13305/api/v1/reranking
  rerank_model: bge-reranker-v2-m3-GGUF
```

### llama-server (llama.cpp)

Эмбеддинги и реранкинг — два отдельных процесса со своими моделями:

```sh
llama-server -m <embedding.gguf> --embeddings --alias Qwen3-Embedding-0.6B-GGUF --port 8081
llama-server -m <reranker.gguf>  --reranking  --alias bge-reranker-v2-m3-GGUF  --port 8082
```

```yaml
embedder:
  base_url: http://127.0.0.1:8081/v1           # → /v1/embeddings
  model: Qwen3-Embedding-0.6B-GGUF
retrieval:
  rerank_endpoint: http://127.0.0.1:8082/reranking
  rerank_model: bge-reranker-v2-m3-GGUF
```

`--alias` задаёт имя, которое сервер возвращает в поле `model`; оно должно
совпадать с `embedder.model`, иначе сверка контракта индекса не пройдёт.

### Ollama

Ollama отдаёт эмбеддинги по `POST /v1/embeddings`, маршрута реранкинга у неё
нет. Проверено с Ollama 0.40.25 и моделью `qwen3-embedding:0.6b`:

```sh
ollama pull qwen3-embedding:0.6b
```

```yaml
embedder:
  base_url: http://127.0.0.1:11434/v1
  model: qwen3-embedding:0.6b
retrieval:
  auto_rerank: false
```

С `auto_rerank: false` реранкер не вызывается, и это видно в trace
(`search_documents` с `debug: true`): `debug.rerank.decision = false`,
`decision_reason = auto_disabled`, `status = not_applied`. Если оставить
реранкинг включённым или запросить его явно (`rerank: true`), каждый вызов
получит 404: `debug.rerank.status = failed`, в `reason` будет код ответа,
порядок поиска сохранится. Реранкинг можно взять у отдельного сервера
(llama-server или Lemonade), указав его `rerank_endpoint`.

### Дневной GPU-реранкер / Day GPU reranker

`python -m rag_server.day_reranker` запускает llama-server с BGE на
`127.0.0.1:<port>` и публикует файл сессии с временным ключом. При заданном
`retrieval.day_gpu_port` реранкинг сначала идёт туда (`/v1/rerank`, тот же
формат Cohere, заголовок `Authorization: Bearer <ключ>`).

Если дневной сервер недоступен — нет файла сессии, процесс из него не
слушает порт, соединение отклонено или идёт ночное окно индексации, — тот же
запрос уходит на обычный `retrieval.rerank_endpoint`, а trace получает
`fallback: lemonade` и `fallback_reason`. Ключ дневного сервера на запасной
адрес не передаётся. Неполные оценки от дневного сервера — сбой ответа, а не
недоступность: `status = failed` без отката.

## English summary

- **Embeddings:** `POST <base_url>/embeddings` with `{model, input: [str]}`;
  reply `{model, data: [{index, embedding}]}`. The reported `model` is checked
  against the config and the index manifest.
- **Reranking:** `POST <rerank_endpoint>` with `{model, query, documents: [str]}`
  and no `top_n`; reply `{results: [{index, relevance_score}]}`, one finite
  score per document, or the rerank is recorded as `failed`.
- **Lemonade** serves both under `/api/v1`. **llama-server** needs one process
  with `--embeddings` and one with `--reranking` (`/reranking`); set `--alias`
  to the configured model name. **Ollama** serves embeddings only: set
  `retrieval.auto_rerank: false`, and the trace shows
  `decision_reason: auto_disabled`; left on, every rerank is `failed` with a 404.
- **Day GPU reranker:** when it is unavailable, the regular endpoint scores
  instead and the trace records `fallback: lemonade` with a reason. Broken
  scores from a live day server stay `failed`.
