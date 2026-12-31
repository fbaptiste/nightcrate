import type { StarCatalogStatus } from "@/api/starCatalog";

export function nativeSolverSetup(status: StarCatalogStatus | undefined, hasPosition: boolean) {
  if (!status) return "checking";
  if (!status.installed) return "download";
  if (hasPosition || status.ranges.some((range) => range.state === "built")) return "ready";
  return "range";
}
