import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const list = await readFile("src/components/equipment/EquipmentList.tsx", "utf8");
assert.ok(list.includes("defaultMine={mineOnly}"));
for (const name of ["Camera","Telescope","Filter","Mount","FilterWheel","Focuser","GuideScope","Oag","Computer","Software"]) {
  const dialog = await readFile(`src/components/equipment/${name}FormDialog.tsx`, "utf8");
  assert.ok(dialog.includes("defaultMine = false"),name);
  assert.ok(dialog.includes("setIsMine(defaultMine)") || dialog.includes("is_mine ?? defaultMine"),name);
  assert.ok(dialog.includes("is_mine: isMine"),name);
}
const picker = await readFile("src/components/fits/FileBrowser.tsx","utf8");
assert.ok(picker.includes("selectAppBundle"));
const { isAppBundle } = await import("../src/lib/appBundle.ts");
assert.ok(isAppBundle("ASTAP.app"));
assert.ok(isAppBundle("ASTAP.APP"));
assert.ok(!isAppBundle("ASTAP.app.old"));
