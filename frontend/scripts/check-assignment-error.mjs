import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { errorText } from "../src/lib/errorText.ts";

const source = await readFile("src/components/planner/PlanAssignmentEditor.tsx", "utf8");
const edit = source.slice(source.indexOf("updatePlan.mutate("), source.indexOf("createPlan.mutate("));
assert.ok(edit.includes("onError:"));
assert.ok(edit.includes("setSaveError(errorText(err,"));
assert.ok(source.includes("{saveError}"));
const reason = "Date ranges must not overlap";
const error = Object.assign(new Error(JSON.stringify({ detail: reason })), { detail: reason });
assert.equal(errorText(error, "Failed"), reason);
console.log("assignment errors: ok");
