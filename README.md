**English** | [Русский](./README.ru.md) | [简体中文](./README.zh-CN.md) | [Español](./README.es.md)

# Local-Agent-Kit - Zero-Dependency POSIX Bridges for Local vLLM/Qwen & Mobile Telegram Control

**Local-Agent-Kit** (`local-agent-kit`) is a zero-dependency (`"dependencies": {}`) MIT suite of POSIX (`Linux` / `macOS`, or `WSL2` on Windows) infrastructure bridges built on the Node.js `>= 20` and Python `>= 3.10` standard libraries: an HTTP/1.1 canonical-header and model-alias proxy for `vLLM`, a multimodal `tool_result` image recovery and cap plugin for Claude Code Router v3 (`@musistudio/claude-code-router >= 3.0`), and a read-only-first mobile Telegram control remote for local coding agents.

[Why Local-Agent-Kit](#why-local-agent-kit) · [Quick Start](#quick-start) · [Architecture](#architecture-of-the-three-bridges) · [CLI & Exit Codes](#cli-reference-and-exit-codes) · [Security](#security-perimeter-and-read-only-defaults) · [Ecosystem](#shipsense-ecosystem) · [Credits & License](#credits-and-license)

---

## Why Local-Agent-Kit

Running coding agents (Claude Code via CCR v3, Antigravity `agy`, Codex, OpenCode) against local GPU servers (`vLLM`, `llama-proxy`, `Qwen3-Coder`, `Qwen-VL`) hits three recurring infrastructure gaps that bloat prompts or crash long sessions:

- **Lowercase HTTP header rejections & model churn (`vllm-bridge`):** Node.js `undici` sends lowercase headers (`content-length`) that strict C++ proxies reject with `HTTP 400`, while `vLLM` lacks a `llama.cpp`-style `GET /slots` queue probe. `vllm-bridge` canonicalizes headers in a race-free sequential HTTP/1.1 loop, guards against request smuggling, exposes keep-alive `/slots` over Prometheus `/metrics`, and ships non-invasive passthrough defaults plus an opt-in anti-loop preset for `Qwen3-Coder`.
- **Lost `tool_result` images & `--limit-mm-per-prompt` crashes (`ccr-image-cap`):** Protocol conversion from Anthropic `tool_result` blocks to OpenAI chat turns base64 screenshots into raw text, and reading a 5th screenshot crashes `vLLM` with `HTTP 400`. `ccr-image-cap` verifies `PNG`/`JPEG`/`WebP`/`GIF` magic bytes, restores `image_url` vision blocks in CCR v3 (`@the-next-ai/ai-gateway`), and enforces a sliding `CCR_MAX_IMAGES` window.
- **Unsafe or blocking mobile Telegram bots (`telegram-agent-bridge`):** Ad-hoc Telegram wrappers often default to unrestricted shell access or block their polling loop during local LLM calls. `telegram-agent-bridge` defaults to true read-only `plan` mode (`agy --mode plan` without `command(*)` or `write_file`), acquires `poller.lock` before `getUpdates`, runs `openai_local` queries asynchronously in `runner.py` so `/stop` always works, and sandboxes `/get` and `SEND_FILE:` strictly inside `ALLOWED_WORKSPACES`.
- **Zero runtime npm or pip dependencies:** Core HTTP proxying, CCR v3 request transformation, Telegram long-polling (`urllib.request`), `fcntl` locking, and `systemd --user` templating work out of the box with `0` third-party runtime packages (`faster-whisper` is optional for voice notes).

---

## Quick Start

Requires **Linux or macOS** (or **WSL2** on Windows), **Node.js >= 20**, and **Python >= 3.10**.

```bash
# 1. Run all >= 50 offline unit and loopback tests across all 3 modules (no GPU, .git, or network needed):
npx --yes github:Avalon-27reg/local-agent-kit selftest

# 2. Check Node/Python versions and verify 0600 permissions on your env file (never reads secret values):
npx --yes github:Avalon-27reg/local-agent-kit doctor --env-path ~/.config/local-agent-kit/agent-kit.env

# 3. Print the ready-to-use plugin JSON snippet for Claude Code Router v3 (@musistudio/claude-code-router >= 3.0):
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config

# 4. Start the loopback HTTP/1.1 vLLM proxy (127.0.0.1:8096 -> 127.0.0.1:8000):
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000

# 5. Start the standalone read-only-first Telegram agent remote or render systemd --user units:
npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
npx --yes github:Avalon-27reg/local-agent-kit install-systemd --dry-run
```

---

## Architecture of the Three Bridges

Full bilingual module guides live in [`docs/en/`](./docs/en/) and [`docs/ru/`](./docs/ru/) ([`vllm-bridge.md`](./docs/en/vllm-bridge.md), [`ccr-image-cap.md`](./docs/en/ccr-image-cap.md), [`telegram-agent-bridge.md`](./docs/en/telegram-agent-bridge.md), [`security.md`](./docs/en/security.md)):

| Module | Runtime | Purpose & Key Guarantees |
|---|---|---|
| [`packages/vllm-bridge`](./docs/en/vllm-bridge.md) | Python `>= 3.10` (`asyncio`) | Canonical `Title-Case` headers, `Host` rewrite, passthrough defaults, CL/TE smuggling `400` & `413` size guards, SSE streaming, keep-alive `/slots` (`<= 4 MiB` `/metrics`) |
| [`packages/ccr-image-cap`](./docs/en/ccr-image-cap.md) | Node.js `>= 20` ESM (CCR v3) | Recovers magic-byte-verified `PNG`/`JPEG`/`WebP`/`GIF` images from Anthropic `tool_result` into OpenAI `image_url` and caps request history to `CCR_MAX_IMAGES` newest images |
| [`packages/telegram-agent-bridge`](./docs/en/telegram-agent-bridge.md) | Python `>= 3.10` (`urllib` + `fcntl`) | `standalone` & `hermes` transports; `agy`, async `openai_local`, and `custom_argv` backends; true read-only `plan` default, Topics, Reply branching, `killpg` `/stop`, optional `faster-whisper` STT |

---

## CLI Reference and Exit Codes

```bash
# Install systemd --user service templates (with Restart=on-failure and RestartPreventExitStatus=78;
# when run via ephemeral npx cache, runtime files auto-stage into ~/.local/share/local-agent-kit or --install-dir):
npx --yes github:Avalon-27reg/local-agent-kit install-systemd \
  --target-dir ~/.config/systemd/user \
  --install-dir ~/.local/share/local-agent-kit \
  --env-path ~/.config/local-agent-kit/agent-kit.env
```

| Exit Code | Meaning | Typical Trigger |
|---|---|---|
| `0` | Success | `selftest` passed, `doctor` clean (`0600`), config printed, or daemon stopped cleanly |
| `1` | Runtime / lock error | `poller.lock` already held by a running poller before `getUpdates`, or `--env-path` permissions wider than `0600` |
| `2` | CLI / platform usage error | Native `win32` outside `WSL2`, Node `< 20`, Python `< 3.10`, or unknown subcommand/flag |
| `78` | Fatal configuration / conflict (`EX_CONFIG`) | Non-loopback `vllm-bridge` bind without `VLLM_BRIDGE_ALLOW_REMOTE=1`, invalid `OWNER_TELEGRAM_ID`, unsafe `ALLOWED_WORKSPACES`, or Telegram `HTTP 409 Conflict` |

---

## Security Perimeter and Read-Only Defaults

- **True Read-Only `plan` Perimeter (`AGENT_ALLOW_WRITE=0`):** Both `bridge.py` and `runner.py` block `work` commands, `/mode work`, and resuming past `work` sessions unless `AGENT_ALLOW_WRITE=1`; in `plan` mode, `agy` runs with `--mode plan` and `read_file` restricted to `[cwd, inbox_dir, out_dir]` (**strictly without `command(*)` or `write_file`**). When enabling `AGENT_ALLOW_WRITE=1`, run inside a container or dedicated unprivileged OS user (see [`docs/en/security.md`](./docs/en/security.md)).
- **Strict Workspace File Sandbox:** `/get` and `SEND_FILE:` resolve `realpath` and allow files exclusively inside `ALLOWED_WORKSPACES` and `job_dir/out` (`0` access to `/`, `$HOME`, or `/tmp`, blocking escaping symlinks and `.env*`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config/gh`, `.npmrc`, `*.pem`, `*.key`, `*secret*`, `*token*`, `*credential*`).
- **Loopback & Single-Instance Guarantees:** `vllm-bridge` refuses `0.0.0.0` binds with `exit 78` unless `VLLM_BRIDGE_ALLOW_REMOTE=1`; `poller.py` locks `poller.lock` before calling `getUpdates`, masks tokens as `<bot_id>:[REDACTED]`, and `systemd` templates set `RestartPreventExitStatus=78`.

---

## ShipSense Ecosystem

Local-Agent-Kit is part of an open-source product line for disciplined AI-assisted engineering:

| Product | Focus | Status |
|---|---|---|
| **[ShipSense](https://github.com/Avalon-27reg/shipsense)** | Zero-dependency CLI toolkit, 66 production field rules, mechanical code guards, and 19 portable agent skills | Live (MIT) |
| **[ShipQueue](https://github.com/Avalon-27reg/shipqueue)** | Autonomous multi-model delivery harness and release queue executing audited ShipSense plans | Live (MIT) |
| **[ShipBench](https://github.com/Avalon-27reg/ship-bench)** | Visual two-tier TypeScript coding agent benchmark with hidden tests, offline Playwright verification, and Before/After scorecards | Live (MIT) |
| **[Founder-Mastery](https://github.com/Avalon-27reg/founder-mastery)** | Non-code founder advisory board (copywriting, GEO/AI search visibility, management, HR, service operations, finance) and `.docx` handover pack | Live (MIT) |
| **[ShipGraphic](https://github.com/Avalon-27reg/shipgraphic)** | Zero-dependency vector SVG, HTML, and PNG infographic CLI driven from a compact text DSL | Live (MIT) |
| **Local-Agent-Kit** | Infrastructure bridges for local vLLM/Qwen coding agents (multimodal image cap, header proxy, and mobile voice/thread Telegram remote) | This repository (MIT) |

---

## Credits and License

- **License:** Released under the [MIT License](./LICENSE).
- **Third-Party Notices:** `Local-Agent-Kit` ships with zero runtime npm dependencies (`"dependencies": {}`), using the Node.js `>= 20` and Python `>= 3.10` standard libraries. Repository guards adapt concepts from `ShipSense` and `addyosmani/agent-skills` (`MIT`). Optional external integrations (`@musistudio/claude-code-router >= 3.0` and `faster-whisper`) are installed separately by the user. Full details live in [CREDITS.md](./CREDITS.md).
