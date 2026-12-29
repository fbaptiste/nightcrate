import { apiFetch } from "./client";

export interface AddressChange {
  previous: string[];
  current: string[];
  at: string;
}

export interface DeviceRow {
  id: string;
  name: string;
  address: string;
  paired_at: string;
  last_used_at: string;
  old_address: boolean;
}

export interface LanStatus {
  available: boolean;
  enabled: boolean;
  doors_open: boolean;
  restart_needed: boolean;
  problems: Record<string, string>;
  https_port: number;
  setup_port: number;
  name: string | null;
  numbers: string[];
  setup_url: string | null;
  address_change: AddressChange | null;
  devices: DeviceRow[];
}

export interface PairingCode {
  code: string;
  expires_at: string;
  setup_url: string;
  qr_svg: string;
}

export interface DeviceStatus {
  state: "host" | "paired" | "not_paired" | "forgotten";
  name: string | null;
}

export type LanSettingsPatch = Partial<Pick<LanStatus, "enabled" | "https_port" | "setup_port">>;

export const fetchLanStatus = () => apiFetch<LanStatus>("/lan/status");

export const updateLanSettings = (patch: LanSettingsPatch) =>
  apiFetch<LanStatus>("/lan/settings", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });

export const createPairingCode = () =>
  apiFetch<PairingCode>("/lan/pairing-code", { method: "POST" });

export const forgetDevice = (id: string) =>
  apiFetch<void>(`/lan/devices/${encodeURIComponent(id)}`, { method: "DELETE" });

export const pairDevice = (code: string, name: string) =>
  apiFetch<{ name: string }>("/lan/pair", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, name }),
  });

export const fetchDeviceStatus = () => apiFetch<DeviceStatus>("/lan/device-status");
