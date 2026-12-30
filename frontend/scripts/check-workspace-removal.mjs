import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const page = await readFile("src/pages/AdminPage.tsx", "utf8");
const dialog = page.slice(page.indexOf("/* Remove confirmation dialog */"));
const warning = "This deletes everything in the folder, including any original images you keep there.";
const destructive = dialog.indexOf("onClick={() => handleRemoveConfirm(true)}");
assert.ok(dialog.includes(warning) && dialog.indexOf(warning) < destructive);
assert.match(dialog, /handleRemoveConfirm\(true\)\}\s*>\s*Delete the whole folder \(irreversible\)/);
assert.match(dialog, /handleRemoveConfirm\(false\)\}\s*>\s*Remove from list only/);
assert.match(dialog, /setRemoveTarget\(null\)\}\s*>\s*Cancel/);
console.log("workspace removal: ok");
