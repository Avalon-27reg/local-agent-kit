import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(__dirname, "..");
export const CLI_BIN = path.join(REPO_ROOT, "bin", "local-agent-kit.mjs");

export function createTempWorkspace(prefix = "lak-test-") {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  const home = path.join(root, "home");
  const xdg = path.join(root, "xdg-config");
  const state = path.join(root, "xdg-state");
  const runtime = path.join(root, "xdg-runtime");
  const cwd = path.join(root, "cwd");
  for (const dir of [home, xdg, state, cwd]) {
    fs.mkdirSync(dir, { recursive: true });
  }
  fs.mkdirSync(runtime, { recursive: true, mode: 0o700 });
  fs.chmodSync(runtime, 0o700);
  return {
    root,
    home,
    xdg,
    state,
    runtime,
    cwd,
    cleanup() {
      fs.rmSync(root, { recursive: true, force: true });
    }
  };
}

export function buildIsolatedEnv(ws, extra = {}) {
  const env = {
    PATH: process.env.PATH || "/usr/bin:/bin",
    HOME: ws.home,
    XDG_CONFIG_HOME: ws.xdg,
    XDG_STATE_HOME: ws.state,
    XDG_RUNTIME_DIR: ws.runtime,
    PYTHONDONTWRITEBYTECODE: "1",
    LANG: "C.UTF-8"
  };
  if (process.env.CCR_AI_GATEWAY_ENTRY) {
    env.CCR_AI_GATEWAY_ENTRY = process.env.CCR_AI_GATEWAY_ENTRY;
  }
  return { ...env, ...extra };
}
