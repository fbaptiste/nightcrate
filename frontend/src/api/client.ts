import {
  CHANGED_KEY,
  knownIdentity,
  noteIdentity,
} from "@/lib/workspaceIdentity";

import { detailText } from "@/lib/errorText";

const BASE = "/api";

// ---------------------------------------------------------------------------
// Activity tagging — backend groups requests by this label
// ---------------------------------------------------------------------------

let _activity: string | null = null;

/** Set the current activity label (sent on every subsequent request). */
export function setActivity(label: string | null): void {
  _activity = label;
}

/** Read the current activity label (used by imageUrl for query-param tagging). */
export function getActivity(): string | null {
  return _activity;
}

export class ApiError extends Error {
  status: number;
  detail: unknown;

  constructor(message: string, status: number, detail: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

// ---------------------------------------------------------------------------
// Fetch wrapper
// ---------------------------------------------------------------------------

/** HTTP headers can only contain ISO-8859-1 code points. Normalize common
 *  typographic characters to ASCII and strip anything still out of range so
 *  Headers.set() never throws on user-supplied names (rigs, locations, …). */
function sanitizeActivityLabel(label: string): string {
  return label
    .replace(/[\u2012-\u2015]/g, "-") // figure/en/em/horizontal-bar dashes
    .replace(/[\u2018\u2019]/g, "'") // curly single quotes
    .replace(/[\u201C\u201D]/g, '"') // curly double quotes
    .replace(/\u2026/g, "...") // ellipsis
    // eslint-disable-next-line no-control-regex
    .replace(/[^\x00-\xFF]/g, "");
}

export async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const headers = new Headers(options?.headers);
  if (_activity) {
    headers.set("X-Activity", sanitizeActivityLabel(_activity));
  }
  const identity = knownIdentity();
  if (identity) headers.set("X-NightCrate-Workspace", identity);
  const res = await fetch(`${BASE}${path}`, { ...options, headers });
  noteIdentity(res.headers.get("X-NightCrate-Workspace"));
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    let detail: unknown = text;
    if (text) {
      try {
        const parsed: unknown = JSON.parse(text);
        detail =
          typeof parsed === "object" && parsed !== null && "detail" in parsed
            ? (parsed as { detail: unknown }).detail
            : parsed;
      } catch {
        // Keep non-JSON response text as the detail.
      }
    }
    if (
      res.status === 409 &&
      typeof detail === "object" &&
      detail !== null &&
      "code" in detail &&
      detail.code === "workspace_changed"
    ) {
      const workspaceName =
        "workspace_name" in detail && typeof detail.workspace_name === "string"
          ? detail.workspace_name
          : "";
      try {
        sessionStorage.setItem(CHANGED_KEY, workspaceName);
      } catch {
        // Reload still protects the stale page when storage is unavailable.
      }
      window.location.reload();
    }
    if (
      res.status === 401 &&
      typeof detail === "object" &&
      detail !== null &&
      "code" in detail &&
      (detail.code === "not_paired" || detail.code === "forgotten")
    ) {
      window.location.reload();
    }
    const fallback = `HTTP ${res.status}`;
    const message = detailText(detail, fallback);
    throw new ApiError(message, res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}
