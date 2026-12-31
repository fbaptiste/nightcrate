/** The local calendar date of a UTC timestamp from the database ("YYYY-MM-DD HH:MM:SS"). */
export function formatUtcStampDate(stamp: string, timeZone?: string): string {
  const iso = stamp.replace(" ", "T");
  const date = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`);
  return new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone,
  }).format(date);
}
