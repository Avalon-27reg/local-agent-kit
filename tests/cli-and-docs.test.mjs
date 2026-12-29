import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { after, before, test } from "node:test";
import { CLI_BIN, REPO_ROOT, buildIsolatedEnv, createTempWorkspace } from "./helpers.mjs";

let ws;

before(() => {
  ws = createTempWorkspace("lak-cli-docs-");
});

after(() => {
  ws?.cleanup();
});

function runCli(args, envExtra = {}) {
  return spawnSync(process.execPath, ["--", CLI_BIN, ...args], {
    cwd: ws.cwd,
    encoding: "utf8",
    env: buildIsolatedEnv(ws, envExtra)
  });
}

test("CLI enforces POSIX/WSL2, Node >= 20, Python >= 3.10, and exit 2 on unknown subcommands/flags without stack traces", () => {
  const helpRes = runCli(["--help"]);
  assert.equal(helpRes.status, 0, helpRes.stderr);
  assert.match(helpRes.stdout, /local-agent-kit/);

  const winRes = runCli(["doctor"], { LOCAL_AGENT_KIT_TEST_PLATFORM: "win32" });
  assert.equal(winRes.status, 2);
  assert.match(winRes.stderr, /WSL2/);
  assert.doesNotMatch(winRes.stderr, /^\s*at\s+/m);

  const oldNodeRes = runCli(["doctor"], { LOCAL_AGENT_KIT_TEST_NODE_VERSION: "18.19.0" });
  assert.equal(oldNodeRes.status, 2);
  assert.match(oldNodeRes.stderr, /Node\.js >= 20/i);
  assert.doesNotMatch(oldNodeRes.stderr, /^\s*at\s+/m);

  const oldPyRes = runCli(["doctor"], { LOCAL_AGENT_KIT_TEST_PYTHON_VERSION: "3.9.18" });
  assert.equal(oldPyRes.status, 2);
  assert.match(oldPyRes.stderr, /Python >= 3\.10/i);
  assert.doesNotMatch(oldPyRes.stderr, /^\s*at\s+/m);

  const unknownCmd = runCli(["nonexistent-subcommand"]);
  assert.equal(unknownCmd.status, 2);
  assert.doesNotMatch(unknownCmd.stderr, /^\s*at\s+/m);

  const badTransport = runCli(["telegram-bridge", "--transport", "invalid-mode"]);
  assert.equal(badTransport.status, 2);
  assert.doesNotMatch(badTransport.stderr, /^\s*at\s+/m);
});

test("doctor validates 0600 permissions on --env-file without ever reading or printing env values", () => {
  const docOk = runCli(["doctor"]);
  assert.equal(docOk.status, 0, docOk.stderr);

  const envFile = path.join(ws.root, "sample-check.env");
  const canary = "CANARY_SECRET_NEVER_READ_994411";
  fs.writeFileSync(envFile, `TELEGRAM_BOT_TOKEN=${canary}\n`, { encoding: "utf8", mode: 0o644 });
  fs.chmodSync(envFile, 0o644);

  const badPerm = runCli(["doctor", "--env-file", envFile]);
  assert.equal(badPerm.status, 1);
  assert.match(badPerm.stderr + badPerm.stdout, /0600|chmod 600/);
  assert.equal((badPerm.stdout + badPerm.stderr).includes(canary), false);

  fs.chmodSync(envFile, 0o600);
  const goodPerm = runCli(["doctor", "--env-file", envFile]);
  assert.equal(goodPerm.status, 0, goodPerm.stderr);
  assert.equal((goodPerm.stdout + goodPerm.stderr).includes(canary), false);
});

test("print-ccr-config emits valid CCR v3 JSON snippet and install-systemd renders hardened units with RestartPreventExitStatus=78", () => {
  const ccrRes = runCli(["print-ccr-config"]);
  assert.equal(ccrRes.status, 0, ccrRes.stderr);
  const parsed = JSON.parse(ccrRes.stdout);
  assert.equal(parsed.coreGatewayPlugin.key, "tool-result-images");
  assert.equal(parsed.coreGatewayPlugin.enabled, true);
  assert.ok(parsed.coreGatewayPlugin.modulePath.endsWith("ccr-image-cap.mjs"));
  assert.ok(fs.existsSync(parsed.coreGatewayPlugin.modulePath));

  const dryRes = runCli(["install-systemd", "--dry-run"]);
  assert.equal(dryRes.status, 0, dryRes.stderr);
  assert.match(dryRes.stdout, /Restart=on-failure/);
  assert.match(dryRes.stdout, /RestartPreventExitStatus=78/);

  const unitOutDir = path.join(ws.root, "systemd-user");
  const installRes = spawnSync(
    CLI_BIN,
    ["install-systemd", "--target-dir", unitOutDir, "--env-file", "/etc/local-agent-kit/bridge.env"],
    {
      cwd: ws.cwd,
      encoding: "utf8",
      env: buildIsolatedEnv(ws)
    }
  );
  assert.equal(installRes.status, 0, installRes.stderr);
  for (const unitName of ["vllm-bridge.service", "telegram-agent-bridge.service"]) {
    const unitContent = fs.readFileSync(path.join(unitOutDir, unitName), "utf8");
    assert.match(unitContent, /Restart=on-failure/);
    assert.match(unitContent, /RestartPreventExitStatus=78/);
    assert.match(unitContent, /EnvironmentFile=\/etc\/local-agent-kit\/bridge\.env/);

    const templateRaw = fs.readFileSync(path.join(REPO_ROOT, "systemd", unitName), "utf8");
    assert.match(templateRaw, /Restart=on-failure/);
    assert.match(templateRaw, /RestartPreventExitStatus=78/);
  }
});

test("vllm-bridge and telegram-bridge subcommands propagate exit 78 on fail-closed configuration errors", () => {
  const vllmFail = runCli(["vllm-bridge"], { VLLM_BRIDGE_HOST: "0.0.0.0" });
  assert.equal(vllmFail.status, 78);

  const tgFail = runCli(["telegram-bridge", "--transport", "standalone", "--once"], {
    OWNER_TELEGRAM_ID: "",
    TELEGRAM_BOT_TOKEN: ""
  });
  assert.equal(tgFail.status, 78);
});

test(".env.example, workspaces.example.json, and docs/{en,ru} maintain passthrough defaults and 100% structural parity", () => {
  const envExample = fs.readFileSync(path.join(REPO_ROOT, ".env.example"), "utf8");
  assert.match(envExample, /^VLLM_ENABLE_THINKING=passthrough$/m);
  assert.match(envExample, /^VLLM_MIN_OUTPUT_TOKENS=0$/m);
  assert.match(envExample, /^VLLM_MAX_OUTPUT_TOKENS=0$/m);
  assert.match(envExample, /^VLLM_DEFAULT_SAMPLING_JSON=""$/m);
  assert.match(envExample, /Qwen3-Coder/);
  assert.match(envExample, /^AGENT_DEFAULT_MODE=plan$/m);
  assert.match(envExample, /^AGENT_ALLOW_WRITE=0$/m);

  const wsExample = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, "workspaces.example.json"), "utf8"));
  assert.equal(typeof wsExample.default, "string");
  assert.equal(typeof wsExample.workspaces, "object");

  const docNames = ["vllm-bridge.md", "ccr-image-cap.md", "telegram-agent-bridge.md", "security.md"];
  for (const docName of docNames) {
    const enPath = path.join(REPO_ROOT, "docs", "en", docName);
    const ruPath = path.join(REPO_ROOT, "docs", "ru", docName);
    assert.ok(fs.existsSync(enPath), `Missing docs/en/${docName}`);
    assert.ok(fs.existsSync(ruPath), `Missing docs/ru/${docName}`);

    const enText = fs.readFileSync(enPath, "utf8");
    const ruText = fs.readFileSync(ruPath, "utf8");

    assert.doesNotMatch(enText, /[\u0400-\u04FF]/, `docs/en/${docName} must contain 0 Cyrillic`);
    assert.equal(ruText.includes("\u2014"), false, `docs/ru/${docName} must contain 0 U+2014 em-dashes`);

    const enH2 = (enText.match(/^##\s+/gm) || []).length;
    const ruH2 = (ruText.match(/^##\s+/gm) || []).length;
    const enFence = (enText.match(/^```/gm) || []).length;
    const ruFence = (ruText.match(/^```/gm) || []).length;
    const enTable = (enText.match(/^\s*\|.*\|\s*$/gm) || []).length;
    const ruTable = (ruText.match(/^\s*\|.*\|\s*$/gm) || []).length;

    assert.ok(enH2 >= 3, `Expected >= 3 H2 sections in docs/en/${docName}`);
    assert.equal(ruH2, enH2, `H2 mismatch between docs/en/${docName} (${enH2}) and docs/ru/${docName} (${ruH2})`);
    assert.equal(ruFence, enFence, `Code fence mismatch in ${docName}`);
    assert.equal(ruTable, enTable, `Table row mismatch in ${docName}`);
  }
});
