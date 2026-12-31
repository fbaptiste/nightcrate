import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const help = await readFile("src/components/calculators/LatLongCalc.tsx", "utf8");
assert.doesNotMatch(help, /override any leading sign/);
assert.match(help, /Negative values conflict with N and E/);
assert.match(help, /-33 N/);
console.log("latitude and longitude help: ok");
