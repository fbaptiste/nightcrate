import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/horizonPolyline.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { buildDisplayPolyline, editableBearing, chartBearing } = await import("data:text/javascript," + encodeURIComponent(compiled));

assert.equal(chartBearing(74.9), 74.9);
assert.equal(chartBearing(359.99), 0);
for (const bearing of [359.995, 359.99875, 10.000125, 0.005, 0]) {
  assert.equal(Number(editableBearing(bearing)), bearing);
}

const profile = (...points) => buildDisplayPolyline(points.map(([azimuth_deg, altitude_deg]) => ({
  azimuth_deg, altitude_deg,
})));

assert.deepEqual(profile([0, 0], [90, 30]), [[-180, 20], [0, 0], [90, 30], [180, 20]]);
assert.deepEqual(profile([270, 30], [0, 0]), [[-180, 20], [-90, 30], [0, 0], [180, 20]]);
assert.deepEqual(profile([350, 10], [190, 26]), [[-180, 25.2], [-170, 26], [-10, 10], [180, 25.2]]);
assert.deepEqual(profile([350, 10], [10, 30]), [[-180, 20], [-10, 10], [10, 30], [180, 20]]);
assert.deepEqual(profile([90, 5], [180, 17]), [[-180, 17], [90, 5], [180, 17]]);
console.log("horizon polyline: ok");
