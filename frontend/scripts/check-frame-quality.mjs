import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/frameQuality.ts", "utf8");
const { frameQualityLabel } = await import("data:text/javascript," + encodeURIComponent(
  ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText));
const label = (quality_status, star_count, quality_analyzed_at = "2026-01-01") =>
  frameQualityLabel({ quality_status, star_count, quality_analyzed_at });

assert.equal(label(null, null, null), "not analyzed");
assert.equal(label("unreadable", null), "unreadable");
assert.equal(label("no_stars", 0), "no stars");
assert.equal(label("ok", 235), "235 stars");

const sheet = await readFile("src/components/projects/CatalogThumbnailSheet.tsx", "utf8");
assert.ok(sheet.includes("frameQualityLabel(row)"));
// Selecting a folder's frames has to end in the table, where the selection shows.
const tab = await readFile("src/components/projects/ProjectCatalogTab.tsx", "utf8");
const select = tab.slice(tab.indexOf("const selectFolderFrames"), tab.indexOf("setPendingScrollFrameId(inFolder"));
assert.ok(select.includes('setLightView("table")'));
console.log("frame quality labels: ok");
