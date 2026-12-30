export function captureDate(raw: string) {
  const stamp = raw.trim();
  return new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(stamp) ? stamp : stamp + "Z");
}
