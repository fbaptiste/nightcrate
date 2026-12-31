import type { QueryClient } from "@tanstack/react-query";

export interface PendingChange {
  type: "update" | "delete";
  originalKey: string;
  value?: string;
  comment?: string;
  previous?: PendingChange;
}

export function toggleHeaderDeletion(changes: Map<string, PendingChange>, key: string) {
  const next = new Map(changes);
  const current = next.get(key);
  if (current?.type !== "delete") {
    next.set(key, { type: "delete", originalKey: key, previous: current });
  } else if (current.previous) {
    next.set(key, current.previous);
  } else {
    next.delete(key);
  }
  return next;
}

export function duplicateKeyword(key: string, cards: { key: string }[], additions: { key: string }[]) {
  return [...cards, ...additions].some((card) => card.key.trim().toUpperCase() === key);
}

export function invalidateEditedHeader(client: QueryClient, path: string, hdu: number) {
  client.invalidateQueries({ queryKey: ["extensions", path] });
  for (const name of ["header", "metadata", "stats-histogram", "image-quality", "image-pixel", "detect-wcs"]) {
    client.invalidateQueries({ queryKey: [name, path, hdu] });
  }
  for (const name of ["aberration", "samples"]) {
    const queryKey = [name, path, hdu];
    // Discard old measurements during refresh and on failure. Reset already refetches active queries.
    client.resetQueries({ queryKey });
    client.invalidateQueries({ queryKey, refetchType: "none" });
  }
  // A separate plate solve has its own WCS and remains valid.
  client.invalidateQueries({ queryKey: ["annotations", path, hdu, "hdr"] });
}
