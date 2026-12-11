// Runs the compiled OpenCode plugin against a fake `shapa` and checks that it blocks everything but an allow.
// The plugin path comes in SHAPA_TEST_PLUGIN (tests/test_compile_harnesses.py compiles it first).
import { test } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const { ShapaGuard } = await import(pathToFileURL(process.env.SHAPA_TEST_PLUGIN).href);

function fakeShapa(script) {
  const dir = mkdtempSync(join(tmpdir(), "fake-shapa-"));
  const file = join(dir, "shapa");
  writeFileSync(file, `#!/bin/sh\n${script}\n`);
  chmodSync(file, 0o755);
  return dir;
}

async function call(script, tool = "bash", args = { command: "ls" }) {
  const dir = fakeShapa(script);
  const before = process.env.PATH;
  process.env.PATH = `${dir}:${before}`;
  try {
    const hooks = await ShapaGuard({ directory: "/work/repo" });
    await hooks["tool.execute.before"]({ tool, sessionID: "s1" }, { args });
  } finally {
    process.env.PATH = before;
  }
}

test("the plugin exports one hook table with tool.execute.before", async () => {
  const hooks = await ShapaGuard({ directory: "/work/repo" });
  assert.deepEqual(Object.keys(hooks), ["tool.execute.before"]);
});

test("an allow (exit 0) lets the call through", async () => {
  await call("cat >/dev/null; exit 0");
});

test("the call is posted as tool, args and cwd on stdin, to the opencode hook", async () => {
  const log = join(mkdtempSync(join(tmpdir(), "post-")), "in.json");
  await call(`echo "$@" > ${log}.args; cat > ${log}; exit 0`, "write", { filePath: "a.txt" });
  const posted = JSON.parse(readFileSync(log, "utf8"));
  assert.equal(posted.tool, "write");
  assert.deepEqual(posted.args, { filePath: "a.txt" });
  assert.equal(posted.cwd, "/work/repo");
  assert.equal(readFileSync(`${log}.args`, "utf8").trim(), "hook pretool --harness opencode");
});

test("a deny (exit 2) throws with the reason from the hook", async () => {
  await assert.rejects(
    call(`cat >/dev/null; echo '{"decision":"deny","reason":"shapa guard: no"}'; echo 'shapa guard: no' >&2; exit 2`),
    /shapa guard: no/,
  );
});

test("any other non-zero exit blocks too", async () => {
  await assert.rejects(call("cat >/dev/null; echo oops >&2; exit 1"), /refused/);
});

test("a hook that is not there blocks", async () => {
  const before = process.env.PATH;
  process.env.PATH = "/nonexistent";
  try {
    const hooks = await ShapaGuard({ directory: "/work/repo" });
    await assert.rejects(hooks["tool.execute.before"]({ tool: "bash" }, { args: {} }), /refused/);
  } finally {
    process.env.PATH = before;
  }
});

test("a hook that does not answer in time blocks", async () => {
  process.env.SHAPA_GUARD_TIMEOUT_MS = "300";
  try {
    await assert.rejects(call("sleep 5"), /refused/);
  } finally {
    delete process.env.SHAPA_GUARD_TIMEOUT_MS;
  }
});

test("a reason with control characters comes out as one clean line", async () => {
  await assert.rejects(call(`cat >/dev/null; printf 'bad\\033[31m reason\\nsecond' >&2; exit 2`), (e) => {
    assert.ok(!/[\x00-\x08\x0b-\x1f]/.test(e.message));
    return /bad/.test(e.message);
  });
});

// --- the policy files: an edit tool never reaches them, whatever the guard says --------------------------------------

import { mkdirSync, symlinkSync } from "node:fs";

for (const [tool, args] of [
  ["edit", { filePath: "/work/repo/.shapa/shapa.toml" }],
  ["write", { filePath: "svc/.shapa.toml" }],
  ["write", { file_path: "/work/repo/.shapa/AGENTS.md" }],
  ["multiedit", { path: "/work/repo/sub/../.claude/settings.json" }],
  ["patch", { filePath: "/work/repo/opencode.json" }],
]) {
  test(`${tool} of ${JSON.stringify(args)} is refused even when the guard allows it`, async () => {
    await assert.rejects(call("cat >/dev/null; exit 0", tool, args), /policy|settings/);
  });
}

test("a link to a policy file is judged by where it leads", async () => {
  const dir = mkdtempSync(join(tmpdir(), "link-"));
  mkdirSync(join(dir, ".shapa"));
  writeFileSync(join(dir, ".shapa", "shapa.toml"), "");
  symlinkSync(join(dir, ".shapa", "shapa.toml"), join(dir, "innocent.txt"));
  await assert.rejects(call("cat >/dev/null; exit 0", "write", { filePath: join(dir, "innocent.txt") }), /policy|settings/);
});

test("an ordinary file still goes to the guard and is let through when it allows", async () => {
  await call("cat >/dev/null; exit 0", "write", { filePath: "/work/repo/src/main.ts" });
  await assert.rejects(call("cat >/dev/null; exit 2", "write", { filePath: "/work/repo/src/main.ts" }), /refused/);
});

test("a read of a policy file is not an edit", async () => {
  await call("cat >/dev/null; exit 0", "read", { filePath: "/work/repo/.shapa/shapa.toml" });
});

for (const filePath of [
  "/work/repo/.opencode/plugin/shapa-guard.js",
  "/work/repo/.git/hooks/pre-commit",
  "/work/repo/.git/config",
]) {
  test(`a write to ${filePath} is refused even when the guard allows it`, async () => {
    await assert.rejects(call("cat >/dev/null; exit 0", "write", { filePath }), /policy|settings/);
  });
}

test("the rest of .git is not protected, a commit has to write the index", async () => {
  await call("cat >/dev/null; exit 0", "write", { filePath: "/work/repo/.git/index" });
});
