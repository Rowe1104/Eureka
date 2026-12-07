// Real Chromium navigation against a loopback private host. Read the access code only from stdin.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const [address, output, expectedSha, pr, mode, expectedFile, ...extra] =
  process.argv.slice(2);
assert(
  !extra.length &&
    ((!expectedSha && !pr) ||
      (/^[0-9a-f]{40}$/.test(expectedSha) && /^[1-9][0-9]*$/.test(pr))),
);
assert(
  (!mode && !expectedFile) || (mode === "--foundation" && pr && expectedFile),
);
function operatorStatus() {
  const script = fileURLToPath(
    new URL("./private_preview.py", import.meta.url),
  );
  const status = JSON.parse(
    execFileSync("python3", [script, "status", "--pr", pr], {
      encoding: "utf8",
    }),
  );
  assert.equal(status.pr, Number(pr));
  assert.equal(status.tested_candidate_sha, expectedSha);
  assert.equal(status.url, address);
  assert.equal(status.data_type, "synthetic");
  assert.equal(status.freshness, "current");
  if (mode === "--foundation") assert.equal(status.work_package, "WP-01");
  return status;
}
const url = new URL(address);
assert(
  url.protocol === "http:" &&
    url.hostname === "127.0.0.1" &&
    url.pathname === "/studio",
);
const operator = pr ? operatorStatus() : null;
let code = "";
for await (const chunk of process.stdin) code += chunk;
assert(code.trim().length > 0 && code.trim().length <= 2048);
const profile = await mkdtemp(path.join(os.tmpdir(), "eureka-browser-"));
const browser = spawn(
  process.env.CHROME_BIN || "google-chrome",
  [
    "--headless",
    "--no-first-run",
    "--disable-background-networking",
    "--disable-sync",
    "--remote-debugging-port=0",
    "--window-size=1450,1080",
    "--lang=en-US",
    "--user-data-dir=" + profile,
    "about:blank",
  ],
  { stdio: "ignore", windowsHide: true },
);
const closed = once(browser, "close");
let socket;
async function until(fn, label, timeout = 40000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const value = await fn();
    if (value) return value;
    await delay(150);
  }
  throw new Error("Timed out waiting for " + label);
}
try {
  const port = await until(async () => {
    try {
      return (
        await readFile(path.join(profile, "DevToolsActivePort"), "utf8")
      ).split("\n")[0];
    } catch (e) {
      if (e.code !== "ENOENT") throw e;
      return false;
    }
  }, "Chromium startup");
  const targets = await (
    await fetch("http://127.0.0.1:" + port + "/json/list")
  ).json();
  socket = new WebSocket(
    targets.find((t) => t.type === "page").webSocketDebuggerUrl,
  );
  await once(socket, "open");
  let seq = 0,
    entry,
    operations;
  const observed = new Set();
  const finalRequests = new Set();
  let navigationComplete = false,
    finalEntry;
  const statuses = [];
  let responseReadErrors = 0;
  const exposedBuildFields = new Set();
  const pending = new Map();
  socket.addEventListener("message", ({ data }) => {
    const msg = JSON.parse(data);
    if (
      navigationComplete &&
      msg.method === "Network.requestWillBeSent" &&
      msg.params.request.url === url.origin + "/workspace" &&
      msg.params.request.method === "POST"
    ) {
      finalRequests.add(msg.params.requestId);
    }
    if (
      msg.method === "Network.responseReceived" &&
      msg.params.response.url === url.origin + "/workspace"
    ) {
      observed.add(msg.params.requestId);
      statuses.push(msg.params.response.status);
    }
    if (
      msg.method === "Network.loadingFinished" &&
      observed.delete(msg.params.requestId)
    ) {
      send("Network.getResponseBody", { requestId: msg.params.requestId })
        .then(({ body }) => {
          const row = JSON.parse(body);
          if (operator) {
            for (const key of [
              "source_head_sha",
              "base_sha",
              "tested_candidate_sha",
              "runtime_image",
              "web_image",
            ]) {
              if (body.includes(operator[key]) || Object.hasOwn(row, key))
                exposedBuildFields.add(key);
            }
          }
          if (row.project_id && row.identity) entry = row;
          if (
            finalRequests.delete(msg.params.requestId) &&
            row.project_id &&
            row.identity
          )
            finalEntry = row;
          if (
            typeof row.projection_ref === "string" &&
            row.ready_count !== undefined
          )
            operations = row;
        })
        .catch(() => {
          responseReadErrors += 1;
        });
    }
    if (pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error)
        reject(new Error("Chromium command failed: " + msg.error.code));
      else resolve(msg.result);
    }
  });
  function send(method, params = {}) {
    const id = ++seq;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });
  }
  async function inspect(expression) {
    const r = await send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (r.exceptionDetails) throw new Error("Browser assertion script failed");
    return r.result.value;
  }
  await send("Page.enable");
  await send("Network.enable");
  await send("Page.navigate", { url: address });
  await until(
    () =>
      inspect(
        'document.readyState === "complete" && document.querySelector("input[name=access]") !== null',
      ),
    "private login",
  );
  async function login(text) {
    await inspect('document.querySelector("input[name=access]").focus()');
    await send("Input.insertText", { text });
    await inspect('document.querySelector("form").requestSubmit()');
  }
  await login(code.trim());
  code = "";
  try {
    await until(
      () =>
        entry &&
        inspect(
          'document.querySelector(".studio .byline")?.innerText.includes(' +
            JSON.stringify(entry.project_id) +
            ")",
        ),
      "authorized project",
    );
    await inspect('document.querySelector("[data-group=operations]").click()');
    await until(
      () =>
        operations &&
        inspect(
          'document.querySelector(".studio .notice")?.innerText.includes(' +
            JSON.stringify(operations.projection_ref) +
            ') && document.querySelector(".metrics strong")?.innerText === ' +
            JSON.stringify(String(operations.ready_count)),
        ),
      "live operations projection",
    );
  } catch (error) {
    const state = await inspect(
      '({path:location.pathname,heading:document.querySelector("main h1")?.textContent,alert:document.querySelector("[role=alert]")?.textContent,hasStudio:!!document.querySelector(".studio"),visibility:document.visibilityState})',
    );
    console.error(
      JSON.stringify({
        state,
        workspaceHttp: statuses,
        responseReadErrors,
        entryReceived: Boolean(entry),
        operationsReceived: Boolean(operations),
      }),
    );
    throw error;
  }
  const report = {
    operator,
    project: entry.project_id,
    projection: operations.projection_ref,
    ready_count: operations.ready_count,
  };
  async function checkResearchEntry(row) {
    for (const field of [
      "preview",
      "pr",
      "source_head_sha",
      "base_sha",
      "tested_candidate_sha",
      "runtime_image",
      "web_image",
      "run_id",
      "work_package",
      "freshness",
    ])
      assert(!Object.hasOwn(row, field), field);
    if (operator) {
      assert.equal(row.data_type, "synthetic");
      assert.equal(row.project_id, operator.project);
      const text = await inspect("document.body.innerText");
      assert(text.includes("Synthetic data"));
      assert(!/PR #|Tested candidate|Runtime image ID/.test(text));
      for (const key of [
        "source_head_sha",
        "base_sha",
        "tested_candidate_sha",
        "runtime_image",
        "web_image",
      ])
        assert(!text.includes(operator[key]), key);
    }
  }
  await checkResearchEntry(entry);
  await mkdir(output, { recursive: true });
  const shot = await send("Page.captureScreenshot", {
    format: "png",
    captureBeyondViewport: false,
  });
  await writeFile(
    path.join(output, "studio.png"),
    Buffer.from(shot.data, "base64"),
  );
  if (mode === "--foundation") {
    const { checkFoundation, verifyFoundationEntry } =
      await import("./check_foundation_browser.mjs");
    const expected = JSON.parse(await readFile(expectedFile, "utf8"));
    assert.equal(expected.tested_candidate_sha, expectedSha);
    assert.equal(expected.project_id, report.project);
    verifyFoundationEntry(entry, expected);
    report.foundation = await checkFoundation({
      expected,
      output,
      inspect,
      send,
      until,
    });
    // Wait for Studio's own authenticated periodic entry request started after the last click.
    navigationComplete = true;
    await until(() => finalEntry, "fresh entry after foundation navigation");
    verifyFoundationEntry(finalEntry, expected);
    await checkResearchEntry(finalEntry);
  }
  await inspect('document.querySelector(".byline button").click()');
  await until(
    () =>
      inspect(
        '!document.querySelector(".studio") && !!document.querySelector("input[name=access]")',
      ),
    "logout",
  );
  const signedOutDocument = await inspect("performance.timeOrigin");
  await send("Page.reload");
  await until(
    () =>
      inspect(
        "performance.timeOrigin > " +
          JSON.stringify(signedOutDocument) +
          ' && document.readyState === "complete" && !document.querySelector(".studio") && !!document.querySelector("input[name=access]")',
      ),
    "signed-out reload",
  );
  await login("invalid-synthetic-browser-code");
  await until(
    () =>
      inspect(
        '!!document.querySelector("form + [role=alert]") && !document.querySelector(".studio")',
      ),
    "credential denial",
  );
  if (operator) {
    assert.equal(responseReadErrors, 0);
    assert.deepEqual([...exposedBuildFields], []);
    assert.deepEqual(operatorStatus(), operator);
  }
  const version = await send("Browser.getVersion");
  await writeFile(
    path.join(output, "browser.json"),
    JSON.stringify(
      {
        ...report,
        browser: version.product,
        logout: true,
        signed_out_reload: true,
        invalid_code_denied: true,
      },
      null,
      2,
    ) + "\n",
  );
} finally {
  socket?.close();
  browser.kill();
  await closed;
  await rm(profile, {
    recursive: true,
    force: true,
    maxRetries: 4,
    retryDelay: 150,
  });
}
