import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile("src/components/planner/FovSimulator.tsx", "utf8");
const escape = source.match(/else if \(e.key === "Escape"\) \{([^}]+)\}/)[1];
assert.ok(escape.includes("e.stopPropagation()"));
assert.ok(escape.includes(".blur()"));
console.log("framing Escape: ok");
