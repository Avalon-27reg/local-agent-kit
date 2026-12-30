# vllm-bridge - HTTP/1.1 Header & Model-Alias Proxy for Local vLLM

`packages/vllm-bridge/vllm_bridge.py` is a zero-dependency Python `>= 3.10` (`asyncio` stdlib) HTTP/1.1 reverse proxy designed to sit on loopback (`127.0.0.1:8096`) in front of local `vLLM` or `llama-proxy` inference servers.

## Why vllm-bridge Exists

1. **Canonical HTTP Header Casing:** Node.js `fetch` / `undici` clients (such as Claude Code Router and OpenCode) serialize HTTP headers in lowercase (`content-length`, `content-type`). Strict C++/custom upstream proxies like `llm-proxy` reject lowercase header names with `HTTP 400 Invalid HTTP request received`. `vllm-bridge` normalizes every outbound header to canonical `Title-Case` and rewrites `Host` to `VLLM_UPSTREAM_HOST:VLLM_UPSTREAM_PORT`.
2. **Stable Model Aliases & Optional Sampling Guards:** Coding agent configs can reference a stable alias (for example `qwen-local`) while the upstream GPU server rotates model checkpoints. Optional token floors/ceilings and default sampling parameters prevent context-window overflows and tool-call loops without modifying client source code.
3. **Prometheus-Backed `GET /slots` Readiness Probe:** Queuing runners that expect a `llama.cpp`-compatible `GET /slots` endpoint can poll `vllm-bridge` over persistent keep-alive connections; the bridge queries upstream Prometheus `/metrics` (`<= 4 MiB`) and translates `vllm:num_requests_running` + `vllm:num_requests_waiting` into `HTTP 200` (free) or `HTTP 503` (busy).

## Non-Invasive Passthrough Defaults & Qwen3-Coder Preset

By default, `vllm-bridge` operates in **pure passthrough mode** so foreign OpenAI-compatible models never receive unexpected vendor fields or altered `max_tokens`:

| Environment Variable | Default | Behavior |
|---|---|---|
| `VLLM_BRIDGE_HOST` | `127.0.0.1` | Loopback bind address (`127.0.0.1`, `::1`, `[::1]`, `localhost`; `exit 78` if non-loopback without `VLLM_BRIDGE_ALLOW_REMOTE=1`) |
| `VLLM_BRIDGE_PORT` | `8096` | Local TCP listen port |
| `VLLM_UPSTREAM_HOST` | `127.0.0.1` | Upstream vLLM or `llama-proxy` host (IPv4, hostname, or IPv6 `::1` / `[::1]` with RFC 9110 `Host: [::1]:port` formatting) |
| `VLLM_UPSTREAM_PORT` | `8000` | Upstream vLLM or `llama-proxy` port |
| `VLLM_ENABLE_THINKING` | `passthrough` | `passthrough` (untouched), `true`, or `false` (`chat_template_kwargs.enable_thinking`) |
| `VLLM_MIN_OUTPUT_TOKENS` | `0` | `0` = passthrough; positive integer raises smaller positive `max_tokens` requests |
| `VLLM_MAX_OUTPUT_TOKENS` | `0` | `0` = passthrough; positive integer caps larger `max_tokens` / `max_completion_tokens` |
| `VLLM_DEFAULT_SAMPLING_JSON` | `""` | Empty = passthrough; JSON object applied only when client omits `temperature` |
| `VLLM_MODEL_ALIASES_JSON` | `"{}"` | JSON map `{"client-alias": "upstream-model-id"}` |
| `VLLM_MAX_BODY_BYTES` | `33554432` | Maximum request payload (`32 MiB`); larger requests receive `HTTP 413` |
| `VLLM_CONNECT_TIMEOUT_S` | `10` | Upstream TCP connect timeout (`HTTP 502` on refusal, `HTTP 504` on timeout) |

Recommended opt-in preset for **Qwen3-Coder (`Qwen3-Coder-30B-A3B-Instruct`)** to prevent empty reasoning responses and repetitive tool-calling loops:

```bash
VLLM_ENABLE_THINKING=false
VLLM_MIN_OUTPUT_TOKENS=1024
VLLM_MAX_OUTPUT_TOKENS=16384
VLLM_DEFAULT_SAMPLING_JSON='{"temperature":0.7,"top_p":0.8,"top_k":20,"repetition_penalty":1.05}'
VLLM_MODEL_ALIASES_JSON='{"qwen-local":"Qwen/Qwen3-Coder-30B-A3B-Instruct"}'
```

## HTTP/1.1 Framing Hardening & Keep-Alive `/slots`

`vllm-bridge` processes each client connection in a deterministic sequential HTTP/1.1 request-response loop (eliminating bidirectional `relay()` socket write races):

- **Request Smuggling Protection (`HTTP 400`):** Rejects requests carrying both `Content-Length` and `Transfer-Encoding`, duplicate `Content-Length` headers, negative or non-ASCII-digit `Content-Length` values, malformed header names (including whitespace before `:`), header blocks exceeding `64 KiB`, duplicate `Transfer-Encoding` headers, or any `Transfer-Encoding` value other than exact `chunked` (such as `gzip, chunked`).
- **Chunked Request Normalization & `HTTP 413`:** Reassembles valid incoming `Transfer-Encoding: chunked` payloads (including trailers) into a single canonical `Content-Length` request for upstream compatibility, returning `HTTP 413 Payload Too Large` cleanly if either `Content-Length` or streamed chunks exceed `VLLM_MAX_BODY_BYTES`.
- **Streaming & Keep-Alive `/slots`:** Streams upstream SSE (`text/event-stream`) and chunked responses immediately without buffering full completions, and evaluates `GET /slots` on every request of a keep-alive connection (verifying `HTTP 200`, de-chunking `/metrics`, enforcing a `4 MiB` ceiling, matching exact metric boundaries `' '` or `'{'`, and ignoring `# HELP`/`# TYPE` comments and trailing Prometheus Unix timestamps).

```bash
# Run directly via CLI on loopback:
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000
```
