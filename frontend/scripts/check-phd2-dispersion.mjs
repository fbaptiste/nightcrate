import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const plot = await readFile("src/components/phd2/ScatterPlot.tsx", "utf8");
const caption = plot.slice(plot.indexOf("An off-origin centroid")).split("</Typography>")[0];
assert.ok(caption.includes("2D Gaussian"));
assert.ok(caption.includes(`${(100 * (1 - Math.exp(-2))).toFixed(1)}%`));
console.log("PHD2 dispersion caption: ok");
