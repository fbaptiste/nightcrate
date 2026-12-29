let identity: string | null = null;

export const CHANGED_KEY = "nightcrate.workspaceChanged";

export function knownIdentity(): string | null {
  return identity;
}

export function noteIdentity(value: string | null): void {
  if (identity === null && value !== null) identity = value;
}

export function withWorkspaceId(url: string): string {
  if (identity === null) return url;
  const separator = url.includes("?") ? "&" : "?";
  return `${url}${separator}wsid=${encodeURIComponent(identity)}`;
}

export function takeChangedNotice(): string | null {
  try {
    const value = sessionStorage.getItem(CHANGED_KEY);
    if (value === null) return null;
    sessionStorage.removeItem(CHANGED_KEY);
    return value;
  } catch {
    return null;
  }
}
