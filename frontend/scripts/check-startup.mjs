import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";

process.env.TZ = "America/New_York";

const root = process.cwd();
const cache = path.join(root, "node_modules/.cache/startup-check");
await mkdir(cache, { recursive: true });

const source = await readFile(path.join(root, "src/lib/startup.ts"), "utf8");
const output = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  fileName: "startup.ts",
}).outputText;
await writeFile(path.join(cache, "startup.mjs"), output);

const startup = await import(pathToFileURL(path.join(cache, "startup.mjs")));
const indexHtml = await readFile(path.join(root, "index.html"), "utf8");

assert.equal(startup.healthRetryDelay(0), 300);
assert.equal(startup.healthRetryDelay(199), 300);
assert.equal(startup.healthRetryDelay(200), 1000);
assert.equal(
  startup.todayIso(new Date(2026, 10, 22, 23, 30)),
  "2026-11-22",
);

const rootTag = indexHtml.match(/<div id="root"[^>]*>/)?.[0];
assert.equal(rootTag, '<div id="root">');
assert.match(indexHtml, /<div id="root">\s*<div id="startup-frame"/);
assert.doesNotMatch(indexHtml, /#root\s*\{/);

console.log("Startup helper checks passed.");
