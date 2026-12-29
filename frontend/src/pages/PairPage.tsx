import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

import { ApiError } from "@/api/client";
import { fetchDeviceStatus, pairDevice } from "@/api/lan";
import { suggestedDeviceName } from "@/lib/deviceName";

const ERROR_TEXT: Record<string, string> = {
  wrong: "That code isn't right. Check it on the computer and try again.",
  expired: "That code has expired. Press “New code” on the computer and type the new one.",
  too_many: "Too many tries with this code. Press “New code” on the computer.",
  closed: "Pairing isn't open. Press “Add a device” on the computer first.",
  not_saved: "NightCrate couldn't save this device. Press “New code” on the computer and type the new one.",
  no_code: "Pairing isn't open. Press “Add a device” on the computer first.",
};

export function PairPage({ forgotten }: { forgotten: boolean }) {
  const statusQuery = useQuery({
    queryKey: ["device-status"],
    queryFn: fetchDeviceStatus,
    staleTime: Infinity,
  });
  const [code, setCode] = useState("");
  const [name, setName] = useState(() =>
    suggestedDeviceName(navigator.userAgent, navigator.maxTouchPoints),
  );
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const deviceKind = suggestedDeviceName(navigator.userAgent, navigator.maxTouchPoints);
  const deviceHeading = deviceKind === "Device" ? "device" : deviceKind;

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await pairDevice(code, name);
      window.location.assign("/");
    } catch (caught) {
      if (caught instanceof ApiError && typeof caught.detail === "object" && caught.detail) {
        const detail = caught.detail as { code?: string };
        if (detail.code && ERROR_TEXT[detail.code]) {
          setError(ERROR_TEXT[detail.code]);
          return;
        }
      }
      setError("NightCrate couldn't pair this device. Check the connection and try again.");
    } finally {
      setSubmitting(false);
    }
  };

  const forgottenSubject = statusQuery.data?.name
    ? `This ${statusQuery.data.name}`
    : "This device";

  return (
    <Box
      sx={{
        minHeight: "100dvh",
        bgcolor: "background.default",
        display: "grid",
        placeItems: "start center",
        px: 2,
        py: { xs: 3, sm: 6 },
      }}
    >
      <Box sx={{ width: "100%", maxWidth: 430, p: { xs: 0.25, sm: 1 } }}>
        <Box sx={{ display: "flex", alignItems: "baseline", gap: 1, mb: 2 }}>
          <Typography variant="h6" fontWeight={600}>NightCrate</Typography>
          <Typography variant="caption" color="text.secondary">on {window.location.hostname}</Typography>
        </Box>
        {forgotten && (
          <Box sx={{ mb: 2, p: 1.25, borderRadius: 2, bgcolor: (theme) => alpha(theme.palette.secondary.main, 0.12), fontSize: 13.5 }}>
            {forgottenSubject} was removed from NightCrate&apos;s paired devices.
          </Box>
        )}
        <Typography variant="h5" sx={{ fontWeight: 600, mb: 0.75 }}>
          Pair this {deviceHeading}
        </Typography>
        <Typography color="text.secondary" sx={{ fontSize: 14, mb: 2 }}>
          Type the code shown on the computer, under Admin → Other devices → Add a device.
        </Typography>
        <Box component="form" onSubmit={submit}>
          <TextField
            label="Code"
            placeholder="6 characters"
            value={code}
            onChange={(event) => { setCode(event.target.value.toUpperCase()); setError(null); }}
            error={error !== null}
            helperText={error}
            fullWidth
            autoFocus
            autoComplete="one-time-code"
            sx={(theme) => {
              const warning = theme.palette.mode === "light" ? "#b85500" : "#f0a35e";
              return {
                "& .MuiOutlinedInput-root.Mui-error .MuiOutlinedInput-notchedOutline": { borderColor: warning },
                "& .MuiOutlinedInput-root.Mui-error:hover .MuiOutlinedInput-notchedOutline": { borderColor: warning },
                "& .MuiOutlinedInput-root.Mui-error.Mui-focused .MuiOutlinedInput-notchedOutline": { borderColor: warning },
                "& .MuiInputLabel-root.Mui-error": { color: warning },
                "& .MuiFormHelperText-root.Mui-error": { color: warning },
              };
            }}
            inputProps={{
              maxLength: 7,
              autoCapitalize: "characters",
              spellCheck: false,
              style: { fontFamily: "monospace", fontSize: 22, letterSpacing: "0.14em" },
            }}
          />
          <TextField
            label="Name for this device"
            value={name}
            onChange={(event) => setName(event.target.value)}
            inputProps={{ maxLength: 40 }}
            fullWidth
            sx={{ mt: 2 }}
          />
          <Button
            type="submit"
            variant="contained"
            size="large"
            fullWidth
            disabled={submitting || code.trim() === "" || name.trim() === ""}
            sx={{ mt: 2.25 }}
          >
            Pair
          </Button>
        </Box>
      </Box>
    </Box>
  );
}
