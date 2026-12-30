export function guideValue(value: number, decimals: number) {
  const text = value.toFixed(decimals);
  return Number(text) === 0 ? text.replace("-", "") : text;
}

export function zoomDomain(transform: { k: number; x: number }, domain: [number, number]) {
  return transform.k === 1 && transform.x === 0 ? null : domain;
}

export async function exportLog(url: string, request: typeof fetch) {
  const response = await request(url, { method: "POST" });
  if (!response.ok) throw new Error(`Export failed (HTTP ${response.status}).`);
  const filename = response.headers.get("Content-Disposition")?.match(/filename="(.+)"/)?.[1] ?? "PHD2_Export.txt";
  return { blob: await response.blob(), filename };
}
