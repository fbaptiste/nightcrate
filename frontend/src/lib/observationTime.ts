/** null asks the server for the current time. undefined means invalid manual input. */
export function observationTimestamp(useNow: boolean, manualTime: string) {
  if (useNow) return null;
  const date = new Date(manualTime);
  return Number.isFinite(date.getTime()) ? date.toISOString() : undefined;
}
