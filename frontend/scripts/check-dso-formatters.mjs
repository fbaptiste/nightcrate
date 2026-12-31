import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/dsoFormatters.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { formatRa, formatDec } = await import("data:text/javascript," + encodeURIComponent(compiled));

assert.equal(formatDec(12.99999), "+13° 00′ 00″");
assert.equal(formatDec(-89.99999), "-90° 00′ 00″");
assert.equal(formatDec(12.5 - 0.1 / 3600), "+12° 30′ 00″");
assert.equal(formatDec(-12.345), "-12° 20′ 42″");
assert.equal(formatRa(15 - 0.01 / 240), "01h 00m 00.0s");
assert.equal(formatRa(360 - 0.01 / 240), "00h 00m 00.0s");
assert.equal(formatRa(15 * (2 + 1 / 60) - 0.01 / 240), "02h 01m 00.0s");
assert.equal(formatRa(15.5), "01h 02m 00.0s");
assert.equal(formatRa(0.01), "00h 00m 02.4s");
assert.equal(formatRa(null), "—");
assert.equal(formatDec(null), "—");
console.log("DSO coordinates: ok");
