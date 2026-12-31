import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { create } from "zustand";
import ts from "typescript";

const source = await readFile("src/stores/phd2Store.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const exports = {};
new Function("exports", "require", compiled)(exports, () => ({ create }));
const { usePhd2Store } = exports;

const page = await readFile("src/pages/Phd2AnalyzerPage.tsx", "utf8");
const open = page.match(/const openPath = \(path: string\) => \{([\s\S]*?)\n  \};/)[1];
const store = usePhd2Store.getState();
const guiding = { sections: [{ section: { index: 0, kind: "guiding" } }] };
usePhd2Store.setState({ activePath: "old", parsed: guiding, tab: 2 });
let success;
const mutation = { mutate: (_, callbacks) => { success = callbacks?.onSuccess; } };
new Function("path", "setPathInput", "setActivePath", "parseMutation", "setLoadedLog", open)(
  "new", store.setPathInput, store.setActivePath, mutation, store.setLoadedLog,
);
assert.equal(usePhd2Store.getState().activePath, "old", "failed open preserves export path");
assert.equal(usePhd2Store.getState().parsed, guiding);
const calibration = { sections: [{ section: { index: 0, kind: "calibration" } }] };
success(calibration, { path: "new" });
assert.equal(usePhd2Store.getState().activePath, "new");
assert.equal(usePhd2Store.getState().parsed, calibration);
assert.equal(usePhd2Store.getState().tab, 1);
store.setLoadedLog("mixed", { sections: [...calibration.sections, { section: { index: 1, kind: "guiding" } }] });
assert.equal(usePhd2Store.getState().selectedIndex, 1);
console.log("PHD2 open: ok");
