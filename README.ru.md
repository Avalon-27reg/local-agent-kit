[English](./README.md) | **Русский** | [简体中文](./README.zh-CN.md) | [Español](./README.es.md)

# Local-Agent-Kit - Zero-Dependency POSIX-мосты для локальных vLLM/Qwen и мобильный Telegram-пульт

**Local-Agent-Kit** (`local-agent-kit`) - открытый (MIT) набор инфраструктурных POSIX-мостов (`Linux` / `macOS`, на Windows - через `WSL2`) без внешних runtime-зависимостей (`"dependencies": {}`) на стандартных библиотеках Node.js `>= 20` и Python `>= 3.10`: HTTP/1.1 прокси канонических заголовков и алиасов моделей для `vLLM`, плагин восстановления и лимита мультимодальных картинок для Claude Code Router v3 (`@musistudio/claude-code-router >= 3.0`) и защищённый (read-only по умолчанию) мобильный Telegram-пульт для локальных кодинг-агентов.

[Зачем нужен](#зачем-нужен-local-agent-kit) · [Быстрый старт](#быстрый-старт) · [Архитектура](#архитектура-трёх-модулей) · [CLI и коды выхода](#справочник-cli-и-коды-выхода) · [Безопасность](#периметр-безопасности-и-read-only-дефолты) · [Экосистема](#экосистема-shipsense) · [Авторы и лицензия](#авторы-и-лицензия)

---

## Зачем нужен Local-Agent-Kit

При подключении кодинг-агентов (Claude Code через CCR v3, Antigravity `agy`, Codex, OpenCode) к локальным GPU-серверам (`vLLM`, `llama-proxy`, `Qwen3-Coder`, `Qwen-VL`) регулярно возникают три инфраструктурные поломки, раздувающие контекст или обрывающие длинные сессии:

- **Отказы из-за строчных HTTP-заголовков и смены имён моделей (`vllm-bridge`):** Node.js `undici` отправляет заголовки в нижнем регистре (`content-length`), на которые строгие C++-прокси отвечают `HTTP 400`, а у `vLLM` нет эндпоинта очереди `GET /slots` в формате `llama.cpp`. `vllm-bridge` канонизирует заголовки в последовательном цикле HTTP/1.1 без гонок записи, блокирует request smuggling, отдаёт `/slots` поверх Prometheus `/metrics` на keep-alive соединениях и по умолчанию работает в чистом режиме passthrough (с готовым опциональным пресетом против зацикливания для `Qwen3-Coder`).
- **Потеря картинок из `tool_result` и обрыв на `--limit-mm-per-prompt` (`ccr-image-cap`):** конвертация протокола Anthropic `tool_result` в OpenAI превращает base64-скриншоты в гигантский текст, а пятый скриншот в истории роняет `vLLM` с `HTTP 400`. `ccr-image-cap` проверяет сигнатуры байтов `PNG`/`JPEG`/`WebP`/`GIF`, восстанавливает мультимодальные блоки `image_url` в CCR v3 (`@the-next-ai/ai-gateway`) и держит скользящее окно из `CCR_MAX_IMAGES` самых свежих изображений.
- **Небезопасные или блокирующиеся Telegram-боты (`telegram-agent-bridge`):** самописные Telegram-обёртки часто дают агенту полный shell-доступ по умолчанию или зависают на время ответа локальной модели. `telegram-agent-bridge` работает в истинном read-only режиме `plan` по умолчанию (`agy --mode plan` без `command(*)` и без `write_file`), берёт `poller.lock` до первого `getUpdates`, выполняет запросы к `openai_local` асинхронно через `runner.py` (сохраняя мгновенную реакцию на `/stop`) и изолирует `/get` и `SEND_FILE:` строго внутри `ALLOWED_WORKSPACES`.
- **Ноль runtime-зависимостей в npm и pip:** HTTP-прокси, плагин CCR v3, автономный Telegram-поллер (`urllib.request`), файловые замки `fcntl` и генератор `systemd --user` юнитов работают сразу из коробки (`faster-whisper` ставится опционально только для голосовых сообщений).

---

## Быстрый старт

Требуется **Linux или macOS** (на Windows - внутри **WSL2**), **Node.js >= 20** и **Python >= 3.10**.

```bash
# 1. Запустить все >= 50 автономных тестов по всем 3 модулям (без GPU, .git и интернета):
npx --yes github:Avalon-27reg/local-agent-kit selftest

# 2. Проверить версии Node/Python и права 0600 на env-файле (значения секретов не читаются):
npx --yes github:Avalon-27reg/local-agent-kit doctor --env-path ~/.config/local-agent-kit/agent-kit.env

# 3. Вывести готовый JSON-фрагмент подключения плагина для Claude Code Router v3 (>= 3.0):
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config

# 4. Запустить локальный HTTP/1.1 прокси к vLLM (127.0.0.1:8096 -> 127.0.0.1:8000):
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000

# 5. Запустить автономный read-only Telegram-пульт или сгенерировать юниты systemd --user:
npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
npx --yes github:Avalon-27reg/local-agent-kit install-systemd --dry-run
```

---

## Архитектура трёх модулей

Подробная документация на двух языках расположена в [`docs/ru/`](./docs/ru/) и [`docs/en/`](./docs/en/) ([`vllm-bridge.md`](./docs/ru/vllm-bridge.md), [`ccr-image-cap.md`](./docs/ru/ccr-image-cap.md), [`telegram-agent-bridge.md`](./docs/ru/telegram-agent-bridge.md), [`security.md`](./docs/ru/security.md)):

| Модуль | Среда | Назначение и ключевые гарантии |
|---|---|---|
| [`packages/vllm-bridge`](./docs/ru/vllm-bridge.md) | Python `>= 3.10` (`asyncio`) | Канонические заголовки `Title-Case`, перезапись `Host`, passthrough-дефолты, защита от CL/TE smuggling (`400`) и переполнения (`413`), SSE-стриминг, `/slots` на keep-alive (`<= 4 МБ` `/metrics`) |
| [`packages/ccr-image-cap`](./docs/ru/ccr-image-cap.md) | Node.js `>= 20` ESM (CCR v3) | Восстанавливает проверенные по сигнатурам `PNG`/`JPEG`/`WebP`/`GIF` картинки из Anthropic `tool_result` в OpenAI `image_url` и ограничивает историю `CCR_MAX_IMAGES` новыми изображениями |
| [`packages/telegram-agent-bridge`](./docs/ru/telegram-agent-bridge.md) | Python `>= 3.10` (`urllib` + `fcntl`) | Транспорты `standalone` и `hermes`; бэкенды `agy`, асинхронный `openai_local` и `custom_argv`; read-only режим `plan` по умолчанию, Темы, Reply-ветки, `/stop` через `killpg`, опциональный `faster-whisper` |

---

## Справочник CLI и коды выхода

```bash
# Установить шаблоны сервисов systemd --user (с Restart=on-failure и RestartPreventExitStatus=78;
# при запуске из временного кэша npx runtime-файлы автоматически копируются в ~/.local/share/local-agent-kit или --install-dir):
npx --yes github:Avalon-27reg/local-agent-kit install-systemd \
  --target-dir ~/.config/systemd/user \
  --install-dir ~/.local/share/local-agent-kit \
  --env-path ~/.config/local-agent-kit/agent-kit.env
```

| Код выхода | Значение | Типичная причина |
|---|---|---|
| `0` | Успешно | Прошёл `selftest`, чистый `doctor` (`0600`), выведен конфиг или сервис штатно остановлен |
| `1` | Ошибка выполнения или замка | Замок `poller.lock` уже занят работающим поллером до `getUpdates`, либо права `--env-path` шире `0600` |
| `2` | Ошибка аргументов или платформы | Нативный `win32` вне `WSL2`, Node `< 20`, Python `< 3.10` или неизвестная подкоманда/флаг |
| `78` | Фатальная ошибка конфигурации (`EX_CONFIG`) | Бинд `vllm-bridge` вне loopback без `VLLM_BRIDGE_ALLOW_REMOTE=1`, невалидный `OWNER_TELEGRAM_ID`, опасный `ALLOWED_WORKSPACES` или `HTTP 409 Conflict` от Telegram |

---

## Периметр безопасности и read-only дефолты

- **Истинный read-only периметр `plan` (`AGENT_ALLOW_WRITE=0`):** и `bridge.py`, и `runner.py` блокируют команды `work`, `/mode work` и попытки `resume` прошлых `work`-сессий без `AGENT_ALLOW_WRITE=1`; в режиме `plan` `agy` запускается с `--mode plan` и доступом `read_file` только к `[cwd, inbox_dir, out_dir]` (**строго без `command(*)` и без `write_file`**). При включении `AGENT_ALLOW_WRITE=1` запускайте мост в контейнере или под отдельным непривилегированным пользователем ОС (см. [`docs/ru/security.md`](./docs/ru/security.md)).
- **Строгая файловая песочница воркспейсов:** `/get` и `SEND_FILE:` проверяют `realpath` и разрешают файлы исключительно внутри `ALLOWED_WORKSPACES` и `job_dir/out` (`0` доступа к `/`, `$HOME` и `/tmp`, блокировка ведущих наружу симлинков и `.env*`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config/gh`, `.npmrc`, `*.pem`, `*.key`, `*secret*`, `*token*`, `*credential*`).
- **Защита loopback и защита от дублей поллера:** `vllm-bridge` отклоняет бинд на `0.0.0.0` с `exit 78` без `VLLM_BRIDGE_ALLOW_REMOTE=1`; `poller.py` захватывает `poller.lock` до вызова `getUpdates`, маскирует токены как `<bot_id>:[REDACTED]`, а `systemd`-юниты содержат `RestartPreventExitStatus=78`.

---

## Экосистема ShipSense

Local-Agent-Kit входит в открытую линейку инструментов вокруг `ShipSense` и `ShipQueue`:

| Продукт | Назначение | Статус |
|---|---|---|
| **[ShipSense](https://github.com/Avalon-27reg/shipsense)** | Zero-dependency CLI-тулкит, 66 правил продакшена, механические кодовые сторожа и 19 переносимых скиллов для ИИ-агентов | Доступен (MIT) |
| **[ShipQueue](https://github.com/Avalon-27reg/shipqueue)** | Автономный мультимодельный харнес и очередь выката, исполняющая проверенные планы ShipSense | Доступен (MIT) |
| **[ShipBench](https://github.com/Avalon-27reg/ship-bench)** | Визуальный двухуровневый TypeScript-бенчмарк кодинг-моделей со скрытыми тестами, Playwright-проверкой и карточкой «было - стало» | Доступен (MIT) |
| **[Founder-Mastery](https://github.com/Avalon-27reg/founder-mastery)** | Предпринимательский «совет директоров» (копирайтинг, GEO-видимость в ответах ИИ, менеджмент, HR, сервис, финансы) и сборка `.docx` пакета сдачи проекта | Доступен (MIT) |
| **[ShipGraphic](https://github.com/Avalon-27reg/shipgraphic)** | Zero-dependency генератор векторных SVG, HTML и PNG-инфографик из компактного текстового DSL | Доступен (MIT) |
| **Local-Agent-Kit** | Инфраструктурные мосты для локальных моделей vLLM/Qwen (лимит картинок CCR, прокси заголовков и мобильный Telegram-пульт с голосом) | Этот репозиторий (MIT) |

---

## Авторы и лицензия

- **Лицензия:** проект распространяется под лицензией [MIT License](./LICENSE).
- **Сторонние компоненты:** `Local-Agent-Kit` не имеет runtime npm-зависимостей (`"dependencies": {}`) и опирается исключительно на стандартные библиотеки Node.js `>= 20` и Python `>= 3.10`. Кодовые сторожа репозитория основаны на `ShipSense` и `addyosmani/agent-skills` (`MIT`). Опциональные внешние инструменты (`@musistudio/claude-code-router >= 3.0` и `faster-whisper`) устанавливаются пользователем отдельно. Подробности - в [CREDITS.md](./CREDITS.md).
