import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

// Run the component effects with a previous answer and a rejected request.
for (const [name, input, fetcher] of [
  ["PixelScale", "parsed", "fetchPixelScale"],
  ["FieldOfView", "request", "fetchFov"],
  ["FileSize", "parsed", "fetchFileSize"],
  ["Airmass", "parsedAltitude", "fetchAirmass"],
]) {
  const source = await readFile(`src/components/calculators/${name}Calc.tsx`, "utf8");
  const effect = source.match(/useEffect\(\(\) => \{([\s\S]*?)\n  \}, \[/)[1];
  const run = new Function(input, fetcher, "dBitDepth", "setResponse", "setError", effect);
  for (const value of [null, {}]) {
    let response = "previous answer";
    let error = null;
    run(value, async () => { throw new Error("invalid"); }, 16,
      next => { response = next; }, next => { error = next; });
    await Promise.resolve();
    await Promise.resolve();
    assert.ok(error, name);
    assert.equal(response, null, name);
  }
}
const airmass = await readFile("src/components/calculators/AirmassCalc.tsx", "utf8");
const effect = airmass.match(/useEffect\(\(\) => \{([\s\S]*?)\n  \}, \[/)[1];
const runAirmass = new Function(
  "parsedAltitude", "fetchAirmass", "setResponse", "setError", "setReferenceTable", effect,
);
const rows = [{ altitude_deg: 30, airmass: 1.994 }];
let response = null;
let referenceTable = null;
for (const altitude of [30, null, 45]) {
  runAirmass(altitude, async () => {
    if (altitude === 45) throw new Error("failed");
    return { airmass: 1.994, reference_table: rows };
  }, next => { response = next; }, () => {}, next => { referenceTable = next; });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(response?.airmass, altitude === 30 ? 1.994 : undefined);
  assert.deepEqual(referenceTable, rows);
}
assert.ok(airmass.includes("referenceTable?.map("));
assert.ok(airmass.includes("referenceTable === null"));
console.log("calculator errors: ok");
