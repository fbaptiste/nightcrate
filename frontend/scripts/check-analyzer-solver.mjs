import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const view = await readFile("src/components/analyzer/ImageAnalyzerView.tsx", "utf8");
const overlay = await readFile("src/components/projects/AnalyzerOverlay.tsx", "utf8");
const page = await readFile("src/pages/ImageAnalyzerPage.tsx", "utf8");
assert.ok(overlay.includes("active={open}"), "project viewer activates setup while open");
assert.ok(page.includes('active={pathname === "/image-analyzer"}'));
assert.ok(view.includes("active={active && tab === 2}"));
console.log("analyzer solver activation: ok");
