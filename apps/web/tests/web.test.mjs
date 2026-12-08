import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { statSync } from "node:fs";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { URL } from "node:url";

async function checkWebEntry(t, mode) {
  const server = spawn(
    process.execPath,
    ["scripts/next.mjs", mode, "--hostname", "127.0.0.1", "--port", "0"],
    { stdio: ["ignore", "pipe", "inherit"] },
  );
  const exited = once(server, "exit");
  const output = createInterface({ input: server.stdout });
  t.after(async () => {
    output.close();
    server.kill();
    await exited;
  });

  const started = new Promise((resolve) => {
    output.on("line", (line) => {
      const address = line.match(/http:\/\/127\.0\.0\.1:\d+/);
      if (address) resolve(address[0]);
    });
  });
  const origin = await Promise.race([
    started,
    exited.then(([code]) => {
      throw new Error(`Next.js exited during startup with status ${code}`);
    }),
    new Promise((_, reject) => {
      const timer = setTimeout(
        () => reject(new Error("Next.js startup timed out")),
        15_000,
      );
      timer.unref();
    }),
  ]);
  const home = await fetch(origin, { signal: AbortSignal.timeout(15_000) });
  assert.equal(home.status, 200);
  assert.match(await home.text(), /<h1>Eureka<\/h1>/);
  const ref = "4b7a9e9e-e244-4f8b-a357-735298e9a74a";
  for (const route of [
    "explore",
    "discoveries",
    "research",
    "methods",
    "network",
    "participate",
    "about",
    "research/projects",
    "research/knowledge",
    "research/foundation",
    "research/methods",
    `research/receipts/${ref}`,
    `research/budget/${ref}`,
  ]) {
    const page = await fetch(`${origin}/${route}`);
    assert.equal(page.status, 200, route);
    const html = await page.text();
    assert.match(html, /id="main-content"/);
    assert.doesNotMatch(html, /type="password"/, route);
  }
  for (const [old, next] of [
    ["studio", "research"],
    ["studio/knowledge", "research/knowledge"],
    ["studio/methods", "research/methods"],
    ["studio/research_foundation", "research/foundation"],
    [`studio/knowledge/${ref}`, `research/knowledge/${ref}`],
  ]) {
    const response = await fetch(`${origin}/${old}`, { redirect: "manual" });
    assert.equal(response.status, 308, old);
    assert.equal(response.headers.get("location"), "/" + next, old);
  }
  const display = await fetch(origin + "/display");
  assert.equal(display.status, 503);
  assert.match(display.headers.get("cache-control"), /no-store/);
  const mutation = await fetch(origin + "/display", { method: "POST" });
  assert.equal(mutation.status, 405);
  for (const [source, credential, status] of [
    [origin.replace("http:", "https:"), "Bearer test-only", 403],
    [origin, "", 401],
  ]) {
    const denied = await fetch(`${origin}/workspace`, {
      method: "POST",
      headers: {
        Origin: source,
        Authorization: credential,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ view: "entry" }),
    });
    assert.equal(denied.status, status);
    assert.match(denied.headers.get("cache-control"), /no-store/);
  }
  const missing = await fetch(`${origin}/missing`, {
    signal: AbortSignal.timeout(5000),
  });
  assert.equal(missing.status, 404);
}

test("built Web entry serves the home page and returns 404 for unknown routes", async (t) => {
  await checkWebEntry(t, "start");
});

test("development Web entry starts its server and serves the same routes", async (t) => {
  const agentRules = new URL("../AGENTS.md", import.meta.url);
  const before = statSync(agentRules, { throwIfNoEntry: false })?.mtimeMs;
  await checkWebEntry(t, "dev");
  assert.equal(
    statSync(agentRules, { throwIfNoEntry: false })?.mtimeMs,
    before,
  );
});
