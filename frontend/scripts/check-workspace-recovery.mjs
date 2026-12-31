import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const admin = await readFile("src/pages/AdminPage.tsx", "utf8");
assert.match(admin.slice(admin.indexOf("const handleOpen"), admin.indexOf("const fullPath")), /setSubmitting\(false\)/);
const screen = await readFile("src/components/workspace/WorkspaceProblemScreen.tsx", "utf8");
assert.match(screen, /catch \(err\)/);
assert.match(screen, /errorText\(err,/);
const { createWorkspace, isFilledFolder } = await import("../src/lib/createWorkspace.ts");
const calls = [];
const actions = {
  setupDatabase: async (req) => calls.push(["setup", req.path]),
  createDatabase: async (req) => calls.push(["create", req.path]),
  activateDatabase: async (path) => calls.push(["activate", path]),
};
await createWorkspace(false, { path: "first", name: "First" }, actions);
await createWorkspace(true, { path: "next", name: "Next" }, actions);
assert.deepEqual(calls, [["setup","first"], ["create","next"], ["activate","next"]]);
assert.equal(isFilledFolder({ detail: { code: "folder_not_empty" } }), true);
for (const other of [null, new Error("x"), { detail: "text" }, { detail: { code: "work_running" } }]) {
  assert.equal(isFilledFolder(other), false);
}
