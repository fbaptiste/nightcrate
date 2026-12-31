import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/observationTime.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { observationTimestamp } = await import("data:text/javascript," + encodeURIComponent(compiled));

assert.equal(observationTimestamp(true, ""), null);
assert.equal(observationTimestamp(false, ""), undefined);
assert.equal(observationTimestamp(false, "invalid"), undefined);
assert.equal(observationTimestamp(false, "2026-12-29T20:30"),
  new Date(2026, 11, 29, 20, 30).toISOString());
const page = await readFile("src/components/calculators/RaDecAltAzCalc.tsx", "utf8");
assert.ok(page.includes("observationTimestamp(useNow, debouncedManual)"));
assert.ok(page.includes("if (timestampIso === undefined)"));
console.log("observation time: ok");
