import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/components/planner/WishlistTab.tsx", "utf8");
const api = await readFile("src/api/wishlist.ts", "utf8");
const handlers = source.slice(source.indexOf("  function handleDragStart"), source.indexOf("  function handleAddSection"));
const code = ts.transpile(handlers, { target: ts.ScriptTarget.ES2022 });
const item = { dso: { dso_id: 1 } };
const original = [
  { id: "section-1", sectionDbId: 1, items: [item] },
  { id: "section-2", sectionDbId: 2, items: [] },
];
const drag = new Function("original", "assert", `
  let localGroups = original;
  const beforeDrag = { current: [] };
  let saved;
  const reorderFavorites = { mutate: order => { saved = order; } };
  const setActiveId = () => {};
  const setLocalGroups = update => {
    localGroups = typeof update === "function" ? update(localGroups) : update;
  };
  ${code}
  const active = { id: "item-1" };
  const over = { id: "section-2" };
  // Dropped outside every section, or back where it started: nothing changes.
  handleDragStart({ active });
  handleDragOver({ active, over });
  assert.equal(localGroups[1].items.length, 1);
  handleDragEnd({ active, over: null });
  assert.deepEqual(localGroups, original);
  assert.equal(saved, undefined);
  handleDragStart({ active });
  handleDragEnd({ active, over: active });
  assert.deepEqual(localGroups, original);
  assert.equal(saved, undefined);
  // The previewed card is the nearest target on release, so this is a move.
  handleDragStart({ active });
  handleDragOver({ active, over });
  handleDragEnd({ active, over: active });
  assert.deepEqual(saved, [{ dso_id: 1, section_id: 2, sort_order: 0 }]);
  assert.equal(localGroups[1].items.length, 1);
  for (const preview of [true, false]) {
    localGroups = original;
    saved = undefined;
    handleDragStart({ active });
    if (preview) handleDragOver({ active, over });
    handleDragEnd({ active, over });
    assert.deepEqual(saved, [{ dso_id: 1, section_id: 2, sort_order: 0 }]);
  }
  const populated = [
    original[0],
    { ...original[1], items: [2, 3].map(dso_id => ({ dso: { dso_id } })) },
  ];
  for (const [dropId, expected] of [["item-2", [1, 2, 3]], ["item-3", [2, 1, 3]]]) {
    localGroups = populated;
    handleDragStart({ active });
    handleDragOver({ active, over: { id: "item-2" } });
    assert.deepEqual(localGroups[1].items.map(i => i.dso.dso_id), [1, 2, 3]);
    handleDragEnd({ active, over: { id: dropId } });
    assert.deepEqual(saved, expected.map((dso_id, sort_order) => ({
      dso_id, section_id: 2, sort_order,
    })));
    assert.deepEqual(localGroups[1].items.map(i => i.dso.dso_id), expected);
  }
`);
drag(original, assert);
assert.ok(source.includes("onDragCancel={cancelDrag}"));
const reorder = api.slice(api.indexOf("function useReorderFavorites"), api.indexOf("function useSectionMutations"));
assert.ok(reorder.includes("invalidateQueries({ queryKey: wishlistKeys.favoritesFull })"));
console.log("wishlist drag: ok");
