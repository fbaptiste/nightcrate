/** Join labels as "a", "a and b" or "a, b and c", with the verb to follow. */
export function runningWork(running: unknown[]): { labels: string; verb: "is" | "are" } {
  const values = running
    .map((item) => (item as { label?: unknown } | null)?.label)
    .filter((label): label is string => typeof label === "string" && label.trim() !== "");
  const labels = values.length < 2
    ? values[0] ?? "Work"
    : `${values.slice(0, -1).join(", ")} and ${values.at(-1)}`;
  return { labels, verb: values.length <= 1 ? "is" : "are" };
}

function fieldName(loc: unknown): string {
  const last = Array.isArray(loc) ? loc.at(-1) : undefined;
  if (typeof last !== "string" || last === "body") return "";
  const words = last.replace(/_/g, " ").replace(/^https\b/, "HTTPS");
  return `${words.charAt(0).toUpperCase()}${words.slice(1)}: `;
}

/** Text to show for a failed request. The server's error is never shown as
 *  raw JSON: an unknown shape gives `fallback`. */
export function errorText(err: unknown, fallback: string): string {
  if (!(err instanceof Error)) return fallback;
  if (!("detail" in err)) return err.message || fallback;
  return detailText(err.detail, fallback);
}

export function detailText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") {
    if (detail.trimStart().startsWith("<")) {
      return "The server returned an unexpected response. Check that NightCrate's backend is running.";
    }
    return detail || fallback;
  }
  if (Array.isArray(detail)) {
    const lines = detail
      .filter((item) => typeof item?.msg === "string")
      .map((item) => `${fieldName(item.loc)}${item.msg.replace(/^Value error, /, "")}`);
    return lines.join(". ") || fallback;
  }
  if (typeof detail !== "object" || detail === null) return fallback;
  const { code, running, message } = detail as { code?: unknown; running?: unknown; message?: unknown };
  if ("problem" in detail && typeof detail.problem === "object" && detail.problem &&
      "error" in detail.problem && typeof detail.problem.error === "string") {
    return detail.problem.error || fallback;
  }
  if (code === "work_running") {
    const { labels, verb } = runningWork(Array.isArray(running) ? running : []);
    return (
      `Can't switch workspaces yet: ${labels} ${verb} running. ` +
      "Wait for it to finish, or cancel it, then try again."
    );
  }
  if (code === "host_only") return "This can only be done on the computer running NightCrate.";
  return typeof message === "string" && message ? message : fallback;
}
