/** Map an SQM (mag/arcsec²) reading to its Bortle class using the
 *  standard thresholds shared by the SQM input and Clear Outside lookup. */
export function sqmToBortle(sqm: number): number {
  if (sqm >= 21.99) return 1;
  if (sqm >= 21.69) return 2;
  if (sqm >= 21.25) return 3;
  if (sqm >= 20.49) return 4;
  if (sqm >= 19.5) return 5;
  if (sqm >= 18.94) return 6;
  if (sqm >= 18.38) return 7;
  if (sqm >= 17.8) return 8;
  return 9;
}

export function sqmChange<T extends { bortle_class: string; sqm_reading: string }>(
  form: T, sqm: string, automatic: boolean,
): T {
  const value = Number(sqm);
  const estimate = value >= 10 && value <= 25 ? String(sqmToBortle(value)) : "";
  return { ...form, sqm_reading: sqm, bortle_class: automatic ? estimate : form.bortle_class };
}
