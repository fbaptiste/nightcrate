import assert from "node:assert/strict";
import { assignmentHorizon } from "../src/lib/assignmentHorizon.ts";

const horizons = [{ id: 2, is_default: true }, { id: 3, is_default: false }];
assert.equal(assignmentHorizon(3, []), 3);
assert.equal(assignmentHorizon(3, horizons), 3);
assert.equal(assignmentHorizon("", horizons), 2);
assert.equal(assignmentHorizon("", [horizons[1]]), 3);
assert.equal(assignmentHorizon("", []), "");
