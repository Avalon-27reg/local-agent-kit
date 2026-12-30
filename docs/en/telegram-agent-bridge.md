# telegram-agent-bridge - Mobile Telegram Remote for Local Coding Agents

`packages/telegram-agent-bridge/` turns a private 1:1 Telegram bot into an owner-only, read-only-first mobile control remote for local coding agents (`agy`, local OpenAI-compatible `vLLM`/`Qwen`, or any custom CLI binary) with Topics isolation, Swipe-Reply branching, file retrieval, and optional local voice transcription.

## Architecture: Two Transports & Three Agent Backends

| Layer | Options | Details |
|---|---|---|
| Transport (`--transport`) | `standalone` (default) or `hermes` | `standalone` (`poller.py`) uses Python `>= 3.10` stdlib `urllib.request` with `0` pip packages; `hermes` (`hermes_plugin.py`) hooks into an existing `hermes-agent` gateway |
| Backend: `agy` | `AGENT_BACKEND=agy` | Runs `agy --mode plan` by default without `command(*)` or `write_file`; supports conversation continuation via `--conversation` |
| Backend: `openai_local` | `AGENT_BACKEND=openai_local`, `/q <text>`, or `/mode qwen` | Dispatches chat completions **asynchronously** via background `runner.py` to `OPENAI_LOCAL_BASE_URL` so `poller.py` never blocks and `/stop` remains responsive |
| Backend: `custom_argv` | `AGENT_BACKEND=custom_argv` | Executes `AGENT_CUSTOM_PLAN_ARGV_JSON` / `AGENT_CUSTOM_WORK_ARGV_JSON` arrays directly without `shell=True` (`{prompt}`, `{cwd}`, `{out_dir}`, `{model}`) |
| Voice STT (optional) | `stt.py` (`faster-whisper`) | Transcribes `.ogg`/`.opus`/`.mp3`/`.m4a` voice notes in a cancellable process group; prints `python3 -m pip install --user "faster-whisper>=1.0.0"` if absent |

## Standalone Poller & Delivery Reliability

- **Single-Instance `poller.lock` Before Network Calls:** `poller.py` acquires `fcntl.flock(LOCK_EX | LOCK_NB)` on `STATE_DIR/poller.lock` before its first `getUpdates` call. Starting a second poller exits immediately with `exit 1` locally instead of triggering a `409 Conflict` against a running `systemd` service.
- **Crash-Safe Offset & Error Handling:** Persists `last_update_id` atomically under `state.lock` before spawning `runner.py`, sets socket timeout to `poll_timeout + 15s`, masks bot tokens as `<bot_id>:[REDACTED]` across all logs, ignores `edited_message`, obeys `HTTP 429 Retry-After`, exits `78` on `HTTP 409 Conflict`, and enforces a `<= 20 MiB` cap on both `getFile` metadata and streaming downloads (`20 MiB + 1` byte cutoff).
- **Resilient Outbound Delivery:** `runner.py` retries outbound Telegram API calls 3 times with exponential backoff, automatically falls back to plain text if markup returns `HTTP 400`, splits long answers cleanly on paragraph boundaries, and switches to `sendDocument` for files or responses exceeding `10 MiB`.

## Chat Commands & Branching Workflow

Configure `.env` (`chmod 600`) and launch the standalone poller (or install `systemd --user` units via `install-systemd`, which automatically stages ephemeral `npx` runs into `${XDG_DATA_HOME:-~/.local/share}/local-agent-kit` or `--install-dir <dir>`):

```bash
export OWNER_TELEGRAM_ID="123456789"
export TELEGRAM_BOT_TOKEN="123456:REPLACE_WITH_YOUR_BOTFATHER_TOKEN"
export ALLOWED_WORKSPACES="app=/srv/workspaces/my-app:api=/srv/workspaces/my-api"
export BOT_LANG="en"

npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
```

- **Plain text, photo, document, or voice note:** Continues the active branch in the current chat (within `4h` idle window) or dedicated Telegram Topic (persistent per `message_thread_id`).
- **Swipe Reply on `#ID` or `/r <ID> <prompt>`:** Resumes that exact saved conversation branch.
- **`/new [prompt]` · `/plan <prompt>` · `/q <question>`:** Starts a clean branch, forces read-only analysis, or queries `openai_local` asynchronously.
- **`/cd <workspace>` · `/m <model>` · `/mode [plan|work|agy|qwen]`:** Switches workspace, model alias, or execution mode (`work` requires `AGENT_ALLOW_WRITE=1`).
- **`/get <filename>` · `/jobs` · `/show [ID]` · `/stop [ID|all]`:** Fetches a sandbox-approved workspace file, inspects jobs, or cancels active process groups (`SIGTERM -> 10s -> SIGKILL`).
