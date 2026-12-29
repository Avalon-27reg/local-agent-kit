import assert from "node:assert/strict";
import { createServer } from "node:http";
import { test } from "node:test";
import { createGatewayPlugin } from "../ccr-image-cap.mjs";
import { syntheticImage } from "./synthetic-image.mjs";

/**
 * Simulates the Anthropic -> OpenAI naive adapter conversion performed by CCR v3 ai-gateway
 * (where tool_result arrays get JSON-stringified into `role: "tool"` content before provider plugins run),
 * then executes the real `createGatewayPlugin()` hook and posts to an actual loopback HTTP upstream.
 */
function buildNaiveOpenAiUpstreamBody(anthropicBody) {
  const outMessages = [];
  for (const msg of anthropicBody.messages || []) {
    if (msg.role === "assistant" && Array.isArray(msg.content)) {
      const toolCalls = msg.content
        .filter((b) => b.type === "tool_use")
        .map((b) => ({
          id: b.id,
          type: "function",
          function: { name: b.name, arguments: JSON.stringify(b.input || {}) }
        }));
      outMessages.push({ role: "assistant", tool_calls: toolCalls });
    } else if (msg.role === "user" && Array.isArray(msg.content) && msg.content.some((b) => b.type === "tool_result")) {
      for (const block of msg.content) {
        if (block.type === "tool_result") {
          outMessages.push({
            role: "tool",
            tool_call_id: block.tool_use_id,
            content: typeof block.content === "string" ? block.content : JSON.stringify(block.content)
          });
        }
      }
    } else {
      outMessages.push(msg);
    }
  }
  return {
    model: anthropicBody.model,
    messages: outMessages
  };
}

test("16. loopback HTTP pipeline forwards >300,000 byte base64 PNG as multimodal image_url without leaking into tool text", async () => {
  const largePng = syntheticImage({ width: 256, height: 320, noise: true });
  assert.ok(
    largePng.source.data.length > 300000,
    `Expected >300,000 bytes of base64, got ${largePng.source.data.length}`
  );

  const seenUpstreams = [];
  const upstream = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    seenUpstreams.push(body);
    res.writeHead(200, { "content-type": "application/json" });
    res.end(
      JSON.stringify({
        id: "chatcmpl-loopback-1",
        object: "chat.completion",
        model: body.model,
        choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }]
      })
    );
  });

  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));
  const plugin = createGatewayPlugin().providerPlugins[0];

  const gatewaySim = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const anthropicBody = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    const upstreamReq = {
      url: `http://127.0.0.1:${upstream.address().port}/v1/chat/completions`,
      headers: { "content-type": "application/json" },
      body: buildNaiveOpenAiUpstreamBody(anthropicBody)
    };
    const transformed = plugin.transformRequest({
      sourceAdapterKey: "anthropic_messages",
      targetProvider: "openai",
      request: { id: "loopback-large-1", body: anthropicBody },
      upstreamRequest: upstreamReq
    });
    assert.equal(transformed.ok, true);

    const upResp = await fetch(transformed.value.url, {
      method: "POST",
      headers: transformed.value.headers,
      body: JSON.stringify(transformed.value.body)
    });
    const upJson = await upResp.json();
    res.writeHead(upResp.status, { "content-type": "application/json" });
    res.end(JSON.stringify(upJson));
  });

  await new Promise((resolve) => gatewaySim.listen(0, "127.0.0.1", resolve));

  try {
    const payload = {
      model: "qwen-vision-local",
      messages: [
        { role: "user", content: "Check the screenshot." },
        {
          role: "assistant",
          content: [{ type: "tool_use", id: "tool_big_png", name: "Read", input: { file_path: "/diagram.png" } }]
        },
        {
          role: "user",
          content: [{ type: "tool_result", tool_use_id: "tool_big_png", content: [largePng] }]
        }
      ]
    };

    const resp = await fetch(`http://127.0.0.1:${gatewaySim.address().port}/v1/messages`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload)
    });
    assert.equal(resp.status, 200);
    assert.equal(seenUpstreams.length, 1);

    const outbound = seenUpstreams[0];
    const toolTurn = outbound.messages.find((m) => m.role === "tool");
    assert.ok(toolTurn);
    assert.equal(toolTurn.content.includes(largePng.source.data), false, "Raw base64 must not remain in tool text");

    const imageTurn = outbound.messages.find(
      (m) => m.role === "user" && Array.isArray(m.content) && m.content.some((p) => p.type === "image_url")
    );
    assert.ok(imageTurn, "Expected multimodal user turn with image_url");
    const imgPart = imageTurn.content.find((p) => p.type === "image_url");
    assert.equal(imgPart.image_url.url, `data:image/png;base64,${largePng.source.data}`);
  } finally {
    gatewaySim.closeAllConnections();
    upstream.closeAllConnections();
    await new Promise((resolve) => gatewaySim.close(resolve));
    await new Promise((resolve) => upstream.close(resolve));
  }
});

test("17. loopback HTTP pipeline enforces sliding window cap across multi-turn conversation replay", async () => {
  const smallImg = syntheticImage({ width: 16, height: 16 });
  const seenUpstreams = [];
  const upstream = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    seenUpstreams.push(JSON.parse(Buffer.concat(chunks).toString("utf8")));
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ id: "ok", choices: [] }));
  });
  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));
  const plugin = createGatewayPlugin({ maxImages: 3 }).providerPlugins[0];

  try {
    const anthropicBody = {
      model: "qwen-vision-local",
      messages: [
        {
          role: "assistant",
          content: [0, 1, 2, 3, 4].map((i) => ({ type: "tool_use", id: `c_${i}`, name: "Read", input: {} }))
        },
        {
          role: "user",
          content: [0, 1, 2, 3, 4].map((i) => ({
            type: "tool_result",
            tool_use_id: `c_${i}`,
            content: [{ type: "text", text: `img-${i}` }, smallImg]
          }))
        }
      ]
    };

    const transformed = plugin.transformRequest({
      sourceAdapterKey: "anthropic_messages",
      targetProvider: "openai",
      request: { id: "loopback-cap-2", body: anthropicBody },
      upstreamRequest: {
        url: `http://127.0.0.1:${upstream.address().port}/v1/chat/completions`,
        headers: { "content-type": "application/json" },
        body: buildNaiveOpenAiUpstreamBody(anthropicBody)
      }
    });

    const resp = await fetch(transformed.value.url, {
      method: "POST",
      headers: transformed.value.headers,
      body: JSON.stringify(transformed.value.body)
    });
    assert.equal(resp.status, 200);
    const parts = seenUpstreams[0].messages.flatMap((m) => (Array.isArray(m.content) ? m.content : []));
    assert.equal(parts.filter((p) => p.type === "image_url").length, 3);
    assert.equal(
      parts.filter((p) => p.type === "text" && p.text.includes("accepts at most 3 images")).length,
      2
    );
  } finally {
    upstream.closeAllConnections();
    await new Promise((resolve) => upstream.close(resolve));
  }
});
