import type { HealthResponse } from "@/api/admin";
import type { DeviceStatus } from "@/api/lan";

export type StartupView = "starting" | "pair" | "problem" | "setup" | "app";

export function startupView(
  health: HealthResponse | undefined,
  device: DeviceStatus | undefined,
): StartupView {
  if (!health || !device) return "starting";
  if (device.state === "not_paired" || device.state === "forgotten") return "pair";
  if (health.workspace_problem) return "problem";
  if (!health.db_configured) return "setup";
  return "app";
}

export function healthRetryDelay(attempt: number): number {
  return attempt * 300 < 60_000 ? 300 : 1000;
}

export function todayIso(now = new Date()): string {
  const year = now.getFullYear();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}
