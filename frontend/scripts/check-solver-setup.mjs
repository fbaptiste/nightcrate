import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/nativeSolverSetup.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { nativeSolverSetup } = await import("data:text/javascript," + encodeURIComponent(compiled));

const installed = { installed: {}, ranges: [] };
assert.equal(nativeSolverSetup(undefined, false), "checking");
assert.equal(nativeSolverSetup({ ...installed, installed: null }, true), "download");
assert.equal(nativeSolverSetup(installed, false), "range");
assert.equal(nativeSolverSetup(installed, true), "ready");
assert.equal(nativeSolverSetup({ ...installed, ranges: [{ state: "building" }] }, false), "range");
assert.equal(nativeSolverSetup({ ...installed, ranges: [{ state: "built" }] }, false), "ready");
const panel = await readFile("src/components/plate-solve/PlateSolvePanel.tsx", "utf8");
const summary = await readFile("src/components/plate-solve/PlateSolvePanelStates.tsx", "utf8");
assert.ok(panel.includes("nativeSolverSetup(starCatalog.data, appliedHasPosition)"));
assert.ok(panel.includes("nativeSetup={nativeSetup}"));
assert.ok(summary.includes('nativeSetup === "range"'));
assert.ok(summary.includes("Build a field range"));
assert.ok(summary.includes('nativeSetup === "download"'));
console.log("solver setup: ok");
