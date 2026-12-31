import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const settings = await readFile("src/pages/SettingsPage.tsx", "utf8");
const scoring = await readFile("src/components/settings/PlannerScoringSection.tsx", "utf8");
assert.equal((settings.match(/<SettingNumber/g) ?? []).length, 4);
assert.equal((scoring.match(/<SettingNumber/g) ?? []).length, 2);
const { settingNumber, moonDefaults } = await import("../src/lib/settingNumber.ts");
for (const [draft, min, max] of [["85",0,100], ["65",0,100], ["14.5",5,18], ["150",50,500]]) {
  assert.equal(settingNumber(draft, { min, max }), Number(draft));
}
for (const bad of ["0", "-2", "1.5", "1x"]) {
  assert.equal(typeof settingNumber(bad, { min: 1, integer: true }), "string");
}
assert.equal(settingNumber("", { min: 1, optional: true }), null);
assert.equal(typeof settingNumber("", { min: 1 }), "string");
assert.equal(typeof settingNumber("501", { min: 50, max: 500 }), "string");
assert.deepEqual(moonDefaults, { ha:60, sii:60, oiii:90, l:90, r:60, g:90, b:90 });
