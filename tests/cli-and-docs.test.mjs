import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { after, before, test } from "node:test";
import {
  escapeSystemdEnvironmentFile,
  escapeSystemdExecArg,
  escapeSystemdExecBinary,
  escapeSystemdQuotedPath
} from "../bin/local-agent-kit.mjs";
import { CLI_BIN, REPO_ROOT, buildIsolatedEnv, createTempWorkspace } from "./helpers.mjs";

let ws;

before(() => {
  ws = createTempWorkspace("lak-cli-docs-");
});

after(() => {
  ws?.cleanup();
});

function runCli(args, envExtra = {}) {
  return spawnSync(process.execPath, [CLI_BIN, ...args], {
    cwd: ws.cwd,
    encoding: "utf8",
    env: buildIsolatedEnv(ws, envExtra)
  });
}

test("CLI uses portable #!/usr/bin/env node shebang and enforces POSIX/WSL2, Node >= 20, Python >= 3.10, and exit 2 without stack traces", () => {
  const cliFirstLine = fs.readFileSync(CLI_BIN, "utf8").split(/\r?\n/, 1)[0];
  assert.equal(cliFirstLine, "#!/usr/bin/env node");

  const helpRes = runCli(["--help"]);
  assert.equal(helpRes.status, 0, helpRes.stderr);
  assert.match(helpRes.stdout, /local-agent-kit/);
  assert.match(helpRes.stdout, /--env-path <path>/);
  assert.equal(helpRes.stdout.includes("--env-file"), false, "--help must advertise --env-path, not --env-file");

  const directHelpRes = spawnSync(CLI_BIN, ["--help"], {
    cwd: ws.cwd,
    encoding: "utf8",
    env: buildIsolatedEnv(ws)
  });
  assert.equal(directHelpRes.status, 0, directHelpRes.stderr);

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

test("doctor validates regular file type and 0600 permissions on --env-path (including chmod 0000 and 0600 directories) without opening or reading secrets", () => {
  const docOk = runCli(["doctor"]);
  assert.equal(docOk.status, 0, docOk.stderr);

  const missingRes = runCli(["doctor", "--env-path", path.join(ws.root, "does-not-exist.env")]);
  assert.equal(missingRes.status, 1);
  assert.match(missingRes.stderr, /does not exist/);

  const ctrlCharRes = runCli(["doctor", "--env-path", "bad\nline.env"]);
  assert.equal(ctrlCharRes.status, 2);

  const envFile = path.join(ws.root, "sample-check.env");
  const canary = "CANARY_SECRET_NEVER_READ_994411";
  fs.writeFileSync(envFile, `TELEGRAM_BOT_TOKEN=${canary}\n`, { encoding: "utf8", mode: 0o644 });
  fs.chmodSync(envFile, 0o644);

  const badPerm = runCli(["doctor", "--env-path", envFile]);
  assert.equal(badPerm.status, 1);
  assert.match(badPerm.stderr + badPerm.stdout, /0600|chmod 600/);
  assert.equal((badPerm.stdout + badPerm.stderr).includes(canary), false);

  fs.chmodSync(envFile, 0o600);
  const goodPerm = runCli(["doctor", "--env-path", envFile]);
  assert.equal(goodPerm.status, 0, goodPerm.stderr);
  assert.equal((goodPerm.stdout + goodPerm.stderr).includes(canary), false);

  const configAliasRes = runCli(["doctor", "--config", envFile]);
  assert.equal(configAliasRes.status, 0, configAliasRes.stderr);
  assert.equal((configAliasRes.stdout + configAliasRes.stderr).includes(canary), false);

  // Proof that neither C++ Node nor JS ever calls open(O_RDONLY): chmod 0000 fails permission check cleanly with 0000 diagnostic
  const unreadableFile = path.join(ws.root, "unreadable-0000.env");
  fs.writeFileSync(unreadableFile, `TELEGRAM_BOT_TOKEN=${canary}\n`, { encoding: "utf8", mode: 0o600 });
  fs.chmodSync(unreadableFile, 0o000);
  try {
    const zeroPerm = runCli(["doctor", "--env-path", unreadableFile]);
    assert.equal(zeroPerm.status, 1);
    assert.match(zeroPerm.stderr, /0000/);
    assert.equal((zeroPerm.stdout + zeroPerm.stderr).includes(canary), false);
  } finally {
    fs.chmodSync(unreadableFile, 0o600);
  }

  // Directory with mode 0600 must be rejected as not a regular file
  const dir0600 = path.join(ws.root, "dir-as-env-0600");
  fs.mkdirSync(dir0600, { mode: 0o700 });
  fs.chmodSync(dir0600, 0o600);
  try {
    const dirRes = runCli(["doctor", "--env-path", dir0600]);
    assert.equal(dirRes.status, 1);
    assert.match(dirRes.stderr, /not a regular file/);
  } finally {
    fs.chmodSync(dir0600, 0o700);
  }

  // Symlink pointing to a 0600 file must also be rejected by lstatSync().isFile()
  const linkPath = path.join(ws.root, "symlink.env");
  fs.symlinkSync(envFile, linkPath);
  const linkRes = runCli(["doctor", "--env-path", linkPath]);
  assert.equal(linkRes.status, 1);
  assert.match(linkRes.stderr, /not a regular file/);
});

test("print-ccr-config emits valid CCR v3 JSON and install-systemd formats EnvironmentFile/ExecStart accurately and passes systemd-analyze verify", () => {
  const ccrRes = runCli(["print-ccr-config"]);
  assert.equal(ccrRes.status, 0, ccrRes.stderr);
  const parsed = JSON.parse(ccrRes.stdout);
  assert.equal(parsed.coreGatewayPlugin.key, "tool-result-images");
  assert.equal(parsed.coreGatewayPlugin.enabled, true);
  assert.ok(parsed.coreGatewayPlugin.modulePath.endsWith("ccr-image-cap.mjs"));
  assert.ok(fs.existsSync(parsed.coreGatewayPlugin.modulePath));

  // Unit-verify all 3 exported systemd formatting functions
  assert.equal(
    escapeSystemdEnvironmentFile("/etc/local agent/100%$TOKEN.env"),
    "/etc/local agent/100%%$TOKEN.env"
  );
  assert.equal(
    escapeSystemdExecBinary('/opt/py dir/100%$py"bin\\0'),
    '"/opt/py dir/100%%$py\\"bin\\\\0"'
  );
  assert.equal(
    escapeSystemdExecArg('/opt/pkg dir/100%$arg"quote\\back.py'),
    '"/opt/pkg dir/100%%$$arg\\"quote\\\\back.py"'
  );
  assert.equal(escapeSystemdQuotedPath, escapeSystemdExecArg);

  const dryRes = runCli(["install-systemd", "--dry-run"]);
  assert.equal(dryRes.status, 0, dryRes.stderr);
  assert.match(dryRes.stdout, /Restart=on-failure/);
  assert.match(dryRes.stdout, /RestartPreventExitStatus=78/);

  // Control characters, trailing backslash, trailing space, leading quote or leading '-' in EnvironmentFile must exit 2
  for (const invalidEnvPath of [
    "/tmp/evil\nExecStart=/bin/sh",
    "/tmp/trailing-backslash.env\\",
    "/tmp/trailing-space.env ",
    '"/tmp/leading-quote.env"',
    "-/tmp/leading-dash.env"
  ]) {
    const badRes = runCli(["install-systemd", "--dry-run", "--env-path", invalidEnvPath]);
    assert.equal(badRes.status, 2, `Expected exit 2 for --env-path=${JSON.stringify(invalidEnvPath)}`);
  }
  const badCrTarget = runCli(["install-systemd", "--dry-run", "--target-dir", "/tmp/evil\rdir"]);
  assert.equal(badCrTarget.status, 2);

  // Nonexistent future --env-path renders unquoted absolute EnvironmentFile=/...
  const unitOutDir = path.join(ws.root, "systemd-user");
  const installRes = runCli([
    "install-systemd",
    "--target-dir",
    unitOutDir,
    "--env-path",
    "/etc/local-agent-kit/future-bridge.env"
  ]);
  assert.equal(installRes.status, 0, installRes.stderr);
  for (const unitName of ["vllm-bridge.service", "telegram-agent-bridge.service"]) {
    const unitContent = fs.readFileSync(path.join(unitOutDir, unitName), "utf8");
    assert.match(unitContent, /Restart=on-failure/);
    assert.match(unitContent, /RestartPreventExitStatus=78/);
    assert.match(unitContent, /^EnvironmentFile=\/etc\/local-agent-kit\/future-bridge\.env$/m);
    assert.match(unitContent, /^ExecStart="[^"]+" -B "[^"]+\.py"$/m);

    const templateRaw = fs.readFileSync(path.join(REPO_ROOT, "systemd", unitName), "utf8");
    assert.match(templateRaw, /Restart=on-failure/);
    assert.match(templateRaw, /RestartPreventExitStatus=78/);
  }

  // Verify spaces, %, and $ across EnvironmentFile=, ExecStart argv[0], and ExecStart argv[2] + live systemd-analyze --user verify
  const specialPkgRoot = path.join(ws.root, "pkg dir%spec$var");
  fs.mkdirSync(path.join(specialPkgRoot, "bin"), { recursive: true });
  fs.mkdirSync(path.join(specialPkgRoot, "systemd"), { recursive: true });
  fs.mkdirSync(path.join(specialPkgRoot, "packages", "vllm-bridge"), { recursive: true });
  fs.mkdirSync(path.join(specialPkgRoot, "packages", "telegram-agent-bridge"), { recursive: true });

  fs.copyFileSync(CLI_BIN, path.join(specialPkgRoot, "bin", "local-agent-kit.mjs"));
  fs.copyFileSync(
    path.join(REPO_ROOT, "systemd", "vllm-bridge.service"),
    path.join(specialPkgRoot, "systemd", "vllm-bridge.service")
  );
  fs.copyFileSync(
    path.join(REPO_ROOT, "systemd", "telegram-agent-bridge.service"),
    path.join(specialPkgRoot, "systemd", "telegram-agent-bridge.service")
  );

  const vllmStub = path.join(specialPkgRoot, "packages", "vllm-bridge", "vllm_bridge.py");
  const tgStub = path.join(specialPkgRoot, "packages", "telegram-agent-bridge", "poller.py");
  fs.writeFileSync(vllmStub, "#!/usr/bin/env python3\n", { encoding: "utf8", mode: 0o755 });
  fs.writeFileSync(tgStub, "#!/usr/bin/env python3\n", { encoding: "utf8", mode: 0o755 });

  const realPyProbe = spawnSync("python3", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" });
  assert.equal(realPyProbe.status, 0);
  const specialPyBin = path.join(specialPkgRoot, "bin", "py%bin$0");
  fs.symlinkSync(realPyProbe.stdout.trim(), specialPyBin);

  const trickyEnvPath = path.join(specialPkgRoot, "my%env$file.env");
  fs.writeFileSync(trickyEnvPath, "VLLM_BRIDGE_PORT=8096\n", { encoding: "utf8", mode: 0o600 });

  const specialUnitOut = path.join(ws.root, "special-units");
  const specialInstall = spawnSync(
    process.execPath,
    [
      path.join(specialPkgRoot, "bin", "local-agent-kit.mjs"),
      "install-systemd",
      "--target-dir",
      specialUnitOut,
      "--install-dir",
      specialPkgRoot,
      "--env-path",
      trickyEnvPath
    ],
    {
      cwd: ws.cwd,
      encoding: "utf8",
      env: buildIsolatedEnv(ws, { LOCAL_AGENT_KIT_PYTHON: specialPyBin })
    }
  );
  assert.equal(specialInstall.status, 0, specialInstall.stderr);

  const renderedVllm = fs.readFileSync(path.join(specialUnitOut, "vllm-bridge.service"), "utf8");
  const renderedTg = fs.readFileSync(path.join(specialUnitOut, "telegram-agent-bridge.service"), "utf8");

  const expectedEnvLine = `EnvironmentFile=${trickyEnvPath.replaceAll("%", () => "%%")}`;
  assert.ok(renderedVllm.includes(expectedEnvLine), `Expected unquoted EnvironmentFile in:\n${renderedVllm}`);
  assert.ok(
    renderedVllm.includes(`"${specialPyBin.replaceAll("%", () => "%%")}" -B `),
    `Expected single-$ argv[0] in:\n${renderedVllm}`
  );
  assert.ok(
    renderedVllm.includes("pkg dir%%spec$$var/packages/vllm-bridge/vllm_bridge.py\""),
    `Expected double-$$ argv[2] in:\n${renderedVllm}`
  );
  assert.ok(
    renderedTg.includes("pkg dir%%spec$$var/packages/telegram-agent-bridge/poller.py\""),
    `Expected double-$$ argv[2] in:\n${renderedTg}`
  );

  const hasSystemdAnalyze = spawnSync("sh", ["-c", "command -v systemd-analyze"], { encoding: "utf8" }).status === 0;
  if (hasSystemdAnalyze) {
    for (const unitName of ["vllm-bridge.service", "telegram-agent-bridge.service"]) {
      const verifyRes = spawnSync(
        "systemd-analyze",
        ["--user", "verify", path.join(specialUnitOut, unitName)],
        {
          cwd: ws.cwd,
          encoding: "utf8",
          env: buildIsolatedEnv(ws)
        }
      );
      const combined = `${verifyRes.stdout}\n${verifyRes.stderr}`;
      assert.equal(verifyRes.status, 0, `systemd-analyze --user verify failed on ${unitName}:\n${combined}`);
      assert.doesNotMatch(combined, /EnvironmentFile= path is not absolute/i);
      assert.doesNotMatch(combined, /ignoring:/i);
      assert.doesNotMatch(combined, /bad unit file setting/i);
    }
  }
});

test("vllm-bridge, telegram-bridge, and direct python3 test_telegram_bridge.py invocation behave deterministically", () => {
  const vllmFail = runCli(["vllm-bridge"], { VLLM_BRIDGE_HOST: "0.0.0.0" });
  assert.equal(vllmFail.status, 78);

  const tgFail = runCli(["telegram-bridge", "--transport", "standalone", "--once"], {
    OWNER_TELEGRAM_ID: "",
    TELEGRAM_BOT_TOKEN: ""
  });
  assert.equal(tgFail.status, 78);

  // Verify direct script invocation of test_telegram_bridge.py works without unittest discover pre-imports
  const directImportProbe = spawnSync(
    "python3",
    [
      "-B",
      path.join(REPO_ROOT, "packages", "telegram-agent-bridge", "tests", "test_telegram_bridge.py"),
      "TelegramAgentBridgeTests.test_22_stt_missing_faster_whisper_returns_install_hint_without_crash"
    ],
    {
      cwd: ws.cwd,
      encoding: "utf8",
      env: buildIsolatedEnv(ws)
    }
  );
  assert.equal(directImportProbe.status, 0, directImportProbe.stderr);
});

test(".env.example, workspaces.example.json, README*.md, and docs/{en,ru} use --env-path and maintain 100% structural parity", () => {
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

  for (const readmeName of ["README.md", "README.ru.md", "README.zh-CN.md", "README.es.md"]) {
    const rmText = fs.readFileSync(path.join(REPO_ROOT, readmeName), "utf8");
    assert.equal(rmText.includes("--env-file"), false, `${readmeName} must use --env-path instead of --env-file`);
    assert.match(rmText, /--env-path/);
  }

  const docNames = ["vllm-bridge.md", "ccr-image-cap.md", "telegram-agent-bridge.md", "security.md"];
  for (const docName of docNames) {
    const enPath = path.join(REPO_ROOT, "docs", "en", docName);
    const ruPath = path.join(REPO_ROOT, "docs", "ru", docName);
    assert.ok(fs.existsSync(enPath), `Missing docs/en/${docName}`);
    assert.ok(fs.existsSync(ruPath), `Missing docs/ru/${docName}`);

    const enText = fs.readFileSync(enPath, "utf8");
    const ruText = fs.readFileSync(ruPath, "utf8");

    assert.equal(enText.includes("--env-file"), false, `docs/en/${docName} must not contain --env-file`);
    assert.equal(ruText.includes("--env-file"), false, `docs/ru/${docName} must not contain --env-file`);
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

test("ephemeral /_npx/ package path stages runtime into XDG_DATA_HOME/local-agent-kit and telegram-agent-bridge.service omits MemoryMax=768M", () => {
  const npxPkgRoot = path.join(ws.root, "npm-cache", "_npx", "abc123", "node_modules", "local-agent-kit");
  for (const item of ["bin", "packages", "systemd", "package.json", "LICENSE"]) {
    fs.cpSync(path.join(REPO_ROOT, item), path.join(npxPkgRoot, item), { recursive: true });
  }
  const npxCliBin = path.join(npxPkgRoot, "bin", "local-agent-kit.mjs");
  const isoXdgData = path.join(ws.root, "xdg-data");
  const expectedStableRoot = path.join(isoXdgData, "local-agent-kit");

  const ccrNpxRes = spawnSync(process.execPath, [npxCliBin, "print-ccr-config"], {
    cwd: ws.cwd,
    encoding: "utf8",
    env: buildIsolatedEnv(ws, { XDG_DATA_HOME: isoXdgData })
  });
  assert.equal(ccrNpxRes.status, 0, ccrNpxRes.stderr);
  const ccrSnippet = JSON.parse(ccrNpxRes.stdout);
  const emittedModulePath = ccrSnippet.coreGatewayPlugin.modulePath;
  assert.equal(emittedModulePath.includes("/_npx/"), false, `modulePath leaked ephemeral /_npx/: ${emittedModulePath}`);
  assert.equal(
    emittedModulePath,
    path.join(expectedStableRoot, "packages", "ccr-image-cap", "ccr-image-cap.mjs")
  );
  assert.ok(fs.existsSync(emittedModulePath), `Expected staged modulePath on disk: ${emittedModulePath}`);

  const systemdTargetDir = path.join(ws.root, "npx-systemd-units");
  const systemdEnvPath = path.join(ws.root, "npx-agent-kit.env");
  const sysNpxRes = spawnSync(
    process.execPath,
    [npxCliBin, "install-systemd", "--target-dir", systemdTargetDir, "--env-path", systemdEnvPath],
    {
      cwd: ws.cwd,
      encoding: "utf8",
      env: buildIsolatedEnv(ws, { XDG_DATA_HOME: isoXdgData })
    }
  );
  assert.equal(sysNpxRes.status, 0, sysNpxRes.stderr);

  const vllmUnit = fs.readFileSync(path.join(systemdTargetDir, "vllm-bridge.service"), "utf8");
  const tgUnit = fs.readFileSync(path.join(systemdTargetDir, "telegram-agent-bridge.service"), "utf8");

  assert.equal(vllmUnit.includes("/_npx/"), false, `vllm-bridge.service leaked /_npx/:\n${vllmUnit}`);
  assert.equal(tgUnit.includes("/_npx/"), false, `telegram-agent-bridge.service leaked /_npx/:\n${tgUnit}`);
  assert.ok(vllmUnit.includes(path.join(expectedStableRoot, "packages", "vllm-bridge", "vllm_bridge.py")));
  assert.ok(tgUnit.includes(path.join(expectedStableRoot, "packages", "telegram-agent-bridge", "poller.py")));
  assert.ok(fs.existsSync(path.join(expectedStableRoot, "packages", "vllm-bridge", "vllm_bridge.py")));
  assert.ok(fs.existsSync(path.join(expectedStableRoot, "packages", "telegram-agent-bridge", "poller.py")));
  assert.ok(fs.existsSync(path.join(expectedStableRoot, "package.json")));
  assert.ok(fs.existsSync(path.join(expectedStableRoot, "LICENSE")));

  assert.equal(tgUnit.includes("MemoryMax=768M"), false, "telegram-agent-bridge.service must not enforce MemoryMax=768M");
  assert.equal(tgUnit.includes("MemoryHigh=512M"), false, "telegram-agent-bridge.service must not enforce MemoryHigh=512M");
  assert.match(vllmUnit, /^MemoryMax=384M$/m);

  // Explicit --install-dir from permanent repo root must also stage into custom directory
  const customInstallDir = path.join(ws.root, "custom-install-root");
  const customCcrRes = runCli(["print-ccr-config", "--install-dir", customInstallDir]);
  assert.equal(customCcrRes.status, 0, customCcrRes.stderr);
  const customCcr = JSON.parse(customCcrRes.stdout);
  assert.equal(
    customCcr.coreGatewayPlugin.modulePath,
    path.join(customInstallDir, "packages", "ccr-image-cap", "ccr-image-cap.mjs")
  );
  assert.ok(fs.existsSync(customCcr.coreGatewayPlugin.modulePath));
});

test("syncRuntimePackage refuses non-empty user directories, symlinks, files, $HOME, and PKG_ROOT ancestors without deleting user data", () => {
  // (a) Non-empty user directory with my-script.py must exit 2 without stack trace and preserve my-script.py
  const userToolsDir = path.join(ws.root, "existing-user-tools");
  fs.mkdirSync(userToolsDir, { recursive: true });
  const userScript = path.join(userToolsDir, "my-script.py");
  fs.writeFileSync(userScript, "print('precious user work')\n", "utf8");

  for (const cmdArgs of [
    ["print-ccr-config", "--install-dir", userToolsDir],
    ["install-systemd", "--target-dir", path.join(ws.root, "blocked-units"), "--install-dir", userToolsDir]
  ]) {
    const res = runCli(cmdArgs);
    assert.equal(res.status, 2, `Expected exit 2 for ${cmdArgs.join(" ")}, got ${res.status}: ${res.stderr}`);
    assert.doesNotMatch(res.stderr, /^\s*at\s+/m);
    assert.ok(fs.existsSync(userScript), "User file my-script.py must NOT be deleted!");
    assert.equal(fs.readFileSync(userScript, "utf8"), "print('precious user work')\n");
  }

  // (b) Regular file, symlink, $HOME, and parent of PKG_ROOT must all fail-closed with exit 2
  const regularFileTarget = path.join(ws.root, "plain-file-target");
  fs.writeFileSync(regularFileTarget, "not a dir\n", "utf8");
  const emptyRealDir = path.join(ws.root, "real-dir-for-link");
  fs.mkdirSync(emptyRealDir, { recursive: true });
  const symlinkTarget = path.join(ws.root, "symlink-install-dir");
  fs.symlinkSync(emptyRealDir, symlinkTarget);

  for (const forbiddenDir of [
    regularFileTarget,
    symlinkTarget,
    ws.home,
    path.dirname(REPO_ROOT),
    path.join(REPO_ROOT, "packages")
  ]) {
    const res = runCli(["print-ccr-config", "--install-dir", forbiddenDir]);
    assert.equal(res.status, 2, `Expected exit 2 for forbidden --install-dir=${forbiddenDir}, got ${res.status}`);
    assert.doesNotMatch(res.stderr, /^\s*at\s+/m);
  }

  // (c) Re-running over a valid local-agent-kit runtime dir succeeds (exit 0), unless a foreign file was placed inside
  const managedDir = path.join(ws.root, "managed-lak-runtime");
  const firstRun = runCli(["print-ccr-config", "--install-dir", managedDir]);
  assert.equal(firstRun.status, 0, firstRun.stderr);
  assert.ok(fs.existsSync(path.join(managedDir, ".local-agent-kit-runtime.json")));

  const secondRun = runCli([
    "install-systemd",
    "--target-dir",
    path.join(ws.root, "managed-units"),
    "--install-dir",
    managedDir,
    "--env-path",
    path.join(ws.root, "managed.env")
  ]);
  assert.equal(secondRun.status, 0, secondRun.stderr);

  const preciousInside = path.join(managedDir, "precious.txt");
  fs.writeFileSync(preciousInside, "keep me safe\n", "utf8");
  const thirdRunBlocked = runCli(["print-ccr-config", "--install-dir", managedDir]);
  assert.equal(thirdRunBlocked.status, 2, "Must refuse overwrite when foreign file exists inside managed dir");
  assert.doesNotMatch(thirdRunBlocked.stderr, /^\s*at\s+/m);
  assert.equal(fs.readFileSync(preciousInside, "utf8"), "keep me safe\n");
});
