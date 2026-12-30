import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const panel = await readFile("src/components/planner/PlannerDetailPanel.tsx", "utf8");
const editor = await readFile("src/components/planner/PlanAssignmentEditor.tsx", "utf8");
for (const source of [panel, editor]) {
  assert.match(source, /planner_moon_sep_deg \?\? 0/);
  assert.match(source, /\[moonFilterEnabled, setMoonFilterEnabled\] = useState\(false\)/);
  assert.match(source, /minSeparationDeg: moonFilterEnabled \? minSeparation : undefined/);
}
assert.match(panel, /const minSeparation = separationOverride \?\? moonSepDefault/);
assert.match(editor, /setMinSeparation\(moonSepDefault\)/);
assert.match(editor, /setMinSeparation\(existingPlan.min_separation_deg\)/);
assert.match(editor, /setMoonSepDeg\(existingPlan.moon_sep_deg\)/);
console.log("Moon separation defaults: ok");
