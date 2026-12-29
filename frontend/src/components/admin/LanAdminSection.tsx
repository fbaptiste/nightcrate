import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import Paper from "@mui/material/Paper";
import Switch from "@mui/material/Switch";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { releaseInstall, reserveInstall, type RunningActivity } from "@/api/app";
import {
  fetchLanStatus,
  forgetDevice,
  updateLanSettings,
  type LanStatus,
} from "@/api/lan";
import { isDesktopShell, restartApp } from "@/lib/desktopShell";
import { AddDeviceDialog } from "./AddDeviceDialog";

function joinedLabels(running: RunningActivity[]): { labels: string; verb: "is" | "are" } {
  const values = running
    .map((item) => item.label)
    .filter((label): label is string => Boolean(label));
  const labels = values.length < 2
    ? values[0] ?? "Work"
    : values.length === 2
      ? `${values[0]} and ${values[1]}`
      : `${values.slice(0, -1).join(", ")} and ${values.at(-1)}`;
  return { labels, verb: values.length <= 1 ? "is" : "are" };
}

function pairedDate(value: string): string {
  return new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" }).format(new Date(value));
}

function lastUsed(value: string): string {
  const date = new Date(value);
  const today = new Date();
  const startToday = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const startDate = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(date);
  if (startDate === startToday) return `Today, ${time}`;
  if (startDate === startToday - 86_400_000) return "Yesterday";
  return pairedDate(value);
}

function addressUrl(address: string, port: number): string {
  const host = address.includes(":") ? `[${address}]` : address;
  return `https://${host}:${port}`;
}

export function LanAdminSection() {
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey: ["lan-status"], queryFn: fetchLanStatus });
  const status = query.data;
  const [dialogOpen, setDialogOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [restartMessage, setRestartMessage] = useState<string | null>(null);
  const [httpsPort, setHttpsPort] = useState<number | null>(null);
  const [setupPort, setSetupPort] = useState<number | null>(null);

  const setStatus = (next: LanStatus) => queryClient.setQueryData(["lan-status"], next);
  const patch = async (values: Parameters<typeof updateLanSettings>[0]) => {
    setError(null);
    try {
      setStatus(await updateLanSettings(values));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "NightCrate couldn't save the LAN setting.");
    }
  };

  const restart = async () => {
    setRestartMessage(null);
    setError(null);
    try {
      const reservation = await reserveInstall();
      if ("running" in reservation) {
        const { labels, verb } = joinedLabels(reservation.running);
        setRestartMessage(`Can't restart yet: ${labels} ${verb} running. Wait for it to finish, or cancel it, then press Restart now again.`);
        return;
      }
      if ("installInProgress" in reservation) {
        setRestartMessage("Can't restart yet: an update is being installed.");
        return;
      }
      try {
        await restartApp(reservation.token);
      } catch (caught) {
        await releaseInstall(reservation.token);
        setError(caught instanceof Error ? caught.message : "NightCrate couldn't restart.");
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "NightCrate couldn't reserve the restart.");
    }
  };

  return (
    <>
      <Typography variant="h6" sx={{ mb: 1 }}>Other devices</Typography>
      <Paper sx={{ mb: 3 }}>
        {!status && <Box sx={{ p: 2 }}><CircularProgress size={20} /></Box>}
        {status && (
          <>
            <Row
              title="Allow other devices on my network"
              description="Phones, tablets and other computers at home can use NightCrate in their browser. Each one is set up and paired once."
            >
              <Switch
                aria-label="Allow other devices on my network"
                checked={status.enabled}
                disabled={!status.available}
                onChange={(event) => void patch({ enabled: event.target.checked })}
              />
            </Row>
            {!status.available && (
              <Note>LAN mode is unavailable under <b>make dev</b>. Use <b>make start</b>, or <b>make dev-lan</b> for a quick tablet test.</Note>
            )}
            {status.restart_needed && (
              <Box
                sx={{
                  mx: 2,
                  mb: 1.75,
                  p: 1.5,
                  borderRadius: 1,
                  bgcolor: (theme) => theme.palette.mode === "light" ? "#f6ead9" : "#3a3024",
                  display: "flex",
                  gap: 2,
                  alignItems: "center",
                  justifyContent: "space-between",
                }}
              >
                <Box>
                  <Typography fontWeight={600}>Restart NightCrate to {status.enabled ? "let other devices in" : "close NightCrate to other devices"}</Typography>
                  {restartMessage && <Typography color="text.secondary" sx={{ fontSize: 13.5 }}>{restartMessage}</Typography>}
                  {!isDesktopShell() && <Typography color="text.secondary" sx={{ fontSize: 13.5 }}>Running from source code: stop NightCrate and start it again.</Typography>}
                </Box>
                {isDesktopShell() && <Button variant="contained" onClick={() => void restart()}>Restart now</Button>}
              </Box>
            )}
            {error && <Alert severity="warning" sx={{ mx: 2, mb: 2 }}>{error}</Alert>}
            {status.enabled && (status.doors_open || Object.keys(status.problems).length > 0) && (
              <EnabledControls
                status={status}
                httpsPort={httpsPort ?? status.https_port}
                setupPort={setupPort ?? status.setup_port}
                setHttpsPort={setHttpsPort}
                setSetupPort={setSetupPort}
                patch={patch}
                onAdd={() => setDialogOpen(true)}
                onForget={async (id) => {
                  setError(null);
                  try {
                    await forgetDevice(id);
                    await query.refetch();
                  } catch (caught) {
                    setError(caught instanceof Error ? caught.message : "NightCrate couldn't forget the device.");
                  }
                }}
              />
            )}
          </>
        )}
      </Paper>
      <AddDeviceDialog open={dialogOpen} onClose={() => {
        setDialogOpen(false);
        // A device may have paired while the dialog was open.
        void query.refetch();
      }} />
    </>
  );
}

function EnabledControls({
  status,
  httpsPort,
  setupPort,
  setHttpsPort,
  setSetupPort,
  patch,
  onAdd,
  onForget,
}: {
  status: LanStatus;
  httpsPort: number;
  setupPort: number;
  setHttpsPort: (value: number) => void;
  setSetupPort: (value: number) => void;
  patch: (value: Parameters<typeof updateLanSettings>[0]) => Promise<void>;
  onAdd: () => void;
  onForget: (id: string) => Promise<void>;
}) {
  const addresses = [status.name, status.numbers[0]].filter((value): value is string => Boolean(value));
  const hasNumericDevice = status.devices.some((device) => !/[a-z]/i.test(device.address));
  return (
    <>
      <Divider />
      <Row title="Address for other devices" description={
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", mt: 0.25 }}>
          {addresses.map((address, index) => (
            <Box component="span" key={address} sx={{ display: "contents" }}>
              {index > 0 && <Typography component="span" color="text.secondary" sx={{ fontSize: 12 }}>or</Typography>}
              <Typography component="span" sx={{ fontFamily: "monospace", fontSize: 13 }}>{addressUrl(address, status.https_port)}</Typography>
            </Box>
          ))}
        </Box>
      }>
        <Button variant="contained" disabled={!status.doors_open || !status.setup_url} onClick={onAdd}>Add a device</Button>
      </Row>
      {Object.entries(status.problems).map(([door, message]) => (
        <Box key={door} sx={{ mx: 2, mb: 1.5, p: 1.5, bgcolor: "background.default", borderRadius: 1 }}>
          <Typography color="warning.main" sx={{ fontSize: 13.5, mb: 1 }}>{message}</Typography>
          {(door === "https" || door === "setup") && (
            <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
              <TextField
                size="small"
                type="number"
                label={door === "https" ? "HTTPS port" : "Setup port"}
                value={door === "https" ? httpsPort : setupPort}
                onChange={(event) => (door === "https" ? setHttpsPort : setSetupPort)(Number(event.target.value))}
                inputProps={{ min: 1024, max: 65535 }}
              />
              <Button variant="outlined" onClick={() => void patch(door === "https" ? { https_port: httpsPort } : { setup_port: setupPort })}>Use this port</Button>
            </Box>
          )}
        </Box>
      ))}
      {status.address_change && (
        <Alert severity="info" icon={false} sx={{ mx: 2, mb: 1.5 }}>
          This computer&apos;s address changed from {status.address_change.previous.join(", ")} to {status.address_change.current.join(", ")}. Devices that used the old address need pairing again: use Add a device.
          {hasNumericDevice && " Reserving this computer's address in your router keeps it fixed."}
        </Alert>
      )}
      <Table size="small" aria-label="Paired devices">
        <TableHead>
          <TableRow>
            <TableCell>Paired devices</TableCell>
            <TableCell>Paired</TableCell>
            <TableCell>Last used</TableCell>
            <TableCell />
          </TableRow>
        </TableHead>
        <TableBody>
          {status.devices.map((device) => (
            <TableRow key={device.id}>
              <TableCell>{device.name}{device.old_address && <Chip label="old address" size="small" variant="outlined" sx={{ ml: 1, color: "secondary.main" }} />}</TableCell>
              <TableCell>{pairedDate(device.paired_at)}</TableCell>
              <TableCell>{lastUsed(device.last_used_at)}</TableCell>
              <TableCell align="right"><Button onClick={() => void onForget(device.id)}>Forget</Button></TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Note>This computer doesn&apos;t need pairing. Paired devices can do everything here except install updates, change this section, or pair and forget devices.</Note>
      <Note>The first time another device connects, your computer&apos;s firewall may ask whether NightCrate may accept incoming connections. Allow it. On a Mac it may ask again after an update.</Note>
    </>
  );
}

function Row({ title, description, children }: { title: string; description: React.ReactNode; children: React.ReactNode }) {
  return <Box sx={{ display: "flex", gap: 2, alignItems: "center", justifyContent: "space-between", px: 2, py: 1.5 }}><Box><Typography fontWeight={500}>{title}</Typography>{typeof description === "string" ? <Typography variant="body2" color="text.secondary">{description}</Typography> : description}</Box>{children}</Box>;
}

function Note({ children }: { children: React.ReactNode }) {
  return <Box sx={{ mx: 2, mb: 1.75, p: 1.25, borderRadius: 1, bgcolor: "background.default" }}><Typography color="text.secondary" sx={{ fontSize: 13 }}>{children}</Typography></Box>;
}
