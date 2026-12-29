import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";

const root = process.cwd();
const cache = path.join(root, "node_modules/.cache/workspace-check");
await mkdir(cache, { recursive: true });
const source = await readFile(path.join(root, "src/lib/workspaceIdentity.ts"), "utf8");
const output = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  fileName: "workspaceIdentity.ts",
}).outputText;
await writeFile(path.join(cache, "workspaceIdentity.mjs"), output);

const storage = new Map();
globalThis.sessionStorage = {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: (key) => storage.delete(key),
};

const workspace = await import(
  pathToFileURL(path.join(cache, "workspaceIdentity.mjs"))
);

assert.equal(workspace.knownIdentity(), null);
assert.equal(workspace.withWorkspaceId("/api/x"), "/api/x");
workspace.noteIdentity("ID");
workspace.noteIdentity("OTHER");
assert.equal(workspace.knownIdentity(), "ID");
assert.equal(workspace.withWorkspaceId("/api/x?a=1"), "/api/x?a=1&wsid=ID");
assert.equal(workspace.withWorkspaceId("/api/x"), "/api/x?wsid=ID");

sessionStorage.setItem(workspace.CHANGED_KEY, "Archive");
assert.equal(workspace.takeChangedNotice(), "Archive");
assert.equal(workspace.takeChangedNotice(), null);

console.log("Workspace identity checks passed.");
