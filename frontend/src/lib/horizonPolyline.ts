export interface HorizonPoint {
  azimuth_deg: number; // storage coords, [0, 360)
  altitude_deg: number;
}

/** Linearly interpolate altitude at `targetAz` from a storage-sorted list. */
function interpolateAltAt(sorted: HorizonPoint[], targetAz: number): number {
  const exact = sorted.find((p) => p.azimuth_deg === targetAz);
  if (exact) return exact.altitude_deg;
  let before: HorizonPoint | undefined;
  let after: HorizonPoint | undefined;
  for (const p of sorted) {
    if (p.azimuth_deg < targetAz) before = p;
    else if (p.azimuth_deg > targetAz && after === undefined) after = p;
  }
  // Match Planner's circular interpolation across north.
  const last = sorted[sorted.length - 1];
  const first = sorted[0];
  before ??= { ...last, azimuth_deg: last.azimuth_deg - 360 };
  after ??= { ...first, azimuth_deg: first.azimuth_deg + 360 };
  const span = after.azimuth_deg - before.azimuth_deg;
  const t = (targetAz - before.azimuth_deg) / span;
  return before.altitude_deg + t * (after.altitude_deg - before.altitude_deg);
}

/** Build the display-ordered polyline with virtual edge points at ±180 (S seam).
 *  When fewer than 2 points exist, returns the implicit flat baseline at
 *  alt=0° so the chart always shows a horizon reference. */
export function buildDisplayPolyline(points: HorizonPoint[]): Array<[number, number]> {
  if (points.length < 2) {
    return [
      [-180, 0],
      [180, 0],
    ];
  }
  const sorted = [...points].sort((a, b) => a.azimuth_deg - b.azimuth_deg);
  const seamAlt = interpolateAltAt(sorted, 180);
  const leftHalf = sorted
    .filter((p) => p.azimuth_deg > 180)
    .map((p) => [p.azimuth_deg - 360, p.altitude_deg] as [number, number]);
  const rightHalf = sorted
    .filter((p) => p.azimuth_deg < 180)
    .map((p) => [p.azimuth_deg, p.altitude_deg] as [number, number]);
  return [[-180, seamAlt], ...leftHalf, ...rightHalf, [180, seamAlt]];
}

/** Keep the stored bearing when editing only the altitude, even just west of north. */
export function editableBearing(azimuth: number): string {
  return String(azimuth);
}

/** Chart coordinates already wrap into [0, 360]. Avoid a second addition
 * of 360, which can introduce a rounding error into a tenth-degree bearing. */
export function chartBearing(azimuth: number) {
  return (Math.round(azimuth * 10) / 10) % 360;
}
