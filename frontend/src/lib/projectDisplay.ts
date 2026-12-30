const shortDateFormatter = new Intl.DateTimeFormat("en-GB", {
  day: "numeric",
  month: "short",
  year: "numeric",
  timeZone: "UTC",
});

export function formatSpan(first: string, last: string): string {
  const firstDate = new Date(`${first.slice(0, 10)}T00:00:00Z`);
  const lastDate = new Date(`${last.slice(0, 10)}T00:00:00Z`);
  if (firstDate.getTime() === lastDate.getTime()) return shortDateFormatter.format(firstDate);
  if (
    firstDate.getUTCFullYear() === lastDate.getUTCFullYear() &&
    firstDate.getUTCMonth() === lastDate.getUTCMonth()
  ) {
    return `${firstDate.getUTCDate()} – ${shortDateFormatter.format(lastDate)}`;
  }
  return `${shortDateFormatter.format(firstDate)} – ${shortDateFormatter.format(lastDate)}`;
}

export function projectImageSize(cards: { key: string; value: string }[]) {
  const size = (axis: string, label: string) => {
    const value = cards.find((card) => card.key === axis) ?? cards.find((card) => card.key === label);
    const pixels = Number(value?.value);
    return Number.isSafeInteger(pixels) && pixels > 0 ? pixels : null;
  };
  return { width: size("NAXIS1", "Width"), height: size("NAXIS2", "Height") };
}

export function scaleStage(stage: string) {
  switch (stage) {
    case "unknown": return "Without a scale hint";
    case "known":
    case "hinted": return "Using the scale hint";
    case "half": return "Half the hinted scale";
    case "double": return "Twice the hinted scale";
    default: return stage;
  }
}

export function errorCount(count: number) {
  return `${count} ${count === 1 ? "error" : "errors"}`;
}
