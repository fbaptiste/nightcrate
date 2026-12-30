import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const table = await readFile("src/components/fits/FitsHeaderTable.tsx", "utf8");
assert.match(table, /toggleHeaderDeletion/);
assert.match(table, /already exists/);
const { toggleHeaderDeletion, duplicateKeyword } = await import("../src/lib/headerSave.ts");
const update = { type:"update", originalKey:"GAIN", value:"50", comment:"updated" };
const changes = new Map([["GAIN",update]]);
const deleted = toggleHeaderDeletion(changes,"GAIN");
assert.equal(deleted.get("GAIN").type,"delete");
assert.deepEqual(toggleHeaderDeletion(deleted,"GAIN"), changes);
assert.equal(toggleHeaderDeletion(toggleHeaderDeletion(changes,"ISO"),"ISO").has("ISO"),false);
assert.equal(duplicateKeyword("GAIN",[{key:"gain"}],[]),true);
assert.equal(duplicateKeyword("GAIN",[],[{key:"GAIN"}]),true);
assert.equal(duplicateKeyword("ISO",[{key:"gain"}],[]),false);
const { captureDate } = await import("../src/lib/captureDate.ts");
for (const stamp of ["2026-12-01T01:00:00+01:00","2026-12-01T00:00:00Z","2026-12-01T00:00:00"]) {
  assert.equal(captureDate(stamp).toISOString(),"2026-12-01T00:00:00.000Z");
}
