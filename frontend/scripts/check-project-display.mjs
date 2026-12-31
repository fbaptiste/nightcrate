import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const gallery = await readFile("src/components/gallery/GalleryFilters.tsx", "utf8");
assert.ok(!gallery.includes("open && values.search.trim().length"));
const clocks = await readFile("src/components/calculators/ClocksCalc.tsx", "utf8");
assert.ok(!clocks.includes("12:00 TT"));
const { formatSpan, projectImageSize, scaleStage, errorCount } = await import("../src/lib/projectDisplay.ts");
assert.equal(formatSpan("2025-12-16","2025-12-16"),"16 Dec 2025");
assert.equal(formatSpan("2025-12-16","2025-12-17"),"16 – 17 Dec 2025");
for (const [key1,key2] of [["Width","Height"],["NAXIS1","NAXIS2"]]) {
  assert.deepEqual(projectImageSize([{key:key1,value:"100"},{key:key2,value:"80"}]),{width:100,height:80});
}
assert.equal(scaleStage("unknown"),"Without a scale hint");
assert.equal(errorCount(1),"1 error");
assert.equal(errorCount(2),"2 errors");
