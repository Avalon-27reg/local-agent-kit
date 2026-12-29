import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { after, before, test } from "node:test";
import { REPO_ROOT, buildIsolatedEnv, createTempWorkspace } from "./helpers.mjs";

let ws;

before(() => {
  ws = createTempWorkspace("lak-tarball-");
});

after(() => {
  ws?.cleanup();
});

function findPycacheDirs(dir) {
  const found = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const abs = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "__pycache__") {
        found.push(abs);
      } else {
        found.push(...findPycacheDirs(abs));
      }
    }
  }
  return found;
}

test("npm pack tarball enforces strict files whitelist and runs selftest (>= 50 tests) from an empty directory outside git", () => {
  const packDir = path.join(ws.root, "pack");
  const unpackDir = path.join(ws.root, "unpacked");
  const emptyUserCwd = path.join(ws.root, "empty-user-cwd");
  fs.mkdirSync(packDir, { recursive: true });
  fs.mkdirSync(unpackDir, { recursive: true });
  fs.mkdirSync(emptyUserCwd, { recursive: true });

  const packRes = spawnSync("npm", ["pack", "--pack-destination", packDir], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    env: buildIsolatedEnv(ws)
  });
  assert.equal(packRes.status, 0, `npm pack failed: ${packRes.stderr}`);
  const tgzName = packRes.stdout.trim().split("\n").pop().trim();
  const tgzPath = path.join(packDir, tgzName);
  assert.ok(fs.existsSync(tgzPath), `Tarball not found: ${tgzPath}`);

  const listRes = spawnSync("tar", ["-tzf", tgzPath], { encoding: "utf8" });
  assert.equal(listRes.status, 0);
  const entries = listRes.stdout.trim().split("\n");

  for (const required of [
    "package/package.json",
    "package/LICENSE",
    "package/CREDITS.md",
    "package/.env.example",
    "package/workspaces.example.json",
    "package/README.md",
    "package/README.ru.md",
    "package/README.zh-CN.md",
    "package/README.es.md",
    "package/bin/local-agent-kit.mjs",
    "package/packages/vllm-bridge/vllm_bridge.py",
    "package/packages/vllm-bridge/tests/test_vllm_bridge.py",
    "package/packages/ccr-image-cap/ccr-image-cap.mjs",
    "package/packages/ccr-image-cap/tests/plugin.test.mjs",
    "package/packages/ccr-image-cap/tests/gateway-loopback.test.mjs",
    "package/packages/ccr-image-cap/tests/gateway-live.test.mjs",
    "package/packages/ccr-image-cap/tests/synthetic-image.mjs",
    "package/packages/telegram-agent-bridge/__init__.py",
    "package/packages/telegram-agent-bridge/poller.py",
    "package/packages/telegram-agent-bridge/bridge.py",
    "package/packages/telegram-agent-bridge/runner.py",
    "package/packages/telegram-agent-bridge/stt.py",
    "package/packages/telegram-agent-bridge/hermes_plugin.py",
    "package/packages/telegram-agent-bridge/plugin.yaml",
    "package/packages/telegram-agent-bridge/tests/test_telegram_bridge.py",
    "package/systemd/vllm-bridge.service",
    "package/systemd/telegram-agent-bridge.service",
    "package/docs/en/vllm-bridge.md",
    "package/docs/en/ccr-image-cap.md",
    "package/docs/en/telegram-agent-bridge.md",
    "package/docs/en/security.md",
    "package/docs/ru/vllm-bridge.md",
    "package/docs/ru/ccr-image-cap.md",
    "package/docs/ru/telegram-agent-bridge.md",
    "package/docs/ru/security.md"
  ]) {
    assert.ok(entries.includes(required), `Missing required tarball entry: ${required}`);
  }

  for (const forbiddenPrefix of [
    "package/.oss-policy.json",
    "package/.githooks/",
    "package/scripts/",
    "package/tests/",
    "package/CLAUDE.md",
    "package/AGENTS.md"
  ]) {
    assert.equal(
      entries.some((e) => e === forbiddenPrefix || e.startsWith(forbiddenPrefix)),
      false,
      `Forbidden entry leaked into npm tarball: ${forbiddenPrefix}`
    );
  }

  const untarRes = spawnSync("tar", ["-xzf", tgzPath, "-C", unpackDir], { encoding: "utf8" });
  assert.equal(untarRes.status, 0);

  const pkgRoot = path.join(unpackDir, "package");
  assert.equal(fs.existsSync(path.join(pkgRoot, ".git")), false);
  assert.equal(fs.existsSync(path.join(pkgRoot, "node_modules")), false);

  const isolatedEnv = buildIsolatedEnv(ws);
  delete isolatedEnv.CCR_AI_GATEWAY_ENTRY;

  const unpackedBin = path.join(pkgRoot, "bin", "local-agent-kit.mjs");
  const drySystemdRes = spawnSync(
    process.execPath,
    [unpackedBin, "install-systemd", "--dry-run", "--env-path", "/tmp/nonexistent-future.env"],
    {
      cwd: emptyUserCwd,
      encoding: "utf8",
      env: isolatedEnv
    }
  );
  assert.equal(drySystemdRes.status, 0, `Unpacked install-systemd --env-path failed: ${drySystemdRes.stderr}`);
  assert.match(drySystemdRes.stdout, /^EnvironmentFile=\/tmp\/nonexistent-future\.env$/m);

  const pluginYamlPath = path.join(pkgRoot, "packages", "telegram-agent-bridge", "plugin.yaml");
  assert.ok(fs.existsSync(pluginYamlPath), "Missing unpacked plugin.yaml for hermes-agent discovery");
  const pluginYamlRaw = fs.readFileSync(pluginYamlPath, "utf8");
  assert.match(pluginYamlRaw, /^name:\s*telegram-agent-bridge\s*$/m);
  assert.match(pluginYamlRaw, /^version:\s*1\.0\.0\s*$/m);

  const missingDoctorRes = spawnSync(
    process.execPath,
    [unpackedBin, "doctor", "--env-path", "/tmp/nonexistent.env"],
    {
      cwd: emptyUserCwd,
      encoding: "utf8",
      env: isolatedEnv
    }
  );
  assert.equal(missingDoctorRes.status, 1, `Expected exit 1 for missing --env-path, got ${missingDoctorRes.status}: ${missingDoctorRes.stderr}`);
  assert.match(missingDoctorRes.stderr, /does not exist/);

  const selftestRes = spawnSync(
    process.execPath,
    [unpackedBin, "selftest"],
    {
      cwd: emptyUserCwd,
      encoding: "utf8",
      env: isolatedEnv
    }
  );
  assert.equal(
    selftestRes.status,
    0,
    `Unpacked selftest outside git failed:\nSTDOUT:\n${selftestRes.stdout}\nSTDERR:\n${selftestRes.stderr}`
  );
  assert.match(selftestRes.stdout, /selftest: PASS/);
  assert.deepEqual(findPycacheDirs(pkgRoot), [], "Installed package tree must remain read-only without __pycache__");
});
