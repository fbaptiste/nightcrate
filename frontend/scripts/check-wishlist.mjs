import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";

const root = process.cwd();
const cache = path.join(root, "node_modules/.cache/wishlist-check");
await mkdir(cache, { recursive: true });
const source = await readFile(path.join(root, "src/lib/wishlistRemoval.ts"), "utf8");
const compiled = path.join(cache, "wishlistRemoval.mjs");
await writeFile(compiled, ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText);
const { wishlistRemovalWarning, removalTarget } = await import(pathToFileURL(compiled));

const items = [{ dso: { dso_id: 1, primary_designation: "M 42" }, plan_count: 1 }];
assert.equal(removalTarget(2, items).assignments, null, "missing target is unknown");
assert.equal(removalTarget(1, items).assignments, 1);
assert.equal(removalTarget(1, []).assignments, null);
assert.equal(removalTarget(1, [{ ...items[0], plan_count: 0 }]).assignments, 0);
assert.match(wishlistRemovalWarning(0, true), /changed.*no assignments/i);
assert.match(wishlistRemovalWarning(1, true), /changed.*Its assignment will be deleted/i);

assert.equal(wishlistRemovalWarning(0), null, "nothing to lose: no question");
assert.match(wishlistRemovalWarning(1), /^Its assignment will be deleted too/);
assert.match(wishlistRemovalWarning(3), /^Its 3 assignments will be deleted too/);
assert.match(wishlistRemovalWarning(null), /Check again/, "unknown requires a fresh count");

// Exercise the hook's request handler with a plan added between read and delete.
const hook = await readFile("src/components/planner/useRemoveFromWishlist.tsx", "utf8");
const handlers = hook.slice(hook.indexOf("  const checkAssignments"), hook.indexOf("  const confirmDialog"));
const runRemoval = new Function("assert", "removalTarget", `
  class ApiError extends Error { status = 409; }
  let open = false;
  let pending = null;
  const setOpen = value => { open = value; };
  const setPending = value => { pending = value; };
  const setBusy = () => {};
  const checking = { current: false };
  const counts = [0, 1];
  const fetchFavoritesFull = async () => ({
    items: [{ dso: { dso_id: 1 }, plan_count: counts.shift() }],
  });
  const attempts = [];
  const removeFavorite = { mutateAsync: async request => {
    attempts.push(request);
    if (attempts.length === 1) throw new ApiError();
  }};
  ${ts.transpile(handlers, { target: ts.ScriptTarget.ES2022 })}
  return (async () => {
    await requestRemove(1);
    assert.deepEqual(attempts, [{ dsoId: 1, assignments: 0 }]);
    assert.equal(open, true);
    assert.equal(pending.changed, true);
    assert.equal(pending.assignments, 1);
    await requestRemove(1, pending.assignments, true);
    assert.deepEqual(attempts[1], { dsoId: 1, assignments: 1 });
    assert.equal(open, false);
    await requestRemove(1);
    assert.equal(open, true);
    assert.equal(pending.assignments, null);
    assert.equal(attempts.length, 2);
  })();
`);
await runRemoval(assert, removalTarget);

// Every star goes through the confirmation: nothing else deletes a favourite.
for (const file of ["src/pages/PlannerPage.tsx", "src/components/planner/WishlistTab.tsx"]) {
  const text = await readFile(path.join(root, file), "utf8");
  assert.ok(text.includes("useRemoveFromWishlist()"), `${file} uses the confirmation`);
  assert.ok(!text.includes("useRemoveFavorite"), `${file} must not remove directly`);
}
console.log("wishlist removal: ok");
