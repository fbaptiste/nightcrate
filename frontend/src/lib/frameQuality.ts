import type { QualityStatus } from "@/api/projectCatalog";

/** What a light's tile says about its measurement, matching the table. */
export function frameQualityLabel(frame: {
  quality_analyzed_at: string | null;
  quality_status: QualityStatus | null;
  star_count: number | null;
}): string {
  if (!frame.quality_analyzed_at) return "not analyzed";
  if (frame.quality_status === "unreadable") return "unreadable";
  if (frame.quality_status === "no_stars") return "no stars";
  return frame.star_count == null ? "not analyzed" : `${frame.star_count.toLocaleString()} stars`;
}
