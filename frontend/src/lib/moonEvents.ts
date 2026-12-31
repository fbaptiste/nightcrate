import type { TonightResponse } from "@/api/calculators";

type Moon = Pick<TonightResponse, "moonrise" | "moonset" | "moon_up_at_sunset" | "sunset" | "sunrise">;

/** The Moon's times for one night, or why there isn't one. */
export function moonEvents(moon: Moon): { rise: string; set: string } {
  const hasNight = moon.sunset !== null && moon.sunrise !== null;
  const start = hasNight ? "at sunset" : "at noon";
  const end = hasNight ? "before sunrise" : "before the next noon";
  return {
    rise: moon.moonrise ?? (moon.moon_up_at_sunset ? `Already up ${start}` : `Doesn't rise ${end}`),
    set: moon.moonset
      ?? (moon.moon_up_at_sunset || moon.moonrise ? `Doesn't set ${end}` : "Not up that night"),
  };
}
