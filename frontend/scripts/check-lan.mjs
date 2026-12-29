import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";

const root = process.cwd();
const cache = path.join(root, "node_modules/.cache/lan-check");
await mkdir(cache, { recursive: true });

async function loadHelper(relativePath, outputName) {
  const source = await readFile(path.join(root, relativePath), "utf8");
  const output = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    fileName: relativePath,
  }).outputText;
  const target = path.join(cache, outputName);
  await writeFile(target, output);
  return import(pathToFileURL(target));
}

const names = await loadHelper("src/lib/deviceName.ts", "deviceName.mjs");
const startup = await loadHelper("src/lib/startup.ts", "startup.mjs");

assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) AppleWebKit Safari",
  5,
), "iPad");
assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit Safari",
  0,
), "Mac");
assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit Mobile Safari",
  5,
), "iPhone");
assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit Chrome Mobile Safari",
  5,
), "Android phone");
assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (Linux; Android 15; Pixel Tablet) AppleWebKit Chrome Safari",
  5,
), "Android tablet");
assert.equal(names.suggestedDeviceName(
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit Chrome Safari",
  0,
), "Windows PC");
for (const browser of ["SamsungBrowser/30.0 Chrome/143.0.0.0", "Chrome/143.0.0.0"]) {
  const ua = `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) ${browser} Safari/537.36`;
  assert.equal(names.suggestedDeviceName(ua, 5), "Android tablet");
  assert.equal(names.suggestedDeviceName(ua, 0), "Linux PC");
}
assert.equal(names.suggestedDeviceName("curl/8.0", 0), "Device");

const host = { state: "host", name: null };
const paired = { state: "paired", name: "iPad" };
const unpaired = { state: "not_paired", name: null };
const forgotten = { state: "forgotten", name: "iPad" };
const configured = { status: "ok", version: "0.56.0", db_configured: true, install_kind: "installed", raw_files: "available", workspace_problem: null };
const unconfigured = { ...configured, db_configured: false };
const problem = { ...configured, workspace_problem: { kind: "unreadable" } };

assert.equal(startup.startupView(undefined, undefined), "starting");
assert.equal(startup.startupView(configured, undefined), "starting");
assert.equal(startup.startupView(undefined, host), "starting");
assert.equal(startup.startupView({ status: "ok" }, unpaired), "pair");
assert.equal(startup.startupView({ status: "ok" }, forgotten), "pair");
assert.equal(startup.startupView(problem, host), "problem");
assert.equal(startup.startupView(problem, paired), "problem");
assert.equal(startup.startupView(unconfigured, host), "setup");
assert.equal(startup.startupView(unconfigured, paired), "setup");
assert.equal(startup.startupView(configured, host), "app");
assert.equal(startup.startupView(configured, paired), "app");

console.log("LAN helper checks passed.");
