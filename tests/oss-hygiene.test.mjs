import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { after, before, test } from "node:test";
import { REPO_ROOT, buildIsolatedEnv, createTempWorkspace } from "./helpers.mjs";

let ws;

before(() => {
  ws = createTempWorkspace("lak-hygiene-");
});

after(() => {
  ws?.cleanup();
});

function listAllRepoTextFiles(dir) {
  const out = [];
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === ".git" || entry.name === "node_modules" || entry.name === "__pycache__") continue;
    const abs = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...listAllRepoTextFiles(abs));
    } else if (entry.isFile() && !/\.(?:tgz|png|woff2|pyc)$/i.test(entry.name)) {
      out.push(abs);
    }
  }
  return out;
}

test("0 U+2014 across repository and 100% structural parity across 4-language README showcase", () => {
  const allTextFiles = listAllRepoTextFiles(REPO_ROOT);
  assert.ok(allTextFiles.length >= 25, `Expected >= 25 text files in repo, got ${allTextFiles.length}`);
  for (const file of allTextFiles) {
    const text = fs.readFileSync(file, "utf8");
    assert.equal(
      text.includes("\u2014"),
      false,
      `Forbidden U+2014 em-dash found in ${path.relative(REPO_ROOT, file)}`
    );
  }

  const readmes = ["README.md", "README.ru.md", "README.zh-CN.md", "README.es.md"];
  const structureCounts = [];
  for (const name of readmes) {
    const abs = path.join(REPO_ROOT, name);
    assert.ok(fs.existsSync(abs), `Missing ${name}`);
    const text = fs.readFileSync(abs, "utf8");
    const lines = text.replace(/\r\n/g, "\n").split("\n");

    assert.match(lines[0], /English.*Русский.*简体中文.*Español/, `${name} line 1 must be language switcher`);
    assert.match(text, /^\[.+\]\(#.+\)\s+·\s+\[.+\]\(#.+\)/m, `${name} must include quick-nav anchor bar`);
    assert.match(text, /https:\/\/github\.com\/Avalon-27reg\/shipsense/);
    assert.match(text, /https:\/\/github\.com\/Avalon-27reg\/shipqueue/);
    assert.match(text, /https:\/\/github\.com\/Avalon-27reg\/ship-bench/);
    assert.match(text, /https:\/\/github\.com\/Avalon-27reg\/founder-mastery/);
    assert.match(text, /https:\/\/github\.com\/Avalon-27reg\/shipgraphic/);
    assert.match(text, /ShipBench/);
    assert.match(text, /Founder-Mastery/);
    assert.match(text, /ShipGraphic/);
    assert.match(text, /Local-Agent-Kit/);
    assert.match(text, /npx --yes github:Avalon-27reg\/local-agent-kit/);
    assert.doesNotMatch(text, /npx(?:\s+--yes)?\s+local-agent-kit\b/, `${name} must not advertise bare npx local-agent-kit`);

    if (name !== "README.ru.md") {
      const withoutSwitcher = lines.slice(1).join("\n");
      assert.doesNotMatch(withoutSwitcher, /[\u0400-\u04FF]/, `${name} body must contain 0 Cyrillic`);
    }

    const h1Count = (text.match(/^#\s+/gm) || []).length;
    const h2Count = (text.match(/^##\s+/gm) || []).length;
    const h3Count = (text.match(/^###\s+/gm) || []).length;
    const fenceCount = (text.match(/^```/gm) || []).length;
    const tableRowCount = (text.match(/^\s*\|.*\|\s*$/gm) || []).length;
    structureCounts.push({ name, h1Count, h2Count, h3Count, fenceCount, tableRowCount });
  }

  for (const item of structureCounts) {
    assert.equal(
      item.h1Count,
      structureCounts[0].h1Count,
      `${item.name} H1 count (${item.h1Count}) differs from README.md (${structureCounts[0].h1Count})`
    );
    assert.equal(
      item.h2Count,
      structureCounts[0].h2Count,
      `${item.name} H2 count (${item.h2Count}) differs from README.md (${structureCounts[0].h2Count})`
    );
    assert.equal(
      item.h3Count,
      structureCounts[0].h3Count,
      `${item.name} H3 count (${item.h3Count}) differs from README.md (${structureCounts[0].h3Count})`
    );
    assert.equal(
      item.fenceCount,
      structureCounts[0].fenceCount,
      `${item.name} code fence count (${item.fenceCount}) differs from README.md (${structureCounts[0].fenceCount})`
    );
    assert.equal(
      item.tableRowCount,
      structureCounts[0].tableRowCount,
      `${item.name} table row count (${item.tableRowCount}) differs from README.md (${structureCounts[0].tableRowCount})`
    );
  }
});

test("floor-guard --self-check and oss-hygiene-check pass on synthetic dictionary and enforce zero-deps policy", () => {
  const hygieneScript = path.join(REPO_ROOT, "scripts", "oss-hygiene-check.mjs");
  const floorScript = path.join(REPO_ROOT, "scripts", "floor-guard.mjs");
  const policyPath = path.join(REPO_ROOT, ".oss-policy.json");

  const selfCheck = spawnSync(process.execPath, [floorScript, "--self-check"], {
    cwd: ws.cwd,
    encoding: "utf8",
    env: buildIsolatedEnv(ws)
  });
  assert.equal(selfCheck.status, 0, `floor-guard --self-check failed: ${selfCheck.stderr}`);

  const synthRepo = path.join(ws.root, "synth-repo");
  fs.mkdirSync(synthRepo, { recursive: true });
  const env = buildIsolatedEnv(ws);
  spawnSync("git", ["init", "-q", "-b", "main"], { cwd: synthRepo, env });
  fs.copyFileSync(policyPath, path.join(synthRepo, ".oss-policy.json"));
  fs.writeFileSync(
    path.join(synthRepo, "package.json"),
    JSON.stringify({ name: "synth-lak", version: "1.0.0", license: "MIT", dependencies: {} }, null, 2),
    "utf8"
  );
  fs.writeFileSync(path.join(synthRepo, "index.mjs"), 'export const ok = "clean";\n', "utf8");
  spawnSync("git", ["add", "--", ".oss-policy.json", "package.json", "index.mjs"], { cwd: synthRepo, env });
  spawnSync("git", ["commit", "-qm", "init"], { cwd: synthRepo, env });

  const missingPriv = spawnSync(
    process.execPath,
    [hygieneScript, "--root", synthRepo, "--policy", ".oss-policy.json", "--require-private-patterns"],
    { cwd: synthRepo, encoding: "utf8", env }
  );
  assert.equal(missingPriv.status, 1);

  const privDir = path.join(ws.xdg, "shipsense");
  fs.mkdirSync(privDir, { recursive: true });
  fs.writeFileSync(path.join(privDir, "private-patterns.txt"), "SYNTHETIC_LOCAL_AGENT_KIT_MARKER\n", "utf8");

  const cleanRes = spawnSync(
    process.execPath,
    [hygieneScript, "--root", synthRepo, "--full-history", "--policy", ".oss-policy.json", "--require-private-patterns"],
    { cwd: synthRepo, encoding: "utf8", env }
  );
  assert.equal(cleanRes.status, 0, `Expected clean synthetic repo, got:\n${cleanRes.stderr}`);

  // Verify private LAN IPv4 detection
  const badIp = "192" + ".168.5.10";
  fs.writeFileSync(path.join(synthRepo, "leak-ip.txt"), `upstream=${badIp}\n`, "utf8");
  const dirtyIpRes = spawnSync(
    process.execPath,
    [hygieneScript, "--root", synthRepo, "--policy", ".oss-policy.json", "--require-private-patterns"],
    { cwd: synthRepo, encoding: "utf8", env }
  );
  assert.equal(dirtyIpRes.status, 1);
  fs.unlinkSync(path.join(synthRepo, "leak-ip.txt"));

  // Verify synthetic private pattern detection
  fs.writeFileSync(path.join(synthRepo, "leak.txt"), "leaked SYNTHETIC_LOCAL_AGENT_KIT_MARKER\n", "utf8");
  const dirtyRes = spawnSync(
    process.execPath,
    [hygieneScript, "--root", synthRepo, "--policy", ".oss-policy.json", "--require-private-patterns"],
    { cwd: synthRepo, encoding: "utf8", env }
  );
  assert.equal(dirtyRes.status, 1);
});
