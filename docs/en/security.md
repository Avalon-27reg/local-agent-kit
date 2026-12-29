# Security Model & Hardening Perimeter

`Local-Agent-Kit` is engineered with a **fail-closed, read-only-first** security posture so exposing a local LLM proxy or a mobile Telegram remote never opens unauthenticated network ports, shell execution holes, or secret exfiltration paths.

## 1. Fail-Closed Startup & Owner-Only Authentication (`exit 78`)

Both `vllm-bridge` and `telegram-agent-bridge` validate every security boundary before opening sockets or making outbound calls, returning BSD `EX_CONFIG` (`exit 78`, paired with `RestartPreventExitStatus=78` in `systemd`):

| Check | Enforcement | Failure Action |
|---|---|---|
| `vllm-bridge` bind host | Must be loopback (`127.0.0.0/8`, `::1`, `localhost`) unless `VLLM_BRIDGE_ALLOW_REMOTE=1` | Prints diagnostic to `stderr` and exits `78` |
| `OWNER_TELEGRAM_ID` | Required strict regex `^[1-9][0-9]{4,14}$`; every message verifies `chat.type == "private"`, `not from.is_bot`, and `chat.id == from.id == OWNER_TELEGRAM_ID` | Exits `78` on bad config; silently drops all non-owner updates |
| `ALLOWED_WORKSPACES` | Required existing directories; broad roots `/`, `$HOME`, `/tmp`, `/etc`, `/var` and secret paths are rejected | Exits `78` before starting poller or runner |
| Token & `.env` hygiene | Bot tokens are masked as `<bot_id>:[REDACTED]` in all logs/errors; `doctor --env-path` checks `0600` via `stat()` without reading secret values | `doctor` exits `1` if permissions are wider than `0600` |

## 2. True Read-Only `plan` Default vs Opt-In `work` Containerization

By default, `AGENT_DEFAULT_MODE=plan` and `AGENT_ALLOW_WRITE=0`:

- **Dual-Layer Write Block:** Both `bridge.py` (rejecting `/work`, inline `work` prefixes, `/mode work`, and resuming past `work` sessions) and `runner.py` (refusing any `job.json` where `mode != "plan"` with `exit 78`) block write execution unless `AGENT_ALLOW_WRITE=1` is explicitly set.
- **No Shell Execution in `plan` Mode:** When running `agy` in `plan` mode, `runner.py` passes `--mode plan` and restricts `permissions.allow` strictly to `read_file` on `[cwd, inbox_dir, out_dir]` - **strictly omitting `command(*)` and `write_file`**. Prompt injection inside an inspected repository cannot execute arbitrary shell commands or read files outside the workspace.
- **Important Warning for `AGENT_ALLOW_WRITE=1` (`work` mode):** Enabling `AGENT_ALLOW_WRITE=1` scopes `write_file` to `[cwd, out_dir]` and enables `command(*)` so coding agents can run compilers and test suites. Because shell commands run with the OS privileges of the bridge process, **always run `telegram-agent-bridge` inside an isolated container, VM, or dedicated unprivileged OS user account** whenever `AGENT_ALLOW_WRITE=1` is enabled.

## 3. Workspace File Sandbox, Symlink Guard & Process-Group Locking

File retrieval (`/get`) and agent attachments (`SEND_FILE:` / `job_dir/out`) are mediated by `is_safe_send_path`:

- **Zero Access Outside Workspaces:** Only files whose resolved `realpath` resides strictly inside a configured `ALLOWED_WORKSPACES` directory (or the active job's `job_dir/out`) can be read or sent (`0` access to the rest of `$HOME` or `/tmp`). Any symlink escaping those roots is blocked.
- **Comprehensive Secret Blacklist on Both Raw & Resolved Paths:** Every segment of both the unexpanded path and `realpath` is checked against `.env`, `.env.*`, `*.env`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config/gh`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `.pgpass`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `config.sqlite`, `*secret*`, `*token*`, and `*credential*`.
- **Race-Free `fcntl` Locks & `killpg` Escalation:** `poller.lock` prevents duplicate pollers before `getUpdates`; `state.lock` serializes all `state.json`, `inbox_recent.json`, and `jobs/<id>` (`mkdir(exist_ok=False)`) mutations; `/stop` writes `cancel.flag` (checked immediately after `job.lock`) and escalates `os.killpg(pgid, SIGTERM) -> 10s -> SIGKILL` across both agent and STT process groups.

```bash
# Verify Node >= 20, Python >= 3.10, and 0600 permissions on your environment file:
chmod 600 ~/.config/local-agent-kit/agent-kit.env
npx --yes github:Avalon-27reg/local-agent-kit doctor --env-path ~/.config/local-agent-kit/agent-kit.env
```
