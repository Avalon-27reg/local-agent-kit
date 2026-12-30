# vllm-bridge - HTTP/1.1 прокси заголовков и алиасов моделей для локального vLLM

`packages/vllm-bridge/vllm_bridge.py` - не требующий внешних пакетов HTTP/1.1 прокси на стандартной библиотеке Python `>= 3.10` (`asyncio`), работающий на локальном интерфейсе (`127.0.0.1:8096`) перед серверами инференса `vLLM` и `llama-proxy`.

## Зачем нужен vllm-bridge

1. **Канонический регистр HTTP-заголовков:** клиенты на Node.js `fetch` / `undici` (включая Claude Code Router и OpenCode) отправляют имена заголовков в нижнем регистре (`content-length`, `content-type`). Строгие прокси вроде `llm-proxy` отклоняют такие запросы с `HTTP 400 Invalid HTTP request received`. `vllm-bridge` приводит все заголовки к каноническому виду `Title-Case` и перезаписывает `Host` на `VLLM_UPSTREAM_HOST:VLLM_UPSTREAM_PORT`.
2. **Стабильные алиасы моделей и опциональные лимиты генерации:** конфигурации агентов ссылаются на постоянный короткий алиас (например `qwen-local`), пока на GPU-сервере обновляются веса моделей. Опциональные границы токенов и параметры сэмплинга защищают от переполнения контекстного окна и зацикливания вызовов инструментов без правки кода клиентов.
3. **Проверка готовности `GET /slots` поверх Prometheus:** очереди задач, ожидающие эндпоинт `GET /slots` в формате `llama.cpp`, могут опрашивать `vllm-bridge` в рамках постоянных keep-alive соединений; мост запрашивает `/metrics` у апстрима (`<= 4 МБ`) и переводит `vllm:num_requests_running` + `vllm:num_requests_waiting` в `HTTP 200` (свободно) или `HTTP 503` (занято).

## Неинвазивные passthrough-дефолты и пресет для Qwen3-Coder

По умолчанию `vllm-bridge` работает в **чистом режиме passthrough**, не подмешивая нестандартные поля и не изменяя `max_tokens` у сторонних OpenAI-совместимых моделей:

| Переменная окружения | По умолчанию | Поведение |
|---|---|---|
| `VLLM_BRIDGE_HOST` | `127.0.0.1` | Адрес бинда (`127.0.0.1`, `::1`, `[::1]`, `localhost`; `exit 78` вне loopback без `VLLM_BRIDGE_ALLOW_REMOTE=1`) |
| `VLLM_BRIDGE_PORT` | `8096` | Локальный TCP-порт прослушивания |
| `VLLM_UPSTREAM_HOST` | `127.0.0.1` | Хост апстрима vLLM или `llama-proxy` (IPv4, имя хоста или IPv6 `::1` / `[::1]` с RFC 9110 заголовком `Host: [::1]:port`) |
| `VLLM_UPSTREAM_PORT` | `8000` | Порт апстрима vLLM или `llama-proxy` |
| `VLLM_ENABLE_THINKING` | `passthrough` | `passthrough` (не трогать), `true` или `false` (`chat_template_kwargs.enable_thinking`) |
| `VLLM_MIN_OUTPUT_TOKENS` | `0` | `0` = passthrough; положительное число поднимает слишком малый `max_tokens` |
| `VLLM_MAX_OUTPUT_TOKENS` | `0` | `0` = passthrough; положительное число ограничивает потолок `max_tokens` / `max_completion_tokens` |
| `VLLM_DEFAULT_SAMPLING_JSON` | `""` | Пусто = passthrough; JSON-объект подставляется только если клиент не передал `temperature` |
| `VLLM_MODEL_ALIASES_JSON` | `"{}"` | JSON-словарь `{"алиас-клиента": "id-модели-на-сервере"}` |
| `VLLM_MAX_BODY_BYTES` | `33554432` | Лимит размера тела запроса (`32 МБ`); при превышении возвращается `HTTP 413` |
| `VLLM_CONNECT_TIMEOUT_S` | `10` | Таймаут коннекта к апстриму (`HTTP 502` при отказе, `HTTP 504` при таймауте) |

Рекомендуемый пресет для **Qwen3-Coder (`Qwen3-Coder-30B-A3B-Instruct`)**, устраняющий пустые ответы из-за поля рассуждений и петли повторов инструментов:

```bash
VLLM_ENABLE_THINKING=false
VLLM_MIN_OUTPUT_TOKENS=1024
VLLM_MAX_OUTPUT_TOKENS=16384
VLLM_DEFAULT_SAMPLING_JSON='{"temperature":0.7,"top_p":0.8,"top_k":20,"repetition_penalty":1.05}'
VLLM_MODEL_ALIASES_JSON='{"qwen-local":"Qwen/Qwen3-Coder-30B-A3B-Instruct"}'
```

## Защита HTTP/1.1 фрейминга и keep-alive `/slots`

`vllm-bridge` обрабатывает каждое клиентское соединение в строгом последовательном цикле запрос-ответ HTTP/1.1 (без конкурентной гонки записи в сокет):

- **Защита от HTTP Request Smuggling (`HTTP 400`):** отклоняет запросы с одновременными `Content-Length` и `Transfer-Encoding`, дубли `Content-Length`, отрицательные или нечисловые значения `Content-Length`, некорректные имена заголовков (включая пробел перед `:`), блоки заголовков крупнее `64 КБ`, дубли `Transfer-Encoding` и любые значения `Transfer-Encoding`, отличные от точного `chunked` (например `gzip, chunked`).
- **Нормализация chunked-запросов и `HTTP 413`:** собирает входные потоки `Transfer-Encoding: chunked` (включая трейлеры) в единый запрос с точным `Content-Length` для совместимости с апстримом и возвращает чистый `HTTP 413 Payload Too Large`, если `Content-Length` или сумма чанков превысили `VLLM_MAX_BODY_BYTES`.
- **Стриминг и `/slots` на keep-alive:** передаёт потоковые ответы SSE (`text/event-stream`) и chunked-ответы без буферизации всего текста, а также обрабатывает `GET /slots` на каждом запросе keep-alive соединения (проверяя статус `HTTP 200`, де-чанкинг `/metrics`, потолок `4 МБ`, строгую границу имени метрики `' '` или `'{'` и игнорируя строки `# HELP`/`# TYPE` и Unix-timestamp в конце строки Prometheus).

```bash
# Прямой запуск через CLI на loopback-интерфейсе:
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000
```
