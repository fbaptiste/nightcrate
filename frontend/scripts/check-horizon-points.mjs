import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const load = async (path) => import("data:text/javascript," + encodeURIComponent(
  ts.transpileModule(await readFile(path, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText));
const { movePoint } = await load("src/lib/horizonPoints.ts");
const pts = (...a) => a.map(([azimuth_deg, altitude_deg]) => ({ azimuth_deg, altitude_deg }));
const at = (...a) => movePoint(...a).map((p) => [p.azimuth_deg, p.altitude_deg]);

// A free bearing is left alone.
assert.deepEqual(at(pts([10, 5], [20, 9]), 0, 12, 7, 10), [[12, 7], [20, 9]]);
// Landing on another point keeps both, on the side the point came from.
assert.deepEqual(at(pts([10, 5], [20, 9]), 0, 20, 7, 10), [[19.99, 7], [20, 9]]);
assert.deepEqual(at(pts([10, 5], [20, 9]), 1, 10, 7, 20), [[10, 5], [10.01, 7]]);
// The next slot can be taken too.
assert.deepEqual(at(pts([10, 5], [19.99, 1], [20, 9]), 0, 20, 7, 10), [[19.98, 7], [19.99, 1], [20, 9]]);
// Bearings stay from 0 to below 360.
assert.deepEqual(at(pts([0, 5], [350, 9]), 1, 0, 7, 350), [[0, 5], [0.01, 7]]);
assert.deepEqual(at(pts([0, 5], [359.99, 9], [100, 1]), 2, 359.99, 7, 100), [[0, 5], [359.98, 7], [359.99, 9]]);
// Changing only the height never moves the bearing.
assert.deepEqual(at(pts([10, 5], [20, 9]), 0, 10, 40, 10), [[10, 40], [20, 9]]);

const editor = await readFile("src/components/locations/HorizonEditor.tsx", "utf8");
assert.equal(editor.match(/commit\(movePoint\(/g)?.length, 2);

const { formatUtcStampDate } = await load("src/lib/utcStampDate.ts");
assert.equal(formatUtcStampDate("2026-12-30 06:50:00", "America/Phoenix"), "29 Dec 2026");
assert.equal(formatUtcStampDate("2026-12-30T06:50:00Z", "America/Phoenix"), "29 Dec 2026");
assert.equal(formatUtcStampDate("2026-12-29 15:30:00", "Asia/Tokyo"), "30 Dec 2026");
const sessions = await readFile("src/components/projects/ProjectSessionsTab.tsx", "utf8");
assert.ok(sessions.includes("formatUtcStampDate(lastDerived)"));
console.log("horizon points and build dates: ok");
