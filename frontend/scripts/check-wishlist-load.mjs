import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile("src/components/planner/WishlistTab.tsx", "utf8");
assert.ok(!source.includes("data?.items ?? []"));
assert.ok(!source.includes("data?.sections ?? []"));
const failure = source.indexOf("if (isError && !data)");
assert.ok(failure >= 0 && failure < source.indexOf("if (items.length === 0)"));
const message = source.slice(failure, source.indexOf("if (items.length === 0)"));
assert.ok(message.includes("errorText(error,"));
assert.ok(message.includes("Retry"));
assert.ok(message.includes("refetch()"));
console.log("wishlist load: ok");
