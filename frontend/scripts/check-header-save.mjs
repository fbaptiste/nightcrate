import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { QueryClient } from "@tanstack/react-query";
import ts from "typescript";

const view = await readFile("src/components/analyzer/ImageAnalyzerView.tsx", "utf8");
assert.ok(view.includes("invalidateEditedHeader(queryClient, activePath, selectedHdu)"));
const source = await readFile("src/lib/headerSave.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { invalidateEditedHeader } = await import("data:text/javascript," + encodeURIComponent(compiled));
const queryClient = new QueryClient();
const activePath = "/test/image.fits";
const selectedHdu = 2;
const affected = [
  ["extensions", activePath],
  ...[
    ["header"], ["metadata"], ["stats-histogram", "RGGB"], ["stats-histogram", undefined],
    ["image-quality"], ["image-pixel", 10, 11], ["detect-wcs"], ["annotations", "hdr"],
    ["aberration", { threshold: 3 }], ["samples", 5, { threshold: 3 }],
  ].map(([name, ...tail]) => [name, activePath, selectedHdu, ...tail]),
];
const unaffected = [
  ["annotations", activePath, selectedHdu, "solved:23"],
  ["detect-wcs", activePath, 1],
  ["extensions", "/test/other.fits"],
  ["samples", activePath, 1, 5],
  ["aberration", "/test/other.fits", selectedHdu],
];
for (const key of [...affected, ...unaffected]) queryClient.setQueryData(key, "cached");

invalidateEditedHeader(queryClient, activePath, selectedHdu);
for (const key of affected) assert.equal(queryClient.getQueryState(key).isInvalidated, true, key.join("/"));
for (const key of affected.filter(([name]) => ["aberration", "samples"].includes(name))) {
  assert.equal(queryClient.getQueryData(key), undefined, key.join("/"));
}
for (const key of unaffected) assert.equal(queryClient.getQueryState(key).isInvalidated, false);
queryClient.clear();
console.log("header save: ok");
