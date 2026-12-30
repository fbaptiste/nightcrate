import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile("src/components/settings/PlannerScoringSection.tsx", "utf8");
const slider = source.match(/<Slider\s+size="small"\s+value=\{settings\.scoring_frame_fit_ideal_coverage_pct\}([^]*?)onChange/)[1];
const [min, max, step] = [...slider.matchAll(/(?:min|max|step)=\{(\d+)\}/g)].map(m => Number(m[1]));
assert.equal(min, 1);
assert.equal(max, 500);
assert.equal((55 - min) % step, 0);
for (let saved = min; saved <= max; saved++) {
  assert.equal((saved - min) % step, 0);
}
assert.ok(source.includes("Frame-fit ideal coverage: {settings.scoring_frame_fit_ideal_coverage_pct}%"));
console.log("ideal coverage: ok");
