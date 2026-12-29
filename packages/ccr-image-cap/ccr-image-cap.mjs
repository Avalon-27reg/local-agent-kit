/**
 * Native provider plugin for @musistudio/claude-code-router >= 3.0 (@the-next-ai/ai-gateway).
 *
 * Restores base64-encoded images (PNG, JPEG, WebP, GIF verified by magic bytes) from Anthropic
 * `tool_result` blocks into OpenAI multimodal `image_url` user messages, and enforces a sliding
 * window of `CCR_MAX_IMAGES` newest images per request so local vLLM (`--limit-mm-per-prompt`)
 * sessions never fail with HTTP 400 on multi-image conversations.
 *
 * Zero network calls, filesystem writes, credentials, or image payloads are logged.
 */

export const DEFAULT_MAX_IMAGES = 4;

/**
 * Strictly validates `CCR_MAX_IMAGES` as a positive safe integer (`>= 1`),
 * falling back to `DEFAULT_MAX_IMAGES` (`4`) on empty, zero, negative, or non-integer inputs.
 */
export function resolveMaxImages(rawValue = process.env.CCR_MAX_IMAGES) {
  if (typeof rawValue === "number") {
    return Number.isSafeInteger(rawValue) && rawValue >= 1 ? rawValue : DEFAULT_MAX_IMAGES;
  }
  if (typeof rawValue === "string") {
    const trimmed = rawValue.trim();
    if (!/^0*[1-9]\d*$/.test(trimmed)) {
      return DEFAULT_MAX_IMAGES;
    }
    const parsed = Number(trimmed);
    return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : DEFAULT_MAX_IMAGES;
  }
  return DEFAULT_MAX_IMAGES;
}

export const MAX_IMAGES = resolveMaxImages();

function buildDroppedImageNote(limit) {
  return `[Earlier image removed: the model server accepts at most ${limit} images per request. Read the file again if you need it.]`;
}

function capImages(messages, limit) {
  const noteText = buildDroppedImageNote(limit);
  let kept = 0;
  let dropped = 0;
  const out = messages.slice();

  for (let i = out.length - 1; i >= 0; i -= 1) {
    const content = out[i]?.content;
    if (!Array.isArray(content)) continue;
    let copy = null;
    for (let j = content.length - 1; j >= 0; j -= 1) {
      if (content[j]?.type !== "image_url") continue;
      if (kept < limit) {
        kept += 1;
        continue;
      }
      copy ??= content.slice();
      copy[j] = { type: "text", text: noteText };
      dropped += 1;
    }
    if (copy) {
      out[i] = { ...out[i], content: copy };
    }
  }

  return { messages: out, dropped };
}

function hasExactOwnKeys(value, allowedKeys) {
  return (
    Boolean(value) &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.keys(value).every((key) => allowedKeys.includes(key))
  );
}

function verifyImageMagicBytes(mediaType, bytes) {
  switch (mediaType) {
    case "image/png":
      return (
        bytes.length >= 8 &&
        bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))
      );
    case "image/jpeg":
      return bytes.length >= 3 && bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255;
    case "image/webp":
      return (
        bytes.length >= 12 &&
        bytes.toString("ascii", 0, 4) === "RIFF" &&
        bytes.toString("ascii", 8, 12) === "WEBP"
      );
    case "image/gif": {
      if (bytes.length < 6) return false;
      const header = bytes.toString("ascii", 0, 6);
      return header === "GIF87a" || header === "GIF89a";
    }
    default:
      return false;
  }
}

function parseImageBlock(block) {
  if (!hasExactOwnKeys(block, ["type", "source"]) || block.type !== "image") {
    return null;
  }
  const source = block.source;
  if (
    !hasExactOwnKeys(source, ["type", "media_type", "data"]) ||
    source.type !== "base64" ||
    typeof source.media_type !== "string" ||
    typeof source.data !== "string" ||
    source.data.length === 0 ||
    source.data.length % 4 !== 0 ||
    !/^[A-Za-z0-9+/]*={0,2}$/.test(source.data)
  ) {
    return null;
  }

  const bytes = Buffer.from(source.data, "base64");
  if (bytes.toString("base64") !== source.data) {
    return null;
  }
  if (!verifyImageMagicBytes(source.media_type, bytes)) {
    return null;
  }

  return {
    type: "image_url",
    image_url: { url: `data:${source.media_type};base64,${source.data}` }
  };
}

function extractVisualParts(rawContent) {
  let content = rawContent;
  if (typeof content === "string") {
    if (!content.trimStart().startsWith("[")) {
      return null;
    }
    try {
      content = JSON.parse(content);
    } catch {
      return null;
    }
  }
  if (!Array.isArray(content) || content.length === 0) {
    return null;
  }

  const parts = [];
  let images = 0;
  for (const block of content) {
    if (hasExactOwnKeys(block, ["type", "text"]) && block.type === "text" && typeof block.text === "string") {
      parts.push({ type: "text", text: block.text });
      continue;
    }
    const image = parseImageBlock(block);
    if (!image) {
      return null;
    }
    parts.push(image);
    images += 1;
  }
  return images > 0 ? { parts, images } : null;
}

export function repairToolImages(input, options = {}) {
  const upstream = input.upstreamRequest;
  if (
    input.sourceAdapterKey !== "anthropic_messages" ||
    input.targetProvider !== "openai" ||
    !Array.isArray(input.request?.body?.messages) ||
    !Array.isArray(upstream?.body?.messages)
  ) {
    return { ok: true, value: upstream };
  }

  const limit = resolveMaxImages(options?.maxImages ?? process.env.CCR_MAX_IMAGES);
  const resultsById = new Map();

  for (const message of input.request.body.messages) {
    if (message?.role !== "user" || !Array.isArray(message.content)) continue;
    for (const result of message.content) {
      if (result?.type !== "tool_result" || typeof result.tool_use_id !== "string") continue;
      const queue = resultsById.get(result.tool_use_id) || [];
      queue.push(extractVisualParts(result.content));
      resultsById.set(result.tool_use_id, queue);
    }
  }

  const messages = [];
  let pending = [];
  let imageCount = 0;
  let resultCount = 0;

  const flushPending = () => {
    if (pending.length > 0) {
      messages.push({ role: "user", content: pending });
      pending = [];
    }
  };

  for (const message of upstream.body.messages) {
    if (message?.role !== "tool") {
      flushPending();
      messages.push(message);
      continue;
    }
    const visual = resultsById.get(message.tool_call_id)?.shift();
    if (!visual) {
      messages.push(message);
      continue;
    }
    const texts = visual.parts.filter((part) => part.type === "text").map((part) => part.text);
    messages.push({
      ...message,
      content: texts.length > 0 ? texts.join("\n") : "[Image attached in following user message.]"
    });
    pending.push(
      { type: "text", text: `Images from tool result ${message.tool_call_id}:` },
      ...visual.parts
    );
    imageCount += visual.images;
    resultCount += 1;
  }
  flushPending();

  const capped = capImages(imageCount > 0 ? messages : upstream.body.messages, limit);
  if (imageCount === 0 && capped.dropped === 0) {
    return { ok: true, value: upstream };
  }

  if (imageCount > 0) {
    input.request.log?.info?.(
      {
        event: "tool_result_images_repaired",
        requestId: input.request.id,
        imageCount,
        resultCount
      },
      "Tool result images converted to multimodal user content."
    );
  }
  if (capped.dropped > 0) {
    input.request.log?.info?.(
      {
        event: "images_over_server_limit",
        requestId: input.request.id,
        dropped: capped.dropped,
        kept: limit
      },
      "Older images replaced with a text note."
    );
  }

  return {
    ok: true,
    value: {
      ...upstream,
      body: {
        ...upstream.body,
        messages: capped.messages
      }
    }
  };
}

export function createGatewayPlugin(options = {}) {
  return {
    providerPlugins: [
      {
        key: "tool-result-images",
        transformRequest: (input) => repairToolImages(input, options)
      }
    ]
  };
}
