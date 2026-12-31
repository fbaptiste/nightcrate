import type { FavoriteFullItem } from "@/api/wishlist";

export function removalTarget(dsoId: number, items: FavoriteFullItem[], changed = false) {
  const item = items.find((i) => i.dso.dso_id === dsoId);
  return {
    dsoId,
    name: item?.dso.primary_designation ?? "this target",
    assignments: item?.plan_count ?? null,
    changed,
  };
}

/**
 * What removing a target from the wishlist would delete, or null when there is
 * nothing to warn about. `assignments` is null when the count is unknown, which
 * still warns.
 */
export function wishlistRemovalWarning(assignments: number | null, changed = false): string | null {
  const prefix = changed ? "Assignments changed. " : "";
  if (assignments === 0) return changed ? prefix + "There are now no assignments." : null;
  const again = "Adding the target again won’t bring them back.";
  if (assignments === null) {
    return prefix + "The current assignments couldn’t be loaded. Check again before removing.";
  }
  if (assignments === 1) {
    return prefix + `Its assignment will be deleted too, with its dates and notes. ${again}`;
  }
  return prefix + `Its ${assignments} assignments will be deleted too, with their dates and notes. ${again}`;
}
