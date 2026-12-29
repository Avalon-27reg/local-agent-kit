import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import {
  DEFAULT_MAX_IMAGES,
  MAX_IMAGES,
  createGatewayPlugin,
  repairToolImages,
  resolveMaxImages
} from "../ccr-image-cap.mjs";

const SAVED_CCR_MAX = process.env.CCR_MAX_IMAGES;

afterEach(() => {
  if (SAVED_CCR_MAX === undefined) {
    delete process.env.CCR_MAX_IMAGES;
  } else {
    process.env.CCR_MAX_IMAGES = SAVED_CCR_MAX;
  }
});

const TINY_PNG = {
  type: "image",
  source: {
    type: "base64",
    media_type: "image/png",
    data: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7gAAAABJRU5ErkJggg=="
  }
};

function buildFixture(contents = [[TINY_PNG]], extra = {}) {
  const logs = [];
  return {
    sourceAdapterKey: "anthropic_messages",
    targetProvider: "openai",
    request: {
      id: "req-fixture-1",
      log: { info: (...args) => logs.push(args) },
      body: {
        messages: [
          {
            role: "user",
            content: contents.map((content, index) => ({
              type: "tool_result",
              tool_use_id: `call_${index}`,
              content
            }))
          }
        ]
      }
    },
    upstreamRequest: {
      url: "http://127.0.0.1/v1/chat/completions",
      headers: { authorization: "Bearer synthetic-test-secret" },
      body: {
        model: "qwen-coder-fixture",
        tools: [{ type: "function", function: { name: "Read" } }],
        stream: true,
        messages: [
          {
            role: "assistant",
            tool_calls: contents.map((_, index) => ({
              id: `call_${index}`,
              type: "function",
              function: { name: "Read", arguments: "{}" }
            }))
          },
          ...contents.map((content, index) => ({
            role: "tool",
            tool_call_id: `call_${index}`,
            content: typeof content === "string" ? content : JSON.stringify(content)
          }))
        ]
      }
    },
    logs,
    ...extra
  };
}

test("1. native CCR v3 ai-gateway factory exposes provider-plugin transformRequest contract", () => {
  const plugin = createGatewayPlugin();
  assert.ok(Array.isArray(plugin.providerPlugins));
  assert.equal(plugin.providerPlugins[0].key, "tool-result-images");
  assert.equal(typeof plugin.providerPlugins[0].transformRequest, "function");
  assert.equal(DEFAULT_MAX_IMAGES, 4);
  assert.ok(Number.isInteger(MAX_IMAGES) && MAX_IMAGES >= 1);
});

test("2. resolveMaxImages enforces strict positive integer validation without NaN", () => {
  assert.equal(resolveMaxImages(undefined), 4);
  assert.equal(resolveMaxImages(null), 4);
  assert.equal(resolveMaxImages(""), 4);
  assert.equal(resolveMaxImages("   "), 4);
  assert.equal(resolveMaxImages("abc"), 4);
  assert.equal(resolveMaxImages("0"), 4);
  assert.equal(resolveMaxImages("00"), 4);
  assert.equal(resolveMaxImages("-5"), 4);
  assert.equal(resolveMaxImages("3.5"), 4);
  assert.equal(resolveMaxImages("NaN"), 4);
  assert.equal(resolveMaxImages("Infinity"), 4);
  assert.equal(resolveMaxImages(Number.NaN), 4);
  assert.equal(resolveMaxImages(0), 4);
  assert.equal(resolveMaxImages(-1), 4);
  assert.equal(resolveMaxImages("1"), 1);
  assert.equal(resolveMaxImages("2"), 2);
  assert.equal(resolveMaxImages("04"), 4);
  assert.equal(resolveMaxImages(6), 6);
});

test("3. CCR_MAX_IMAGES=2 keeps only newest 2 images and replaces older ones with text notes", () => {
  process.env.CCR_MAX_IMAGES = "2";
  const input = buildFixture([[TINY_PNG], [TINY_PNG], [TINY_PNG], [TINY_PNG]]);
  const messages = repairToolImages(input).value.body.messages;
  const parts = messages.flatMap((m) => (Array.isArray(m.content) ? m.content : []));
  const keptImages = parts.filter((p) => p.type === "image_url");
  const removedNotes = parts.filter((p) => p.type === "text" && p.text.includes("at most 2 images"));
  assert.equal(keptImages.length, 2);
  assert.equal(removedNotes.length, 2);
});

test("4. invalid CCR_MAX_IMAGES values ('abc', '0', '-5', '') fall back safely to default 4", () => {
  for (const bad of ["abc", "0", "-5", ""]) {
    process.env.CCR_MAX_IMAGES = bad;
    const input = buildFixture([[TINY_PNG], [TINY_PNG], [TINY_PNG], [TINY_PNG], [TINY_PNG]]);
    const messages = repairToolImages(input).value.body.messages;
    const parts = messages.flatMap((m) => (Array.isArray(m.content) ? m.content : []));
    assert.equal(parts.filter((p) => p.type === "image_url").length, 4, `failed for CCR_MAX_IMAGES=${bad}`);
  }
});

test("5. serialized exact JSON image arrays are recovered without mutating input history", () => {
  delete process.env.CCR_MAX_IMAGES;
  const input = buildFixture([JSON.stringify([TINY_PNG])]);
  const snapshot = JSON.stringify(input.request.body);
  const result = repairToolImages(input);
  assert.equal(result.ok, true);
  assert.equal(JSON.stringify(input.request.body), snapshot);
  assert.equal(result.value.url, input.upstreamRequest.url);
  assert.equal(result.value.headers, input.upstreamRequest.headers);
  assert.equal(result.value.body.tools, input.upstreamRequest.body.tools);
  assert.equal(result.value.body.stream, true);
  assert.equal(result.value.body.messages[1].tool_call_id, "call_0");
  assert.equal(
    result.value.body.messages[2].content[1].image_url.url,
    `data:image/png;base64,${TINY_PNG.source.data}`
  );
  assert.ok(!result.value.body.messages[1].content.includes(TINY_PNG.source.data));
});

test("6. multiple tool images are deferred until all tool results complete before next assistant turn", () => {
  delete process.env.CCR_MAX_IMAGES;
  const input = buildFixture([[TINY_PNG], "ordinary text output", [TINY_PNG, { type: "text", text: " caption " }, TINY_PNG]]);
  const trailing = { role: "assistant", content: "next turn" };
  input.upstreamRequest.body.messages.push(trailing);
  const messages = repairToolImages(input).value.body.messages;
  assert.deepEqual(
    messages.map((m) => m.role),
    ["assistant", "tool", "tool", "tool", "user", "assistant"]
  );
  assert.deepEqual(
    messages.slice(1, 4).map((m) => m.tool_call_id),
    ["call_0", "call_1", "call_2"]
  );
  assert.equal(messages[2].content, "ordinary text output");
  assert.equal(messages[3].content, " caption ");
  assert.equal(messages[4].content.filter((p) => p.type === "image_url").length, 3);
  assert.equal(messages.at(-1), trailing);
});

test("7. mixed text and image order and exact whitespace survive conversion", () => {
  const input = buildFixture([[{ type: "text", text: " before\n" }, TINY_PNG, { type: "text", text: "\nafter " }]]);
  const messages = repairToolImages(input).value.body.messages;
  assert.deepEqual(
    messages[2].content.slice(1).map((p) => p.type),
    ["text", "image_url", "text"]
  );
  assert.equal(messages[2].content[1].text, " before\n");
  assert.equal(messages[2].content[3].text, "\nafter ");
});

test("8. PNG, JPEG, GIF87a/GIF89a, and WebP magic byte signatures are verified accurately", () => {
  const validPayloads = [
    ["image/png", Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0])],
    ["image/jpeg", Buffer.from([255, 216, 255, 224, 0, 16])],
    ["image/gif", Buffer.from("GIF87a-fixture")],
    ["image/gif", Buffer.from("GIF89a-fixture")],
    ["image/webp", Buffer.from("RIFF0000WEBPfixture")]
  ];
  for (const [mediaType, bytes] of validPayloads) {
    const block = { type: "image", source: { type: "base64", media_type: mediaType, data: bytes.toString("base64") } };
    const res = repairToolImages(buildFixture([[block]]));
    assert.ok(res.value.body.messages[2].content[1].image_url.url.startsWith(`data:${mediaType};base64,`));
  }
});

test("9. mismatched magic bytes, truncated buffers, SVGs, URLs, and unknown keys remain untouched", () => {
  const invalidCases = [
    JSON.stringify({ image: TINY_PNG }),
    JSON.stringify([{ type: "text", text: "plain JSON array without images" }]),
    [{ ...TINY_PNG, extraKey: "preserve" }],
    [TINY_PNG, { type: "custom_block", content: "keep" }],
    [{ type: "image", source: { type: "url", url: "http://127.0.0.1/local.png" } }],
    [{ type: "image", source: { ...TINY_PNG.source, data: "/etc/passwd" } }],
    [{ type: "image", source: { ...TINY_PNG.source, data: "not-base64!" } }],
    [{ type: "image", source: { ...TINY_PNG.source, media_type: "image/svg+xml" } }],
    [{ type: "image", source: { ...TINY_PNG.source, media_type: "image/jpeg" } }],
    [{ type: "image", source: { type: "base64", media_type: "image/webp", data: Buffer.from("RIFF").toString("base64") } }],
    [{ type: "image", source: { ...TINY_PNG.source, filename: "extra.png" } }]
  ];
  for (const content of invalidCases) {
    const input = buildFixture([content]);
    assert.equal(repairToolImages(input).value, input.upstreamRequest);
    assert.equal(input.logs.length, 0);
  }
});

test("10. native OpenAI requests and non-OpenAI targets pass through unchanged", () => {
  for (const extra of [{ sourceAdapterKey: "openai_chat_completions" }, { targetProvider: "anthropic" }]) {
    const input = buildFixture([[TINY_PNG]], extra);
    assert.equal(repairToolImages(input).value, input.upstreamRequest);
  }
});

test("11. separate tool-result groups each receive their own multimodal user turn", () => {
  const input = buildFixture([[TINY_PNG], [TINY_PNG]]);
  input.upstreamRequest.body.messages.splice(2, 0, { role: "assistant", content: "intermediate turn" });
  assert.deepEqual(
    repairToolImages(input).value.body.messages.map((m) => m.role),
    ["assistant", "tool", "user", "assistant", "tool", "user"]
  );
});

test("12. duplicate tool_use_id occurrences match in queue order without losing preceding plain outputs", () => {
  const input = buildFixture(["plain first", [TINY_PNG]]);
  input.request.body.messages[0].content[1].tool_use_id = "call_0";
  input.upstreamRequest.body.messages[2].tool_call_id = "call_0";
  const messages = repairToolImages(input).value.body.messages;
  assert.equal(messages[1].content, "plain first");
  assert.equal(messages[2].content, "[Image attached in following user message.]");
  assert.equal(messages[3].content[1].image_url.url, `data:image/png;base64,${TINY_PNG.source.data}`);
});

test("13. structured logs record only event metadata and counts without image base64 or auth headers", () => {
  delete process.env.CCR_MAX_IMAGES;
  const input = buildFixture([[TINY_PNG], [TINY_PNG], [TINY_PNG], [TINY_PNG], [TINY_PNG]]);
  repairToolImages(input);
  assert.equal(input.logs.length, 2);
  assert.deepEqual(input.logs[0][0], {
    event: "tool_result_images_repaired",
    requestId: "req-fixture-1",
    imageCount: 5,
    resultCount: 5
  });
  assert.deepEqual(input.logs[1][0], {
    event: "images_over_server_limit",
    requestId: "req-fixture-1",
    dropped: 1,
    kept: 4
  });
  const serializedLogs = JSON.stringify(input.logs);
  assert.ok(!serializedLogs.includes(TINY_PNG.source.data));
  assert.ok(!serializedLogs.includes("synthetic-test-secret"));
});

test("14. sliding window counts user-attached image_url blocks alongside tool_result images", () => {
  delete process.env.CCR_MAX_IMAGES;
  const input = buildFixture([[TINY_PNG], [TINY_PNG]]);
  const directUserTurn = {
    role: "user",
    content: [
      { type: "text", text: "inspect screenshots" },
      ...Array.from({ length: 4 }, () => ({
        type: "image_url",
        image_url: { url: `data:image/png;base64,${TINY_PNG.source.data}` }
      }))
    ]
  };
  input.upstreamRequest.body.messages.unshift(directUserTurn);
  const messages = repairToolImages(input).value.body.messages;
  const allImages = messages
    .flatMap((m) => (Array.isArray(m.content) ? m.content : []))
    .filter((p) => p.type === "image_url");
  assert.equal(allImages.length, 4);
  assert.equal(messages[0].content.filter((p) => p.type === "image_url").length, 2);
});

test("15. text-only tool requests within limit return exact original upstreamRequest reference", () => {
  const input = buildFixture([["ordinary tool output"]]);
  assert.equal(repairToolImages(input).value, input.upstreamRequest);
});
