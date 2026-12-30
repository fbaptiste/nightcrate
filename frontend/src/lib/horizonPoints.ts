import type { HorizonPoint } from "@/api/horizons";

const STEP_DEG = 0.01;
const round = (deg: number) => Math.round(deg * 1e6) / 1e6;

/**
 * Move one skyline point, keeping the list sorted and every bearing distinct.
 * Landing on another point's bearing makes a vertical edge: both stay, 0.01°
 * apart (as imports do), on the side the point came from.
 */
export function movePoint(
  points: HorizonPoint[],
  index: number,
  azimuth: number,
  altitude: number,
  fromAzimuth: number,
): HorizonPoint[] {
  const others = points.filter((_, i) => i !== index);
  const taken = (az: number) => others.some((p) => Math.abs(p.azimuth_deg - az) < 1e-9);
  let az = azimuth;
  if (az !== fromAzimuth) {
    const side = fromAzimuth < azimuth ? -1 : 1;
    for (const direction of [side, -side]) {
      az = azimuth;
      while (taken(az)) az = round(az + direction * STEP_DEG);
      if (az >= 0 && az < 360) break;
    }
  }
  return [...others, { azimuth_deg: az, altitude_deg: altitude }].sort(
    (a, b) => a.azimuth_deg - b.azimuth_deg,
  );
}
