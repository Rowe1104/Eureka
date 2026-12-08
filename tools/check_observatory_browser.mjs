// A new profile visits the live host without any browser or ARP credential.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const [address, output] = process.argv.slice(2);
const home = new URL("/", address);
assert.equal(home.protocol, "http:");
assert.equal(home.hostname, "127.0.0.1");
const profile = await mkdtemp(path.join(tmpdir(), "eureka-observatory-"));
const chrome = spawn(
  process.env.CHROME_BIN || "google-chrome",
  [
    "--headless",
    "--no-first-run",
    "--disable-background-networking",
    "--disable-sync",
    "--remote-debugging-port=0",
    "--user-data-dir=" + profile,
    "about:blank",
  ],
  { stdio: "ignore", windowsHide: true },
);
const closed = once(chrome, "close");
void closed.catch(() => {});
let socket;

async function waitFor(probe, label) {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    const ready = await probe();
    if (ready) return ready;
    await delay(150);
  }
  throw new Error("Timed out waiting for " + label);
}

try {
  await mkdir(output, { recursive: true });
  const port = await waitFor(async () => {
    try {
      return (
        await readFile(path.join(profile, "DevToolsActivePort"), "utf8")
      ).split("\n")[0];
    } catch (error) {
      if (error.code !== "ENOENT" || chrome.exitCode !== null) throw error;
      return null;
    }
  }, "Chromium startup");
  const pages = await (
    await fetch(`http://127.0.0.1:${port}/json/list`)
  ).json();
  socket = new WebSocket(
    pages.find((page) => page.type === "page").webSocketDebuggerUrl,
  );
  await once(socket, "open");
  let id = 0;
  const pending = new Map();
  socket.addEventListener("message", ({ data }) => {
    const body = JSON.parse(data);
    const command = pending.get(body.id);
    if (command) {
      pending.delete(body.id);
      if (body.error) command.reject(new Error(body.error.message));
      else command.resolve(body.result);
    }
  });
  function send(method, params = {}) {
    return new Promise((resolve, reject) => {
      pending.set(++id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });
  }
  async function inspect(expression) {
    const info = await send("Runtime.evaluate", {
      expression,
      returnByValue: true,
    });
    if (info.exceptionDetails) return null;
    return info.result.value;
  }
  async function screenshot(name, width, height, mobile) {
    await send("Emulation.setDeviceMetricsOverride", {
      width,
      height,
      mobile,
      deviceScaleFactor: 1,
    });
    await waitFor(
      () =>
        inspect(
          "document.querySelector('#live-title')?.getBoundingClientRect().bottom < innerHeight && " +
            "document.documentElement.scrollWidth <= innerWidth",
        ),
      name + " responsive layout",
    );
    const shot = await send("Page.captureScreenshot", { format: "png" });
    await writeFile(
      path.join(output, name + ".png"),
      Buffer.from(shot.data, "base64"),
    );
  }
  await send("Page.navigate", { url: home.href });
  await waitFor(
    () =>
      inspect(
        "document.querySelector('.live-connection')?.innerText.startsWith('Connected') && " +
          "document.querySelector('.path-overview') !== null && " +
          "!document.querySelector('.process-drawing') && " +
          "/^[0-9]+$/.test(document.querySelector('[data-agent-state=registered] dd')?.innerText ?? '')",
      ),
    "credential-free homepage",
  );
  await screenshot("observatory-desktop", 1440, 930, false);
  await screenshot("observatory-narrow", 390, 844, true);
  await send("Page.navigate", { url: new URL("/studio/knowledge", home).href });
  await waitFor(
    () =>
      inspect(
        "location.pathname === '/research/knowledge' && !document.querySelector('input[type=password]') && " +
          "document.querySelector('.display-asof') !== null",
      ),
    "anonymous knowledge deep link",
  );
  console.log(
    "Observatory browser verified the live homepage and legacy knowledge deep link",
  );
} finally {
  socket?.close();
  if (chrome.pid) {
    chrome.kill();
    await closed;
  }
  await rm(profile, { recursive: true, force: true, maxRetries: 4 });
}
