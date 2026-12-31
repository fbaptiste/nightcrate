import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import * as d3 from "d3";
import ts from "typescript";

const source = await readFile("src/components/planner/PlanAssignmentEditor.tsx", "utf8");
const start = source.indexOf("  const hoursAtX =");
const end = source.indexOf("  const handleMouseUp", start);
const code = ts.transpile(source.slice(start, end), { target: ts.ScriptTarget.ES2022 });
const activePts = [{ date: "2026-01-01", hours: 1 }, { date: "2026-01-02", hours: 5 }];
const moonIllum = [{ illumination_pct: 10 }, { illumination_pct: 20 }];
const xScale = { invert: x => new Date(Date.UTC(2026, 0, 1, x)) };
const identity = value => value;
const hover = new Function("d3", "activePts", "moonIllum", "xScale", "yScale", "formatDateLabel",
  "crossingXPositions", "SNAP_PX", "CHART_MARGIN", "innerW", "dragStart", "svgRef",
  `let result;
   const setHover = value => { result = value; };
   ${code}
   handleMouseMove({clientX: 6});
   return result;`)(
  d3, activePts, moonIllum, xScale, identity, identity, [6], 2, { left: 0 }, 24, null,
  { current: { getBoundingClientRect: () => ({ left: 0 }) } },
);
assert.equal(hover.isSnapped, true);
assert.equal(hover.hours, 5);
assert.equal(hover.illuminationPct, 20);
assert.equal(hover.dateLabel.toISOString().slice(0, 10), "2026-01-02");
console.log("assignment hover: ok");
