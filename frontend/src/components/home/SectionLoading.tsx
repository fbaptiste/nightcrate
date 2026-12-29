import Box from "@mui/material/Box";
import CircularProgress from "@mui/material/CircularProgress";

export function StartingPill() {
  return (
    <Box
      role="status"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        alignSelf: "flex-start",
        gap: 1,
        px: "12px",
        py: "7px",
        borderRadius: "999px",
        bgcolor: "action.hover",
        color: "text.secondary",
        fontSize: 14,
        lineHeight: 1.4,
      }}
    >
      <CircularProgress size={16} color="inherit" />
      NightCrate is starting…
    </Box>
  );
}

export function SectionLoading({ label = "Loading…" }: { label?: string }) {
  return (
    <Box
      role="status"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        mt: "12px",
        p: "14px 16px",
        border: "1px dashed",
        borderColor: "divider",
        borderRadius: "10px",
        color: "text.secondary",
        fontSize: 14,
        lineHeight: 1.4,
      }}
    >
      <CircularProgress size={16} color="inherit" />
      {label}
    </Box>
  );
}
