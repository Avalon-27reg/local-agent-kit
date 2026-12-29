import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { syntheticImage } from "./synthetic-image.mjs";

const pluginPath = fileURLToPath(new URL("../ccr-image-cap.mjs", import.meta.url));
const tinyImage = {
  type: "image",
  source: {
    type: "base64",
    media_type: "image/png",
    data: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7gAAAABJRU5ErkJggg=="
  }
};

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("18. live CCR v3 ai-gateway integration preserves tool images, mixed text, >300KB PNG, and clean shutdown", { timeout: 30000 }, async (t) => {
  const gatewayEntry = (process.env.CCR_AI_GATEWAY_ENTRY || "").trim();
  if (!gatewayEntry) {
    t.skip("CCR_AI_GATEWAY_ENTRY not set in environment");
    return;
  }
  assert.ok(existsSync(gatewayEntry), `CCR_AI_GATEWAY_ENTRY does not exist: ${gatewayEntry}`);
  assert.ok(existsSync(pluginPath), `Plugin file does not exist: ${pluginPath}`);

  const directory = await mkdtemp(join(tmpdir(), "lak-ccr-live-"));
  const seen = [];
  const upstream = createServer(async (request, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    seen.push(JSON.parse(body));
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        id: "offline-live",
        object: "chat.completion",
        model: "fixture",
        choices: [
          {
            index: 0,
            message: { role: "assistant", content: "offline fixture complete" },
            finish_reason: "stop"
          }
        ],
        usage: { prompt_tokens: 100, completion_tokens: 5, total_tokens: 105 }
      })
    );
  });
  await new Promise((resolve) => upstream.listen(0, "127.0.0.1", resolve));

  const portProbe = createServer();
  await new Promise((resolve) => portProbe.listen(0, "127.0.0.1", resolve));
  const port = portProbe.address().port;
  await new Promise((resolve) => portProbe.close(resolve));

  let child;
  let diagnostics = "";
  try {
    const config = {
      host: "127.0.0.1",
      port,
      defaultTargetProvider: "openai",
      openaiApiKey: "offline-dummy",
      openaiBaseUrl: `http://127.0.0.1:${upstream.address().port}/v1`,
      defaultOpenAIModel: "fixture",
      logging: { enabled: false },
      rawTrace: { enabled: false },
      providers: [
        {
          name: "offline-chat",
          type: "openai_chat_completions",
          apikey: "offline-dummy",
          baseurl: `http://127.0.0.1:${upstream.address().port}/v1`,
          models: ["fixture"]
        }
      ],
      agent: { storage: { dir: join(directory, "agent") } },
      plugins: [{ key: "tool-result-images", enabled: true, modulePath: pluginPath }]
    };
    const configPath = join(directory, "gateway.config.json");
    await writeFile(configPath, JSON.stringify(config), "utf8");

    child = spawn(process.execPath, [gatewayEntry], {
      cwd: directory,
      env: {
        PATH: process.env.PATH,
        HOME: directory,
        XDG_CONFIG_HOME: join(directory, "xdg"),
        GATEWAY_CONFIG_PATH: configPath
      },
      stdio: ["ignore", "pipe", "pipe"]
    });
    child.stdout.on("data", (chunk) => {
      diagnostics += chunk;
    });
    child.stderr.on("data", (chunk) => {
      diagnostics += chunk;
    });

    const endpoint = `http://127.0.0.1:${port}`;
    let healthy = false;
    for (let attempt = 0; attempt < 80; attempt += 1) {
      if (child.exitCode !== null) break;
      try {
        const res = await fetch(`${endpoint}/health`);
        healthy = res.ok;
      } catch {
        healthy = false;
      }
      if (healthy) break;
      await delay(75);
    }
    assert.ok(healthy, `isolated ai-gateway failed to start: ${diagnostics.slice(-2000)}`);

    const original = {
      model: "fixture",
      max_tokens: 1024,
      messages: [
        { role: "user", content: "Inspect the attached synthetic image." },
        {
          role: "assistant",
          content: [
            { type: "tool_use", id: "picture", name: "Read", input: { file_path: "/fixture.png" } },
            { type: "tool_use", id: "plain", name: "Read", input: { file_path: "/fixture.txt" } }
          ]
        },
        {
          role: "user",
          content: [
            { type: "tool_result", tool_use_id: "picture", content: [tinyImage] },
            { type: "tool_result", tool_use_id: "plain", content: "plain result preserved" }
          ]
        }
      ],
      tools: [{ name: "Read", description: "offline fixture", input_schema: { type: "object" } }]
    };

    const snapshot = JSON.stringify(original);
    for (const body of [original, JSON.parse(snapshot)]) {
      const response = await fetch(`${endpoint}/v1/messages`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body)
      });
      assert.equal(response.status, 200, `gateway status: ${await response.text()}`);
      const outbound = seen.at(-1);
      const toolIndex = outbound.messages.findIndex((m) => m.role === "tool");
      assert.equal(outbound.messages[toolIndex].tool_call_id, "picture");
      assert.equal(outbound.messages[toolIndex + 1].tool_call_id, "plain");
      assert.equal(outbound.messages[toolIndex + 1].content, "plain result preserved");
      const visual = outbound.messages[toolIndex + 2];
      assert.equal(visual?.role, "user");
      assert.equal(
        visual.content.find((p) => p.type === "image_url")?.image_url.url,
        `data:image/png;base64,${tinyImage.source.data}`
      );
      assert.ok(
        !outbound.messages
          .filter((m) => typeof m.content === "string")
          .some((m) => m.content.includes(tinyImage.source.data))
      );
    }
    assert.equal(JSON.stringify(original), snapshot);

    const mixed = structuredClone(original);
    mixed.messages[2].content[0].content = [
      { type: "text", text: "before figure" },
      tinyImage,
      { type: "text", text: "after figure" }
    ];
    const mixedResp = await fetch(`${endpoint}/v1/messages`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(mixed)
    });
    assert.equal(mixedResp.status, 200);
    const mixedOut = seen.at(-1);
    assert.ok(
      mixedOut.messages.some(
        (m) => Array.isArray(m.content) && m.content.some((p) => p.type === "image_url")
      )
    );
    assert.ok(JSON.stringify(mixedOut.messages).includes("before figure"));
    assert.ok(JSON.stringify(mixedOut.messages).includes("after figure"));

    const large = structuredClone(original);
    const largeImage = syntheticImage({ width: 256, height: 320, noise: true });
    assert.ok(largeImage.source.data.length > 300000);
    large.messages[2].content[0].content = [largeImage];
    const largeResp = await fetch(`${endpoint}/v1/messages`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(large)
    });
    assert.equal(largeResp.status, 200);
    const largeMessages = seen.at(-1).messages;
    assert.ok(
      largeMessages.some(
        (m) =>
          Array.isArray(m.content) &&
          m.content.some((p) => p.type === "image_url" && p.image_url.url.endsWith(largeImage.source.data))
      )
    );

    const nativeOpenAi = {
      model: "fixture",
      messages: [
        {
          role: "user",
          content: [
            { type: "text", text: "Native OpenAI consumer is unchanged." },
            { type: "image_url", image_url: { url: `data:image/png;base64,${tinyImage.source.data}` } }
          ]
        }
      ]
    };
    const nativeResp = await fetch(`${endpoint}/v1/chat/completions`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(nativeOpenAi)
    });
    assert.equal(nativeResp.status, 200);
    assert.deepEqual(seen.at(-1).messages, nativeOpenAi.messages);
  } finally {
    if (child && child.exitCode === null) {
      const exited = once(child, "exit");
      child.kill("SIGTERM");
      const force = setTimeout(() => child.kill("SIGKILL"), 2500);
      await exited;
      clearTimeout(force);
      await assert.rejects(
        fetch(`http://127.0.0.1:${port}/health`, { signal: AbortSignal.timeout(500) })
      );
    }
    upstream.closeAllConnections();
    await new Promise((resolve) => upstream.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});
