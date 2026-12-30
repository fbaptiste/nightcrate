import type { Horizon } from "@/api/horizons";

// Only an empty selection follows the site's default. A previous query's
// results can still be visible while the editor initializes a saved plan.
export function assignmentHorizon(selected: number | "", horizons: Horizon[]): number | "" {
  if (selected !== "") return selected;
  return horizons.find((h) => h.is_default)?.id ?? horizons[0]?.id ?? "";
}
