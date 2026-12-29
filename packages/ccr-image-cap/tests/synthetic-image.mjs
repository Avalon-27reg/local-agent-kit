import { deflateSync } from "node:zlib";

function crc32(bytes) {
  let crc = 0xffffffff;
  for (const byte of bytes) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, bytes) {
  const name = Buffer.from(type, "ascii");
  const length = Buffer.alloc(4);
  length.writeUInt32BE(bytes.length);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([name, bytes])));
  return Buffer.concat([length, name, bytes, crc]);
}

/**
 * Generates a deterministic valid base64 PNG image block in Anthropic tool_result format.
 * Set `noise: true` with `width: 256, height: 320` to produce a >300,000 byte base64 payload.
 */
export function syntheticImage({ width = 64, height = 64, noise = false } = {}) {
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header[8] = 8;
  header[9] = 2;

  const pixels = Buffer.alloc((width * 3 + 1) * height);
  let seed = 7331;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const inside = x >= width / 4 && x < (width * 3) / 4 && y >= height / 4 && y < (height * 3) / 4;
      for (let channel = 0; channel < 3; channel += 1) {
        seed ^= seed << 13;
        seed ^= seed >>> 17;
        seed ^= seed << 5;
        const offset = y * (width * 3 + 1) + 1 + x * 3 + channel;
        if (noise) {
          pixels[offset] = seed & 255;
        } else {
          pixels[offset] = inside && channel > 0 ? 0 : 255;
        }
      }
    }
  }

  const pngBytes = Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk("IHDR", header),
    pngChunk("IDAT", deflateSync(pixels)),
    pngChunk("IEND", Buffer.alloc(0))
  ]);

  return {
    type: "image",
    source: {
      type: "base64",
      media_type: "image/png",
      data: pngBytes.toString("base64")
    }
  };
}
