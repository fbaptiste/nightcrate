import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const list = await readFile("src/components/equipment/ManufacturerList.tsx", "utf8");
assert.match(list, /<EquipmentList<Manufacturer>[^>]*\bhideMineColumn\b/);
console.log("manufacturer ownership column: hidden");
