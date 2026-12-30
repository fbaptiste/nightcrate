import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";
const client = await readFile("src/api/client.ts", "utf8");
const code = ts.transpileModule(client.replaceAll("@/lib/", new URL("../src/lib/", import.meta.url).href)
  .replace(/(workspaceIdentity|errorText)"/g, '$1.ts"'), { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
const { apiFetch, ApiError } = await import("data:text/javascript," + encodeURIComponent(code));
for (const [detail, expected] of [
  ["Already exists", "Already exists"],
  [[{ loc: ["body","azimuth_deg"], msg: "Out of range" }], "Azimuth deg: Out of range"],
  [{ message: "Bad rig" }, "Bad rig"],
  [{ code: "other" }, "HTTP 422"],
]) {
  globalThis.fetch = async () => Response.json({ detail }, { status: 422 });
  await assert.rejects(apiFetch("/test"), (err) => {
    assert.ok(err instanceof ApiError);
    assert.deepEqual(err.detail, detail);
    assert.equal(err.message, expected);
    return true;
  });
}
