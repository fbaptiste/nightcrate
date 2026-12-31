import type { ImageStats, StretchParams } from "@/api/images";

export function changeStretch(params: StretchParams, key: "shadow" | "midtone" | "highlight", value: number) {
  if (key === "shadow") value = Math.min(value, params.highlight - 0.000001);
  if (key === "highlight") value = Math.max(value, params.shadow + 0.000001);
  return { ...params, [key]: value };
}

// Mirror resolve_auto_stretch without changing the server's automatic render.
export function autoStretchMode(stats: ImageStats) {
  const stf = stats.linked_stf ?? stats.channels[0]?.stf;
  if (stats.mid_range_fraction > 0.001 || (stf && stf.midtone >= 0.1)) return "linear";
  return stats.color && stats.channels.length === 3 ? "unlinked" : "linked";
}
