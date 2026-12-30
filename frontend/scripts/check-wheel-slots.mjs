import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/wheelSlots.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { fitWheelSlots } = await import("data:text/javascript," + encodeURIComponent(compiled));

const slots = [8, 2, 6, 5].map(slot_number => ({ slot_number, filter_id: slot_number + 10 }));
assert.deepEqual(fitWheelSlots(slots, 5), {
  slots: [slots[1], slots[3]],
  removed: [6, 8],
});
assert.deepEqual(fitWheelSlots(slots, 8), { slots, removed: [] });
assert.deepEqual(fitWheelSlots(slots, 10), { slots, removed: [] });
assert.deepEqual(fitWheelSlots([], 3), { slots: [], removed: [] });
console.log("wheel slots: ok");
