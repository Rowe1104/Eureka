// Real Chromium navigation against a loopback private host. Read the access code only from stdin.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const [address, output, expectedSha] = process.argv.slice(2);
const url = new URL(address);
assert(url.protocol === "http:" && url.hostname === "127.0.0.1" && url.pathname === "/studio");
let code = "";
for await (const chunk of process.stdin) code += chunk;
assert(code.trim().length > 0);
const profile = await mkdtemp(path.join(os.tmpdir(), "eureka-browser-"));
const browser = spawn(process.env.CHROME_BIN || "google-chrome", [
  "--headless", "--no-first-run", "--disable-background-networking", "--disable-sync",
  "--remote-debugging-port=0", "--window-size=1450,1080", "--lang=en-US", "--user-data-dir=" + profile, "about:blank",
], { stdio: "ignore", windowsHide: true });
const closed = once(browser, "close");
let socket;
async function until(fn, label) {
  const deadline = Date.now() + 40000;
  while (Date.now() < deadline) {
    const value = await fn();
    if (value) return value;
    await delay(150);
  }
  throw new Error("Timed out waiting for " + label);
}
try {
  const port = await until(async () => {
    try { return (await readFile(path.join(profile, "DevToolsActivePort"), "utf8")).split("\n")[0]; }
    catch (e) { if (e.code !== "ENOENT") throw e; return false; }
  }, "Chromium startup");
  const targets = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json();
  socket = new WebSocket(targets.find(t => t.type === "page").webSocketDebuggerUrl);
  await once(socket, "open");
  let seq = 0;
  const pending = new Map();
  socket.addEventListener("message", ({data}) => {
    const msg = JSON.parse(data);
    if (pending.has(msg.id)) {
      const {resolve,reject} = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error("Chromium command failed: " + msg.error.code)); else resolve(msg.result);
    }
  });
  function send(method, params = {}) {
    const id = ++seq;
    return new Promise((resolve,reject) => {
      pending.set(id,{resolve,reject});
      socket.send(JSON.stringify({id,method,params}));
    });
  }
  async function inspect(expression) {
    const r = await send("Runtime.evaluate", {expression,returnByValue:true,awaitPromise:true});
    if (r.exceptionDetails) throw new Error("Browser assertion script failed");
    return r.result.value;
  }
  // Observe the genuine same-origin read responses without collecting credentials or response bodies in artifacts.
  await send("Page.addScriptToEvaluateOnNewDocument", {source: `
    const original = window.fetch;
    window.fetch = async (...args) => {
      const response = await original(...args);
      if (args[0] === "/workspace" && response.ok) {
        const view = JSON.parse(args[1].body).view;
        if (view === "operations" || view === "entry") window["check_" + view] = await response.clone().json();
      }
      return response;
    };
  `});
  await send("Page.navigate", {url:address});
  await until(() => inspect('document.readyState === "complete" && document.querySelector("input[name=access]") !== null'), "private login");
  async function login(text) {
    await inspect('document.querySelector("input[name=access]").focus()');
    await send("Input.insertText",{text});
    await inspect('document.querySelector("form").requestSubmit()');
  }
  await login(code.trim());
  code = "";
  await until(() => inspect('document.querySelector(".studio .byline")?.innerText.includes(window.check_entry?.project_id)'), "authorized project");
  await inspect('document.querySelector("[data-group=operations]").click()');
  await until(() => inspect('window.check_operations && document.querySelector(".studio .notice")?.innerText.includes(window.check_operations.projection_ref) && document.querySelector(".metrics strong")?.innerText === String(window.check_operations.ready_count)'), "live operations projection");
  const report = await inspect('({project:check_entry.project_id, projection:check_operations.projection_ref, ready_count:check_operations.ready_count, preview:check_entry.preview ?? null})');
  if (expectedSha) {
    assert.equal(report.preview?.tested_candidate_sha, expectedSha);
    assert.equal(report.preview.data_type,"synthetic");
    assert(await inspect('document.querySelector(".preview-build")?.innerText.includes(window.check_entry.preview.tested_candidate_sha)'));
  }
  await mkdir(output, {recursive:true});
  const shot = await send("Page.captureScreenshot",{format:"png",captureBeyondViewport:false});
  await writeFile(path.join(output,"studio.png"), Buffer.from(shot.data,"base64"));
  await inspect('document.querySelector(".byline button").click()');
  await until(() => inspect('!document.querySelector(".studio") && !!document.querySelector("input[name=access]")'), "logout");
  await send("Page.reload");
  await until(() => inspect('!document.querySelector(".studio") && !!document.querySelector("input[name=access]")'), "signed-out reload");
  await login("invalid-synthetic-browser-code");
  await until(() => inspect('!!document.querySelector("form + [role=alert]") && !document.querySelector(".studio")'), "credential denial");
  const version = await send("Browser.getVersion");
  await writeFile(path.join(output,"browser.json"), JSON.stringify({...report, browser:version.product, logout:true, signed_out_reload:true, invalid_code_denied:true},null,2)+"\n");
} finally {
  socket?.close();
  browser.kill();
  await closed;
  await rm(profile, {recursive:true,force:true,maxRetries:4,retryDelay:150});
}
