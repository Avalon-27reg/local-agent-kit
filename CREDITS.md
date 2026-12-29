# Credits & Third-Party Notices

`Local-Agent-Kit` (`local-agent-kit`, `https://github.com/Avalon-27reg/local-agent-kit`) is released under the **MIT License** (Copyright (c) 2026 Avalon).

Local-Agent-Kit ships with **zero runtime npm dependencies** (`"dependencies": {}`), relying exclusively on the Node.js (`>= 20`) and Python (`>= 3.10`) standard libraries.

---

## 1. Core Bridges, Plugins & CLI (MIT)

- **Local-Agent-Kit Core (`Avalon-27reg/local-agent-kit`)** - `MIT`, Copyright (c) 2026 Avalon.
  - `packages/vllm-bridge/`: HTTP/1.1 canonical-header and model-alias proxy for vLLM and `llama-proxy` with non-invasive passthrough defaults, HTTP smuggling protection, and Prometheus-backed `/slots` readiness endpoint.
  - `packages/ccr-image-cap/`: Multimodal `tool_result` base64 image recovery and sliding-window cap plugin targeting `@musistudio/claude-code-router >= 3.0` (`@the-next-ai/ai-gateway`).
  - `packages/telegram-agent-bridge/`: Read-only-first mobile Telegram control bridge (`standalone` stdlib long-poller and `hermes` gateway hook) with `fcntl` process locking, workspace sandboxing, process-group cancellation, and optional local voice transcription.
  - `bin/local-agent-kit.mjs` & `systemd/*.service`: Unified POSIX CLI, environment diagnostics, and `systemd --user` service installer.

---

## 2. Repository Guards (MIT)

- **ShipSense Mechanical Guards (`Avalon-27reg/shipsense`)** - `MIT`, Copyright (c) 2026 Avalon.
  - `scripts/oss-hygiene-check.mjs` staged and full-history secret, path, and license scanner.
- **`addyosmani/agent-skills` (v0.6.13)** - `MIT`, Copyright (c) 2025 Addy Osmani (`https://github.com/addyosmani/agent-skills`).
  - Reference design for `scripts/floor-guard.mjs`, extended in ShipSense with `--self-check`, rename-safe git diffing, multi-language stub/config checks, and token masking.

---

## 3. Optional User-Installed Integrations (Not Bundled)

- **`@musistudio/claude-code-router` (`>= 3.0`) / `@the-next-ai/ai-gateway`** - loaded at runtime by the user's own CCR v3 installation via the `modulePath` printed by `local-agent-kit print-ccr-config`.
- **`faster-whisper` (`>= 1.0.0`, MIT)** - optional Python package installed separately by the user when voice-message transcription (`STT_ENABLED=1`) is desired in `telegram-agent-bridge`.
