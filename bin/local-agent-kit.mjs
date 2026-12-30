#!/usr/bin/env node
/**
 * Local-Agent-Kit POSIX CLI (`Linux` / `macOS`, or `WSL2` on Windows).
 *
 * Subcommands:
 *   doctor [--env-path <path>]
 *   print-ccr-config [--module-path <path>] [--install-dir <dir>]
 *   vllm-bridge [args...]
 *   telegram-bridge [--transport standalone|hermes] [args...]
 *   install-systemd [--target-dir <dir>] [--install-dir <dir>] [--env-path <path>] [--dry-run]
 *   selftest
 */

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const PKG_ROOT = path.resolve(__dirname, "..");
const VERSION = "1.0.0";

function failUsage(message) {
  process.stderr.write(`[local-agent-kit] error: ${message}\n`);
  process.exit(2);
}

function failRuntime(message, code = 1) {
  process.stderr.write(`[local-agent-kit] ${message}\n`);
  process.exit(code);
}

function assertSafeCliPath(rawValue, label) {
  if (typeof rawValue !== "string" || rawValue.length === 0) {
    failUsage(`Empty path provided for ${label}`);
  }
  if (/[\r\n\0]/.test(rawValue)) {
    failUsage(`Invalid control character (CR/LF/NUL) in ${label}`);
  }
  return rawValue;
}

/**
 * Formats an absolute file path for systemd `EnvironmentFile=` (`config_parse_unit_env_file`):
 * systemd does NOT unquote `"`, does NOT run `cunescape`, and does NOT expand `$`/`$$` in `EnvironmentFile=`;
 * it only expands `%` specifiers (`%%` -> `%`), requires an absolute path, and strips trailing whitespace / continues trailing `\`.
 */
export function escapeSystemdEnvironmentFile(rawPath, label = "EnvironmentFile path") {
  const checked = assertSafeCliPath(rawPath, label);
  if (checked.startsWith("-") || checked.startsWith('"')) {
    failUsage(`${label} must not start with '-' or '"': ${checked}`);
  }
  if (!path.isAbsolute(checked)) {
    failUsage(`${label} must be an absolute path: ${checked}`);
  }
  if (/[\\\s]$/.test(checked)) {
    failUsage(`${label} must not end with a backslash or whitespace: ${checked}`);
  }
  return checked.replaceAll("%", () => "%%");
}

/**
 * Formats the executable binary (`argv[0]`) for systemd `ExecStart=`:
 * systemd unquotes, runs `cunescape` (`\\`, `\"`), and expands `%` specifiers (`%%`),
 * but does NOT apply `replace_env_argv` (`$` must NOT be doubled in `argv[0]`).
 */
export function escapeSystemdExecBinary(rawPath, label = "ExecStart binary") {
  const checked = assertSafeCliPath(rawPath, label);
  if (!path.isAbsolute(checked)) {
    failUsage(`${label} must be an absolute path: ${checked}`);
  }
  const escaped = checked
    .replaceAll("\\", () => "\\\\")
    .replaceAll('"', () => '\\"')
    .replaceAll("%", () => "%%");
  return `"${escaped}"`;
}

/**
 * Formats an argument (`argv[1..]`) for systemd `ExecStart=`:
 * backslash -> `\\`, double-quote -> `\"`, specifier `%` -> `%%`, env `$` -> `$$`.
 */
export function escapeSystemdExecArg(rawPath, label = "ExecStart argument") {
  const checked = assertSafeCliPath(rawPath, label);
  const escaped = checked
    .replaceAll("\\", () => "\\\\")
    .replaceAll('"', () => '\\"')
    .replaceAll("%", () => "%%")
    .replaceAll("$", () => "$$");
  return `"${escaped}"`;
}

export const escapeSystemdQuotedPath = escapeSystemdExecArg;

function tryRealpath(targetPath) {
  try {
    return fs.realpathSync(targetPath);
  } catch {
    // Fall back to lexical resolution when path does not exist yet
    return path.resolve(targetPath);
  }
}

function isInsideDir(childPath, parentDir) {
  const rel = path.relative(parentDir, childPath);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

export function isEphemeralPkgRoot(pkgRoot = PKG_ROOT) {
  const resolvedPkg = path.resolve(pkgRoot);
  if (/(?:^|[\\/])_npx(?:[\\/]|$)/.test(resolvedPkg)) {
    return true;
  }
  const rawTmp = path.resolve(os.tmpdir());
  const realTmp = tryRealpath(rawTmp);
  const realPkg = tryRealpath(resolvedPkg);
  return (
    isInsideDir(resolvedPkg, rawTmp) ||
    isInsideDir(realPkg, rawTmp) ||
    isInsideDir(resolvedPkg, realTmp) ||
    isInsideDir(realPkg, realTmp)
  );
}

export function defaultStableInstallDir() {
  const xdgData = (process.env.XDG_DATA_HOME || "").trim();
  const baseData = xdgData || path.join((process.env.HOME || "").trim() || os.homedir(), ".local", "share");
  return path.resolve(baseData, "local-agent-kit");
}

const RUNTIME_MARKER_FILE = ".local-agent-kit-runtime.json";
const ALLOWED_RUNTIME_ROOT_ENTRIES = new Set([
  "bin",
  "packages",
  "systemd",
  "package.json",
  "LICENSE",
  "CREDITS.md",
  ".env.example",
  "workspaces.example.json",
  RUNTIME_MARKER_FILE
]);

function resolveWithExistingParent(targetPath) {
  let cur = path.resolve(targetPath);
  const tail = [];
  while (!fs.existsSync(cur)) {
    const parent = path.dirname(cur);
    if (parent === cur) break;
    tail.unshift(path.basename(cur));
    cur = parent;
  }
  return path.join(tryRealpath(cur), ...tail);
}

function isOwnedRuntimeDirectory(dirPath, entries) {
  if (entries.some((entry) => !ALLOWED_RUNTIME_ROOT_ENTRIES.has(entry))) {
    return false;
  }

  const markerPath = path.join(dirPath, RUNTIME_MARKER_FILE);
  try {
    const markerStat = fs.lstatSync(markerPath);
    if (!markerStat.isSymbolicLink() && markerStat.isFile()) {
      const parsedMarker = JSON.parse(fs.readFileSync(markerPath, "utf8"));
      if (parsedMarker && parsedMarker.managedBy === "local-agent-kit") {
        return true;
      }
    }
  } catch {
    // Fall through to package.json check
  }

  const pkgJsonPath = path.join(dirPath, "package.json");
  try {
    const pkgStat = fs.lstatSync(pkgJsonPath);
    if (!pkgStat.isSymbolicLink() && pkgStat.isFile()) {
      const parsedPkg = JSON.parse(fs.readFileSync(pkgJsonPath, "utf8"));
      if (parsedPkg && parsedPkg.name === "local-agent-kit") {
        return true;
      }
    }
  } catch {
    // Unreadable or invalid package.json means directory is not owned
  }

  return false;
}

function syncRuntimePackage(srcRoot, destRoot) {
  const resolvedSrc = path.resolve(srcRoot);
  const resolvedDest = path.resolve(destRoot);

  if (path.parse(resolvedDest).root === resolvedDest) {
    failUsage(`Refusing to use filesystem root '${resolvedDest}' as --install-dir.`);
  }

  const forbiddenExactDirs = new Set([
    path.resolve(os.tmpdir()),
    tryRealpath(os.tmpdir()),
    path.resolve(os.homedir()),
    tryRealpath(os.homedir())
  ]);
  const envHome = (process.env.HOME || "").trim();
  if (envHome) {
    forbiddenExactDirs.add(path.resolve(envHome));
    forbiddenExactDirs.add(tryRealpath(envHome));
  }

  if (forbiddenExactDirs.has(resolvedDest)) {
    failUsage(
      `Refusing broad directory '${resolvedDest}' for --install-dir. Specify a dedicated subdirectory such as '${path.join(resolvedDest, "local-agent-kit")}'.`
    );
  }

  let destStat = null;
  try {
    destStat = fs.lstatSync(resolvedDest);
  } catch (err) {
    if (!err || err.code !== "ENOENT") {
      failUsage(`Cannot inspect --install-dir '${resolvedDest}': ${err ? err.message : "unknown error"}`);
    }
  }

  if (destStat) {
    if (destStat.isSymbolicLink() || !destStat.isDirectory()) {
      failUsage(`--install-dir '${resolvedDest}' must be a regular directory (symlinks and files are refused).`);
    }
  }

  const canonSrc = tryRealpath(resolvedSrc);
  const canonDest = destStat ? tryRealpath(resolvedDest) : resolveWithExistingParent(resolvedDest);

  if (path.parse(canonDest).root === canonDest || forbiddenExactDirs.has(canonDest)) {
    failUsage(
      `Refusing broad directory '${resolvedDest}' for --install-dir. Specify a dedicated subdirectory such as '${path.join(resolvedDest, "local-agent-kit")}'.`
    );
  }

  if (resolvedSrc === resolvedDest || (destStat && canonSrc === canonDest)) {
    return resolvedDest;
  }

  if (
    isInsideDir(resolvedSrc, resolvedDest) ||
    isInsideDir(resolvedDest, resolvedSrc) ||
    isInsideDir(canonSrc, canonDest) ||
    isInsideDir(canonDest, canonSrc)
  ) {
    failUsage(
      `--install-dir '${resolvedDest}' must not be an ancestor or subdirectory of active package root '${resolvedSrc}'.`
    );
  }

  if (destStat) {
    const existingEntries = fs.readdirSync(resolvedDest);
    if (existingEntries.length > 0 && !isOwnedRuntimeDirectory(resolvedDest, existingEntries)) {
      failUsage(
        `Refusing to overwrite non-empty directory '${resolvedDest}' because it contains user or non-runtime files. Specify a dedicated subdirectory such as '${path.join(resolvedDest, "local-agent-kit")}'.`
      );
    }
  }

  const parentDir = path.dirname(resolvedDest);
  fs.mkdirSync(parentDir, { recursive: true });
  const stageDir = fs.mkdtempSync(path.join(parentDir, `.lak-stage-${process.pid}-`));
  const runtimeEntries = [
    "bin",
    "packages",
    "systemd",
    "package.json",
    "LICENSE",
    "CREDITS.md",
    ".env.example",
    "workspaces.example.json"
  ];

  try {
    for (const rel of runtimeEntries) {
      const srcItem = path.join(resolvedSrc, rel);
      if (!fs.existsSync(srcItem)) continue;
      const dstItem = path.join(stageDir, rel);
      fs.cpSync(srcItem, dstItem, {
        recursive: true,
        filter: (srcPath) => {
          const base = path.basename(srcPath);
          return base !== "__pycache__" && !base.endsWith(".pyc");
        }
      });
    }
    fs.writeFileSync(
      path.join(stageDir, RUNTIME_MARKER_FILE),
      `${JSON.stringify({ managedBy: "local-agent-kit", version: VERSION })}\n`,
      { encoding: "utf8", mode: 0o644 }
    );
    const stagedCli = path.join(stageDir, "bin", "local-agent-kit.mjs");
    if (fs.existsSync(stagedCli)) {
      fs.chmodSync(stagedCli, 0o755);
    }

    if (!fs.existsSync(resolvedDest)) {
      fs.renameSync(stageDir, resolvedDest);
    } else {
      const backupDir = path.join(parentDir, `.lak-backup-${process.pid}-${Date.now()}`);
      fs.renameSync(resolvedDest, backupDir);
      try {
        fs.renameSync(stageDir, resolvedDest);
      } catch (renameErr) {
        if (!fs.existsSync(resolvedDest) && fs.existsSync(backupDir)) {
          fs.renameSync(backupDir, resolvedDest);
        }
        throw renameErr;
      }
      fs.rmSync(backupDir, { recursive: true, force: true });
    }
  } finally {
    if (fs.existsSync(stageDir)) {
      fs.rmSync(stageDir, { recursive: true, force: true });
    }
  }

  return resolvedDest;
}

function checkPosixAndNode() {
  const platform = process.env.LOCAL_AGENT_KIT_TEST_PLATFORM || process.platform;
  if (platform === "win32") {
    failUsage(
      "Native Windows (win32) is not supported because local-agent-kit relies on POSIX fcntl locks and process groups. Please run inside WSL2 (Ubuntu/Debian on Windows Subsystem for Linux)."
    );
  }

  const rawNodeVer = process.env.LOCAL_AGENT_KIT_TEST_NODE_VERSION || process.versions.node;
  const major = Number(String(rawNodeVer).split(".")[0]);
  if (!Number.isInteger(major) || major < 20) {
    failUsage(`Node.js >= 20 is required (detected ${rawNodeVer}). Upgrade Node.js to v20 LTS or newer.`);
  }
  return rawNodeVer;
}

function parseVersionTuple(verStr) {
  const parts = String(verStr)
    .trim()
    .split(".")
    .map((x) => Number(x));
  if (parts.length < 2 || parts.slice(0, 2).some((n) => !Number.isInteger(n) || n < 0)) {
    return null;
  }
  return [parts[0], parts[1]];
}

function ensurePython310() {
  const overrideVer = process.env.LOCAL_AGENT_KIT_TEST_PYTHON_VERSION;
  if (overrideVer) {
    const tup = parseVersionTuple(overrideVer);
    if (!tup || tup[0] < 3 || (tup[0] === 3 && tup[1] < 10)) {
      failUsage(`Python >= 3.10 is required (detected ${overrideVer}).`);
    }
  }

  const pyCandidate = process.env.LOCAL_AGENT_KIT_PYTHON || "python3";
  const probe = spawnSync(
    pyCandidate,
    ["-B", "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}'); print(sys.executable)"],
    {
      encoding: "utf8",
      env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" }
    }
  );
  if (probe.error || probe.status !== 0) {
    failUsage(`Python >= 3.10 is required, but '${pyCandidate}' could not be executed.`);
  }
  const lines = probe.stdout.trim().split(/\r?\n/);
  const verStr = overrideVer || lines[0] || "";
  const pyExec = path.isAbsolute(pyCandidate) ? pyCandidate : (lines[1] || pyCandidate);
  const tup = parseVersionTuple(verStr);
  if (!tup || tup[0] < 3 || (tup[0] === 3 && tup[1] < 10)) {
    failUsage(`Python >= 3.10 is required (detected ${verStr}).`);
  }
  return { pythonBin: pyExec, pythonVersion: verStr };
}

function findExecutableInPath(binName) {
  const pathVar = process.env.PATH || "";
  for (const dir of pathVar.split(path.delimiter)) {
    if (!dir) continue;
    const full = path.join(dir, binName);
    try {
      fs.accessSync(full, fs.constants.X_OK);
      const st = fs.statSync(full);
      if (st.isFile()) return full;
    } catch {
      // Ignore inaccessible PATH entries
    }
  }
  return null;
}

function printHelp() {
  process.stdout.write(
    [
      `local-agent-kit v${VERSION} - Zero-dependency POSIX bridges for local vLLM/Qwen coding agents`,
      "",
      "Usage:",
      "  local-agent-kit <subcommand> [options]",
      "",
      "Subcommands:",
      "  doctor [--env-path <path>]                                  Verify POSIX runtime, Node >= 20, Python >= 3.10, and 0600 env permissions",
      "  print-ccr-config [--module-path <path>] [--install-dir <d>] Print CCR v3 (@musistudio/claude-code-router >= 3.0) plugin JSON snippet",
      "  vllm-bridge [args...]                                       Start HTTP/1.1 canonical-header and model-alias proxy for vLLM",
      "  telegram-bridge [--transport standalone|hermes] [args...]   Start read-only-first mobile Telegram agent remote",
      "  install-systemd [--target-dir <dir>] [--install-dir <dir>] [--env-path <path>] [--dry-run]",
      "                                                              Render or install systemd --user service units (auto-stages ephemeral npx runs)",
      "  selftest                                                    Run >= 50 offline unit & loopback tests across all 3 modules",
      "",
      "Options:",
      "  -h, --help                                                  Show this help message",
      "  -v, --version                                               Print package version"
    ].join("\n") + "\n"
  );
}

function parseEnvPathFlag(arg, args, index) {
  const flagNames = ["--env-path", "--config", "--env-file"];
  if (flagNames.includes(arg)) {
    const next = args[index + 1];
    if (!next || next.startsWith("-")) {
      failUsage(`Missing path argument after ${arg}`);
    }
    return { matched: true, value: assertSafeCliPath(next, arg), advance: 1 };
  }
  for (const prefix of ["--env-path=", "--config=", "--env-file="]) {
    if (arg.startsWith(prefix)) {
      const val = arg.slice(prefix.length);
      return { matched: true, value: assertSafeCliPath(val, prefix.slice(0, -1)), advance: 0 };
    }
  }
  return { matched: false, value: "", advance: 0 };
}

function runDoctor(args) {
  let envPath = "";
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    const parsedEnv = parseEnvPathFlag(arg, args, i);
    if (parsedEnv.matched) {
      envPath = parsedEnv.value;
      i += parsedEnv.advance;
    } else {
      failUsage(`Unknown option for doctor: ${arg}`);
    }
  }

  const nodeVer = checkPosixAndNode();
  const { pythonBin, pythonVersion } = ensurePython310();

  process.stdout.write(`[OK] Platform: ${process.platform} (${process.arch})\n`);
  process.stdout.write(`[OK] Node.js: v${nodeVer} (>= 20)\n`);
  process.stdout.write(`[OK] Python: ${pythonVersion} (${pythonBin}, >= 3.10)\n`);

  let hasPermFailure = false;
  if (envPath) {
    const resolvedEnv = path.resolve(envPath);
    let st = null;
    try {
      // Metadata-only lstat check: NEVER follow symlinks, open FIFOs, or read secret values
      st = fs.lstatSync(resolvedEnv);
    } catch {
      st = null;
    }
    if (!st) {
      process.stderr.write(`[FAIL] env-path does not exist: ${resolvedEnv}\n`);
      hasPermFailure = true;
    } else if (!st.isFile()) {
      process.stderr.write(`[FAIL] env-path is not a regular file: ${resolvedEnv}\n`);
      hasPermFailure = true;
    } else {
      const mode = st.mode & 0o777;
      const octal = mode.toString(8).padStart(4, "0");
      if ((mode & 0o077) !== 0 || mode !== 0o600) {
        process.stderr.write(
          `[FAIL] env-path permissions are ${octal} on ${resolvedEnv}; expected 0600. Run: chmod 600 ${resolvedEnv}\n`
        );
        hasPermFailure = true;
      } else {
        process.stdout.write(`[OK] env-path permissions: ${octal} (${resolvedEnv})\n`);
      }
    }
  }

  const agyPath = findExecutableInPath("agy");
  process.stdout.write(
    `[INFO] agy CLI (optional): ${agyPath ? `found at ${agyPath}` : "not found in PATH (use openai_local or custom_argv, or install agy)"}\n`
  );

  const whisperProbe = spawnSync(
    pythonBin,
    ["-B", "-c", "import importlib.util; print('yes' if importlib.util.find_spec('faster_whisper') else 'no')"],
    { encoding: "utf8", env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" } }
  );
  const hasWhisper = whisperProbe.status === 0 && whisperProbe.stdout.trim() === "yes";
  process.stdout.write(
    `[INFO] faster_whisper (optional voice STT): ${hasWhisper ? "installed" : 'not installed (install via: python3 -m pip install --user "faster-whisper>=1.0.0")'}\n`
  );

  if (hasPermFailure) {
    process.exit(1);
  }
}

function runPrintCcrConfig(args) {
  checkPosixAndNode();
  let customModulePath = "";
  let installDir = "";
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === "--module-path") {
      const next = args[i + 1];
      if (!next || next.startsWith("-")) failUsage("Missing path after --module-path");
      customModulePath = path.resolve(assertSafeCliPath(next, "--module-path"));
      i += 1;
    } else if (arg.startsWith("--module-path=")) {
      customModulePath = path.resolve(assertSafeCliPath(arg.slice("--module-path=".length), "--module-path"));
    } else if (arg === "--install-dir") {
      const next = args[i + 1];
      if (!next || next.startsWith("-")) failUsage("Missing directory path after --install-dir");
      installDir = path.resolve(assertSafeCliPath(next, "--install-dir"));
      i += 1;
    } else if (arg.startsWith("--install-dir=")) {
      installDir = path.resolve(assertSafeCliPath(arg.slice("--install-dir=".length), "--install-dir"));
    } else {
      failUsage(`Unknown option for print-ccr-config: ${arg}`);
    }
  }

  let runtimeRoot = PKG_ROOT;
  if (!customModulePath && (installDir || isEphemeralPkgRoot(PKG_ROOT))) {
    runtimeRoot = syncRuntimePackage(PKG_ROOT, installDir || defaultStableInstallDir());
  }

  const modulePath =
    customModulePath || path.join(runtimeRoot, "packages", "ccr-image-cap", "ccr-image-cap.mjs");

  const snippet = {
    target: "@musistudio/claude-code-router >= 3.0 (@the-next-ai/ai-gateway)",
    env: {
      CCR_MAX_IMAGES: "4"
    },
    ccrWrapperPlugin: {
      id: "tool-result-images",
      enabled: true,
      surfaces: {
        apps: false,
        gateway: true,
        provider: false
      },
      permissions: ["core-gateway-config"]
    },
    coreGatewayPlugin: {
      key: "tool-result-images",
      enabled: true,
      modulePath,
      providerHooks: []
    }
  };
  process.stdout.write(`${JSON.stringify(snippet, null, 2)}\n`);
}

function runVllmBridge(args) {
  checkPosixAndNode();
  const { pythonBin } = ensurePython310();
  const scriptPath = path.join(PKG_ROOT, "packages", "vllm-bridge", "vllm_bridge.py");
  const res = spawnSync(pythonBin, ["-B", scriptPath, ...args], {
    stdio: "inherit",
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" }
  });
  process.exit(res.status ?? 1);
}

function runTelegramBridge(args) {
  checkPosixAndNode();
  const { pythonBin } = ensurePython310();

  let transport = "standalone";
  const forwardArgs = [];
  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === "--transport") {
      const next = args[i + 1];
      if (!next || next.startsWith("-")) failUsage("Missing value after --transport (expected standalone or hermes)");
      transport = next.trim().toLowerCase();
      i += 1;
    } else if (arg.startsWith("--transport=")) {
      transport = arg.slice("--transport=".length).trim().toLowerCase();
    } else {
      forwardArgs.push(arg);
    }
  }

  if (transport !== "standalone" && transport !== "hermes") {
    failUsage(`Invalid --transport '${transport}'; expected 'standalone' or 'hermes'.`);
  }

  const entryScript =
    transport === "standalone"
      ? path.join(PKG_ROOT, "packages", "telegram-agent-bridge", "poller.py")
      : path.join(PKG_ROOT, "packages", "telegram-agent-bridge", "hermes_plugin.py");

  const res = spawnSync(pythonBin, ["-B", entryScript, ...forwardArgs], {
    stdio: "inherit",
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" }
  });
  process.exit(res.status ?? 1);
}

function runInstallSystemd(args) {
  checkPosixAndNode();
  const { pythonBin } = ensurePython310();

  const xdgConfig = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
  let targetDir = path.join(xdgConfig, "systemd", "user");
  let envPath = path.join(xdgConfig, "local-agent-kit", "agent-kit.env");
  let installDir = "";
  let dryRun = false;

  for (let i = 0; i < args.length; i += 1) {
    const arg = args[i];
    if (arg === "--dry-run") {
      dryRun = true;
    } else if (arg === "--target-dir") {
      const next = args[i + 1];
      if (!next || next.startsWith("-")) failUsage("Missing directory path after --target-dir");
      targetDir = path.resolve(assertSafeCliPath(next, "--target-dir"));
      i += 1;
    } else if (arg.startsWith("--target-dir=")) {
      targetDir = path.resolve(assertSafeCliPath(arg.slice("--target-dir=".length), "--target-dir"));
    } else if (arg === "--install-dir") {
      const next = args[i + 1];
      if (!next || next.startsWith("-")) failUsage("Missing directory path after --install-dir");
      installDir = path.resolve(assertSafeCliPath(next, "--install-dir"));
      i += 1;
    } else if (arg.startsWith("--install-dir=")) {
      installDir = path.resolve(assertSafeCliPath(arg.slice("--install-dir=".length), "--install-dir"));
    } else {
      const parsedEnv = parseEnvPathFlag(arg, args, i);
      if (parsedEnv.matched) {
        if (parsedEnv.value.startsWith("-") || parsedEnv.value.startsWith('"')) {
          failUsage(`--env-path must not start with '-' or '"': ${parsedEnv.value}`);
        }
        if (/[\\\s]$/.test(parsedEnv.value)) {
          failUsage(`--env-path must not end with a backslash or whitespace: ${parsedEnv.value}`);
        }
        envPath = path.resolve(parsedEnv.value);
        i += parsedEnv.advance;
      } else {
        failUsage(`Unknown option for install-systemd: ${arg}`);
      }
    }
  }

  assertSafeCliPath(targetDir, "--target-dir");
  const quotedPython = escapeSystemdExecBinary(pythonBin, "python executable");
  const formattedEnv = escapeSystemdEnvironmentFile(envPath, "--env-path");

  const shouldStageRuntime = Boolean(installDir) || isEphemeralPkgRoot(PKG_ROOT);
  const desiredRuntimeRoot = shouldStageRuntime ? (installDir || defaultStableInstallDir()) : PKG_ROOT;
  const runtimeRoot = shouldStageRuntime && !dryRun ? syncRuntimePackage(PKG_ROOT, desiredRuntimeRoot) : desiredRuntimeRoot;

  const unitSpecs = [
    {
      unitName: "vllm-bridge.service",
      scriptPath: path.join(runtimeRoot, "packages", "vllm-bridge", "vllm_bridge.py")
    },
    {
      unitName: "telegram-agent-bridge.service",
      scriptPath: path.join(runtimeRoot, "packages", "telegram-agent-bridge", "poller.py")
    }
  ];

  const rendered = unitSpecs.map(({ unitName, scriptPath }) => {
    const tplPath = path.join(PKG_ROOT, "systemd", unitName);
    const raw = fs.readFileSync(tplPath, "utf8");
    const quotedScript = escapeSystemdExecArg(scriptPath, unitName);
    const content = raw
      .replaceAll("{{PYTHON_BIN}}", () => quotedPython)
      .replaceAll("{{SCRIPT_PATH}}", () => quotedScript)
      .replaceAll("{{ENV_FILE}}", () => formattedEnv);
    return { unitName, content };
  });

  if (dryRun) {
    for (const item of rendered) {
      process.stdout.write(`# --- ${item.unitName} ---\n${item.content}\n`);
    }
    return;
  }

  fs.mkdirSync(targetDir, { recursive: true });
  for (const item of rendered) {
    const outPath = path.join(targetDir, item.unitName);
    fs.writeFileSync(outPath, item.content, { encoding: "utf8", mode: 0o644 });
    process.stdout.write(`[OK] Wrote ${outPath}\n`);
  }
  process.stdout.write(
    [
      "",
      "Next steps:",
      `  1. Populate ${envPath} from .env.example and run: chmod 600 ${envPath}`,
      "  2. Reload user units: systemctl --user daemon-reload",
      "  3. Enable desired bridge: systemctl --user enable --now vllm-bridge.service"
    ].join("\n") + "\n"
  );
}

function parseNodeTestPassCount(output) {
  const matches = [...output.matchAll(/ℹ pass (\d+)/g)];
  if (matches.length > 0) {
    return Number(matches.at(-1)[1]);
  }
  const tapMatches = [...output.matchAll(/^# pass (\d+)$/gm)];
  if (tapMatches.length > 0) {
    return Number(tapMatches.at(-1)[1]);
  }
  return 0;
}

function parseUnittestCount(output) {
  const m = /Ran (\d+) tests? in /m.exec(output);
  return m ? Number(m[1]) : 0;
}

function runSelftest(args) {
  if (args.length > 0) {
    failUsage(`Unknown arguments for selftest: ${args.join(" ")}`);
  }
  checkPosixAndNode();
  const { pythonBin } = ensurePython310();

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "lak-selftest-"));
  const isoHome = path.join(tmpRoot, "home");
  const isoXdgConfig = path.join(tmpRoot, "xdg-config");
  const isoXdgState = path.join(tmpRoot, "xdg-state");
  const isoCwd = path.join(tmpRoot, "cwd");
  for (const d of [isoHome, isoXdgConfig, isoXdgState, isoCwd]) {
    fs.mkdirSync(d, { recursive: true });
  }

  const isoEnv = {
    PATH: process.env.PATH || "/usr/bin:/bin",
    HOME: isoHome,
    XDG_CONFIG_HOME: isoXdgConfig,
    XDG_STATE_HOME: isoXdgState,
    PYTHONDONTWRITEBYTECODE: "1",
    LANG: "C.UTF-8"
  };
  if (process.env.CCR_AI_GATEWAY_ENTRY) {
    isoEnv.CCR_AI_GATEWAY_ENTRY = process.env.CCR_AI_GATEWAY_ENTRY;
  }

  try {
    // 1. Module: ccr-image-cap (>= 16 tests)
    const ccrTestDir = path.join(PKG_ROOT, "packages", "ccr-image-cap", "tests");
    const ccrFiles = ["plugin.test.mjs", "gateway-loopback.test.mjs", "gateway-live.test.mjs"].map((f) =>
      path.join(ccrTestDir, f)
    );
    const ccrRes = spawnSync(process.execPath, ["--test", ...ccrFiles], {
      cwd: isoCwd,
      encoding: "utf8",
      env: isoEnv
    });
    if (ccrRes.status !== 0) {
      process.stderr.write(`${ccrRes.stdout}\n${ccrRes.stderr}\n`);
      failRuntime("selftest FAILED in ccr-image-cap", 1);
    }
    const ccrCount = parseNodeTestPassCount(`${ccrRes.stdout}\n${ccrRes.stderr}`);
    if (ccrCount < 16) {
      failRuntime(`selftest expected >= 16 passing ccr-image-cap tests, got ${ccrCount}`, 1);
    }

    // 2. Module: vllm-bridge (>= 14 tests)
    const vllmTestDir = path.join(PKG_ROOT, "packages", "vllm-bridge", "tests");
    const vllmRes = spawnSync(
      pythonBin,
      ["-B", "-m", "unittest", "discover", "-s", vllmTestDir, "-p", "test_*.py", "-v"],
      {
        cwd: isoCwd,
        encoding: "utf8",
        env: isoEnv
      }
    );
    if (vllmRes.status !== 0) {
      process.stderr.write(`${vllmRes.stdout}\n${vllmRes.stderr}\n`);
      failRuntime("selftest FAILED in vllm-bridge", 1);
    }
    const vllmCount = parseUnittestCount(`${vllmRes.stdout}\n${vllmRes.stderr}`);
    if (vllmCount < 14) {
      failRuntime(`selftest expected >= 14 passing vllm-bridge tests, got ${vllmCount}`, 1);
    }

    // 3. Module: telegram-agent-bridge (>= 20 tests)
    const tgTestDir = path.join(PKG_ROOT, "packages", "telegram-agent-bridge", "tests");
    const tgRes = spawnSync(
      pythonBin,
      ["-B", "-m", "unittest", "discover", "-s", tgTestDir, "-p", "test_*.py", "-v"],
      {
        cwd: isoCwd,
        encoding: "utf8",
        env: isoEnv
      }
    );
    if (tgRes.status !== 0) {
      process.stderr.write(`${tgRes.stdout}\n${tgRes.stderr}\n`);
      failRuntime("selftest FAILED in telegram-agent-bridge", 1);
    }
    const tgCount = parseUnittestCount(`${tgRes.stdout}\n${tgRes.stderr}`);
    if (tgCount < 20) {
      failRuntime(`selftest expected >= 20 passing telegram-agent-bridge tests, got ${tgCount}`, 1);
    }

    const total = ccrCount + vllmCount + tgCount;
    if (total < 50) {
      failRuntime(`selftest expected >= 50 total tests, got ${total}`, 1);
    }
    process.stdout.write(
      `selftest: PASS (${total} tests: ccr-image-cap=${ccrCount}, vllm-bridge=${vllmCount}, telegram-agent-bridge=${tgCount})\n`
    );
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
}

function isDirectCliInvocation() {
  const argv1 = process.argv[1];
  if (!argv1) return false;
  try {
    return fs.realpathSync(argv1) === fs.realpathSync(__filename);
  } catch {
    return path.resolve(argv1) === __filename;
  }
}

function main() {
  const argv = process.argv.slice(2);
  if (argv.length === 0 || argv[0] === "--help" || argv[0] === "-h" || argv[0] === "help") {
    checkPosixAndNode();
    printHelp();
    return;
  }
  if (argv[0] === "--version" || argv[0] === "-v") {
    checkPosixAndNode();
    process.stdout.write(`${VERSION}\n`);
    return;
  }

  const subcommand = argv[0];
  const rest = argv.slice(1);

  switch (subcommand) {
    case "doctor":
      runDoctor(rest);
      break;
    case "print-ccr-config":
      runPrintCcrConfig(rest);
      break;
    case "vllm-bridge":
      runVllmBridge(rest);
      break;
    case "telegram-bridge":
      runTelegramBridge(rest);
      break;
    case "install-systemd":
      runInstallSystemd(rest);
      break;
    case "selftest":
      runSelftest(rest);
      break;
    default:
      checkPosixAndNode();
      failUsage(
        `Unknown subcommand '${subcommand}'. Run 'local-agent-kit --help' for supported subcommands.`
      );
  }
}

if (isDirectCliInvocation()) {
  main();
}
