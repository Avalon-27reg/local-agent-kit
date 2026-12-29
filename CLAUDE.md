# Local-Agent-Kit - Repository Map

`Local-Agent-Kit` (`local-agent-kit`) is a zero-dependency open-source (MIT) suite of POSIX infrastructure bridges for local vLLM/Qwen coding agents and mobile Telegram agent control.

## Layout

- `bin/local-agent-kit.mjs`: POSIX Node.js `>= 20` ESM CLI (`doctor`, `print-ccr-config`, `vllm-bridge`, `telegram-bridge`, `install-systemd`, `selftest`).
- `packages/vllm-bridge/`: Python `>= 3.10` stdlib HTTP/1.1 header-canonicalizing and model-alias proxy (`vllm_bridge.py` + `tests/test_vllm_bridge.py`) with non-invasive passthrough defaults, HTTP smuggling/size guards, and keep-alive `/slots` readiness probing.
- `packages/ccr-image-cap/`: Native provider plugin (`ccr-image-cap.mjs` + `tests/*.mjs`) for `@musistudio/claude-code-router >= 3.0` (`@the-next-ai/ai-gateway`) that restores base64 `tool_result` images into multimodal `image_url` blocks and enforces a sliding `CCR_MAX_IMAGES` window.
- `packages/telegram-agent-bridge/`: Owner-only mobile Telegram remote (`poller.py`, `bridge.py`, `runner.py`, `stt.py`, `hermes_plugin.py`, `plugin.yaml`, `tests/test_telegram_bridge.py`) supporting `standalone` stdlib long-polling and `hermes` gateway hooks, read-only `plan` mode by default, `fcntl` state locking, process-group cancellation, strict workspace sandboxing, and optional `faster-whisper` voice transcription.
- `systemd/`: User service templates (`vllm-bridge.service`, `telegram-agent-bridge.service`) with `Restart=on-failure` and `RestartPreventExitStatus=78`.
- `docs/{en,ru}/`: Bilingual module guides and security model (`100%` structural parity; `0` Cyrillic in `docs/en/`; `0` `U+2014` in `docs/ru/`).
- `scripts/{oss-hygiene-check,floor-guard}.mjs`: Secret/privacy and diff-quality guards.
- `tests/*.test.mjs`: Top-level CLI, documentation parity, tarball packaging, and OSS hygiene tests.

## Invariants & Gates

- Zero runtime npm dependencies (`"dependencies": {}`); POSIX target (`Linux` / `macOS`, or `WSL2` on Windows).
- Keep installed package directories strictly read-only at runtime (`PYTHONDONTWRITEBYTECODE=1`, state written only to configured state/temp directories).
- Never commit `.env` files, tokens, personal user IDs, private IP addresses, or local home paths.
- Run `npm test && node bin/local-agent-kit.mjs selftest && npm run check:oss-hygiene && npm run check:floor-guard` before committing changes.
