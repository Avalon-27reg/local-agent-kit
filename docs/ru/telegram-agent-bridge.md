# telegram-agent-bridge - Мобильный Telegram-пульт для локальных кодинг-агентов

`packages/telegram-agent-bridge/` превращает личного Telegram-бота 1:1 в защищённый мобильный пульт только для владельца (read-only по умолчанию) для управления локальными агентами (`agy`, локальными `vLLM`/`Qwen` по OpenAI API или любым CLI-инструментом) с поддержкой Тем, продолжения веток по свайпу Reply, обмена файлами и опциональной расшифровкой голоса.

## Архитектура: два транспорта и три бэкенда агентов

| Уровень | Варианты | Описание |
|---|---|---|
| Транспорт (`--transport`) | `standalone` (по умолчанию) или `hermes` | `standalone` (`poller.py`) работает на stdlib `urllib.request` Python `>= 3.10` (`0` pip-зависимостей); `hermes` (`hermes_plugin.py`) подключается хуком в шлюз `hermes-agent` |
| Бэкенд: `agy` | `AGENT_BACKEND=agy` | По умолчанию запускает `agy --mode plan` строго без `command(*)` и `write_file`; поддерживает продолжение веток через `--conversation` |
| Бэкенд: `openai_local` | `AGENT_BACKEND=openai_local`, `/q <текст>` или `/mode qwen` | Выполняет запросы **асинхронно** через фоновый `runner.py` к `OPENAI_LOCAL_BASE_URL`, не блокируя цикл `poller.py` и приём команды `/stop` |
| Бэкенд: `custom_argv` | `AGENT_BACKEND=custom_argv` | Запускает массивы `AGENT_CUSTOM_PLAN_ARGV_JSON` / `AGENT_CUSTOM_WORK_ARGV_JSON` напрямую без `shell=True` (`{prompt}`, `{cwd}`, `{out_dir}`, `{model}`) |
| Голос STT (опционально) | `stt.py` (`faster-whisper`) | Распознаёт `.ogg`/`.opus`/`.mp3`/`.m4a` в прерываемой группе процессов; без пакета выводит подсказку `python3 -m pip install --user "faster-whisper>=1.0.0"` |

## Надёжность автономного поллера и доставки ответов

- **Single-instance замок `poller.lock` до сетевых вызовов:** `poller.py` захватывает `fcntl.flock(LOCK_EX | LOCK_NB)` на `STATE_DIR/poller.lock` строго до первого запроса `getUpdates`. Случайный запуск второго поллера сразу завершается локально с `exit 1`, не вызывая `409 Conflict` у рабочего `systemd`-сервиса.
- **Атомарный `offset` и защита от сбоев API:** записывает `last_update_id` под `state.lock` до спавна `runner.py`, ставит таймаут сокета `poll_timeout + 15s`, маскирует токен бота как `<bot_id>:[REDACTED]` во всех логах, игнорирует `edited_message`, соблюдает `HTTP 429 Retry-After`, завершается с `exit 78` при `HTTP 409 Conflict` и ограничивает скачивание `getFile <= 20 МБ` как по метаданным, так и при потоковом чтении (отсечка `20 МБ + 1` байт).
- **Гарантированная доставка ответов:** `runner.py` делает 3 попытки отправки с экспоненциальной паузой, автоматически переключается на plain-text при `HTTP 400` на разметку, аккуратно делит длинные тексты по абзацам и отправляет файлы и ответы крупнее `10 МБ` через `sendDocument`.

## Команды чата и работа с ветками диалога

Настройте переменные окружения (файл с правами `0600`) и запустите автономный поллер (или установите `systemd --user` юниты через `install-systemd`, который при запуске из временного кэша `npx` автоматически синхронизирует runtime в `${XDG_DATA_HOME:-~/.local/share}/local-agent-kit` или `--install-dir <dir>`):

```bash
export OWNER_TELEGRAM_ID="123456789"
export TELEGRAM_BOT_TOKEN="123456:REPLACE_WITH_YOUR_BOTFATHER_TOKEN"
export ALLOWED_WORKSPACES="app=/srv/workspaces/my-app:api=/srv/workspaces/my-api"
export BOT_LANG="ru"

npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
```

- **Обычный текст, фото, документ или голосовое:** продолжает активную ветку текущего чата (в окне `4 ч`) или выделенной Темы Telegram (постоянная ветка для каждого `message_thread_id`).
- **Свайп «Ответить» (Reply) на `#ID` или `/r <ID> <текст>`:** продолжает указанную сохранённую сессию.
- **`/new [задача]` · `/plan <задача>` · `/q <вопрос>`:** начинает новую ветку, принудительно включает read-only анализ или асинхронно опрашивает `openai_local`.
- **`/cd <воркспейс>` · `/m <модель>` · `/mode [plan|work|agy|qwen]`:** переключает воркспейс, алиас модели или режим работы (`work` требует `AGENT_ALLOW_WRITE=1`).
- **`/get <имя файла>` · `/jobs` · `/show [ID]` · `/stop [ID|all]`:** присылает разрешённый песочницей файл из воркспейса, показывает статус задач или останавливает группу процессов (`SIGTERM -> 10 с -> SIGKILL`).
