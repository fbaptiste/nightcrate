import Alert from "@mui/material/Alert";

/** Shown when a new workspace would share a folder with files already in it. */
export function FilledFolderWarning() {
  return (
    <Alert severity="warning">
      This folder already has files in it. If you later delete this workspace and its folder,
      those files are deleted too. To keep them separate, change the name or location.
    </Alert>
  );
}
