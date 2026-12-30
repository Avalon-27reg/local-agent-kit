# ccr-image-cap - Multimodal Tool-Result Image Recovery & Cap for CCR v3

`packages/ccr-image-cap/ccr-image-cap.mjs` is a native provider plugin targeting **`@musistudio/claude-code-router >= 3.0`** (`@the-next-ai/ai-gateway`).

## Problem Solved

1. **Lost `tool_result` Images on Anthropic-to-OpenAI Conversion:** When Claude Code reads a screenshot or diagram and routes through Claude Code Router v3 to an OpenAI-compatible vision model (such as local Qwen-VL / vLLM), the default protocol converter stringifies `tool_result` arrays into plain text inside `role: "tool"`. That floods the prompt with hundreds of kilobytes of raw base64 characters instead of real vision tokens.
2. **Multi-Turn `--limit-mm-per-prompt` Crashes:** Local vLLM servers typically enforce `--limit-mm-per-prompt` (often `4` images per request). Because coding agents resend the full conversation history on every turn, inspecting a 5th screenshot crashes the entire session with `HTTP 400 At most 4 image(s) may be provided in one prompt`.

## Protocol Contract & Magic-Byte Validation

`ccr-image-cap` hooks `transformRequest` (`createGatewayPlugin()`) strictly when `sourceAdapterKey === "anthropic_messages"` and `targetProvider === "openai"`:

| Feature | Guarantee |
|---|---|
| Supported MIME signatures | `image/png`, `image/jpeg`, `image/webp`, and `image/gif` (`GIF87a` / `GIF89a`) verified against canonical base64 and magic bytes |
| Mixed text + image blocks | Preserves text inside `role: "tool"` and defers multimodal `image_url` blocks into a synthetic `role: "user"` turn immediately after the complete tool-result sequence |
| Untouched payloads | Native OpenAI requests, non-image JSON arrays, SVGs, remote URLs, unknown keys, and mismatched signatures pass through unchanged |
| Sliding window (`CCR_MAX_IMAGES`) | Keeps only the `CCR_MAX_IMAGES` newest images across the entire request (counting both direct user attachments and tool images); older images become a concise text note |
| Safe integer parsing | Strictly validates `CCR_MAX_IMAGES >= 1` (default `4`); invalid values like `"abc"`, `"0"`, `"-5"`, or `""` safely fall back to `4` without `NaN` |
| Zero sensitive logging | Logs only `{ event, requestId, imageCount, resultCount }` and `{ event, requestId, dropped, kept }` - never image base64, prompts, or API keys |

## Configuration in Claude Code Router v3

Print the ready-to-use configuration fragment for your installed package path (when invoked from an ephemeral `npx` cache, runtime files are automatically staged into `${XDG_DATA_HOME:-~/.local/share}/local-agent-kit` or `--install-dir <dir>` so `modulePath` remains stable across cache cleanups):

```bash
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config
```

Register `coreGatewayPlugin` inside `coreGateway.config.plugins` alongside the `ccrWrapperPlugin` permission entry (`permissions: ["core-gateway-config"]`) via your CCR v3 configuration workflow when no active requests are in flight.

## Offline Loopback & Live Gateway Verification

`local-agent-kit` ships two complementary integration tests in `packages/ccr-image-cap/tests/`:

```bash
# 1. Offline unit + loopback HTTP pipeline tests (including >300,000 byte base64 PNG):
node --test packages/ccr-image-cap/tests/*.test.mjs

# 2. Live integration test against an installed @the-next-ai/ai-gateway entry:
CCR_AI_GATEWAY_ENTRY=/path/to/@the-next-ai/ai-gateway/dist/index.js node --test packages/ccr-image-cap/tests/gateway-live.test.mjs
```
