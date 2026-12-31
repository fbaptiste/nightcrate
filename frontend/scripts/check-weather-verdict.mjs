import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/weatherVerdict.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { buildClock, cellsFor, cloudAgreementText, reasonText } = await import("data:text/javascript," + encodeURIComponent(compiled));

assert.match(reasonText({code:"no_window", value:1.98, limit:2}, "metric"), /longest is 1.98 h/);
assert.equal(cloudAgreementText("uncertain"), "Cloud forecasts agree on the session result");
assert.equal(cloudAgreementText("majority"), "Cloud forecasts agree hour by hour");
console.log("cloud agreement: ok");

const night = (start, end, times) => ({
  gear_out_start: start,
  gear_out_end: end,
  hours: times.map(time => ({ time: `2026-11-01T${time}` })),
});
const early = night("20:00", "22:00", ["18:00", "19:00", "20:00", "21:00"]);
const late = night("23:00", "01:00", ["23:00", "00:00", "01:00", "01:00", "02:00"]);
const clock = buildClock([early, late]);
assert.deepEqual(clock.map(column => column.hour), [18, 19, 20, 21, 22, 23, 0, 1, 2]);
assert.deepEqual(cellsFor(early, clock).flat(), early.hours);
assert.deepEqual(cellsFor(late, clock).flat(), late.hours);
assert.equal(cellsFor(late, clock)[7].length, 2);
assert.deepEqual(buildClock([night("20:30", "22:30", [])]).map(c => c.hour), [20, 21, 22]);
assert.deepEqual(buildClock([night("20:00", "22:00", ["19:30", "20:30"])]).map(c => c.time), ["19:30", "20:30"]);
console.log("weather clock: ok");
