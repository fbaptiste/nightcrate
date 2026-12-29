import { useEffect, useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import CircularProgress from "@mui/material/CircularProgress";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import List from "@mui/material/List";
import ListItem from "@mui/material/ListItem";
import ListItemText from "@mui/material/ListItemText";
import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Snackbar from "@mui/material/Snackbar";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchAdminInfo,
  fetchAdminStatus,
  fetchHealth,
  createDatabase,
  addExistingDatabase,
  activateDatabase,
  removeDatabase,
  reseedEquipment,
  type AdminStatus,
  type AppInfo,
  type ReseedResult,
  type WorkspaceProblem,
} from "@/api/admin";
import { ApiError } from "@/api/client";
import { FileBrowser } from "@/components/fits/FileBrowser";
import { baseName, joinPath, parentPath } from "@/lib/paths";
import CatalogsAdminSection from "@/components/dso/CatalogsAdminSection";
import CachesAdminSection from "@/components/admin/CachesAdminSection";
import StarCatalogAdminSection from "@/components/admin/StarCatalogAdminSection";
import { UpdatesAdminSection } from "@/components/admin/UpdatesAdminSection";
import { LanAdminSection } from "@/components/admin/LanAdminSection";
import BackToPlateSolve from "@/components/common/BackToPlateSolve";
import { useLocation } from "react-router-dom";
import { WorkspaceProblemDialog } from "@/components/workspace/WorkspaceProblemScreen";
import { useDeviceRole } from "@/lib/deviceRole";

function formatBytes(bytes: number | null): string {
  if (bytes === null) return "unknown";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function nameToFolder(name: string): string {
  const slug = name
    .replace(/[^a-zA-Z0-9 ]+/g, "")
    .trim()
    .replace(/ +/g, "_");
  return slug || "NightCrate";
}

interface InfoRowProps {
  label: string;
  value: string;
}

function InfoRow({ label, value }: InfoRowProps) {
  return (
    <Box sx={{ display: "flex", gap: 2, py: 0.75, alignItems: "baseline" }}>
      <Typography
        variant="body2"
        color="text.secondary"
        sx={{ minWidth: 160, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Typography variant="body2" sx={{ fontFamily: "monospace", wordBreak: "break-all" }}>
        {value}
      </Typography>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Create Database Dialog (with folder browser)
// ---------------------------------------------------------------------------

interface CreateDbDialogProps {
  open: boolean;
  onClose: () => void;
  onCreated: () => void;
  defaultDir: string;
  title: string;
  isAddExisting?: boolean;
}

function CreateDbDialog({
  open,
  onClose,
  onCreated,
  defaultDir,
  title,
  isAddExisting = false,
}: CreateDbDialogProps) {
  const [name, setName] = useState("");
  const [directory, setDirectory] = useState("");
  const [existingPath, setExistingPath] = useState("");
  const [browseOpen, setBrowseOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleOpen = () => {
    setName(isAddExisting ? "" : "My NightCrate");
    setDirectory(defaultDir);
    setExistingPath("");
    setError(null);
  };

  const fullPath = directory ? joinPath(directory, nameToFolder(name)) : "";

  const handleSubmit = async () => {
    setSubmitting(true);
    try {
      const path = isAddExisting ? existingPath : fullPath;
      if (isAddExisting) {
        await addExistingDatabase({ path, name });
        onCreated();
        onClose();
      } else {
        await createDatabase({ path, name });
        // Newly-created DBs activate immediately and reload so the whole app
        // rebinds to the new active database.
        await activateDatabase(path);
        window.location.reload();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Operation failed.");
      setSubmitting(false);
    }
  };

  const handleBrowseSelectDir = (dirPath: string) => {
    setDirectory(dirPath);
    setBrowseOpen(false);
  };

  const handleBrowseSelectWorkspace = (dirPath: string) => {
    setExistingPath(dirPath);
    if (!name.trim()) {
      const base = baseName(dirPath).replace(/_/g, " ");
      setName(base.charAt(0).toUpperCase() + base.slice(1));
    }
    setBrowseOpen(false);
  };

  const isValid = isAddExisting
    ? name.trim() && existingPath.trim()
    : name.trim() && fullPath;

  return (
    <>
      <Dialog
        open={open}
        onClose={onClose}
        fullWidth
        maxWidth="sm"
        TransitionProps={{ onEntered: handleOpen }}
      >
        <DialogTitle>{title}</DialogTitle>
        <DialogContent>
          <Box sx={{ pt: 1, display: "flex", flexDirection: "column", gap: 2 }}>
            <TextField
              label="Workspace Name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              fullWidth
              autoFocus
            />
            {isAddExisting ? (
              <Box sx={{ display: "flex", gap: 1, alignItems: "flex-start" }}>
                <TextField
                  label="Workspace Folder"
                  value={existingPath}
                  fullWidth
                  slotProps={{ input: { readOnly: true } }}
                  sx={{ "& .MuiInputBase-input": { cursor: "pointer" } }}
                  onClick={() => setBrowseOpen(true)}
                  helperText={
                    existingPath
                      ? undefined
                      : "Select a folder containing nightcrate.db"
                  }
                />
                <Button
                  variant="outlined"
                  onClick={() => setBrowseOpen(true)}
                  sx={{ whiteSpace: "nowrap", minWidth: 90, height: 56 }}
                >
                  Browse
                </Button>
              </Box>
            ) : (
              <>
                <Box sx={{ display: "flex", gap: 1 }}>
                  <TextField
                    label="Location"
                    value={directory}
                    fullWidth
                    slotProps={{ input: { readOnly: true } }}
                    sx={{ "& .MuiInputBase-input": { cursor: "pointer" } }}
                    onClick={() => setBrowseOpen(true)}
                  />
                  <Button
                    variant="outlined"
                    onClick={() => setBrowseOpen(true)}
                    sx={{ whiteSpace: "nowrap", minWidth: 90 }}
                  >
                    Browse
                  </Button>
                </Box>
                {fullPath && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ fontFamily: "monospace", wordBreak: "break-all", mt: -1 }}
                  >
                    {fullPath}
                  </Typography>
                )}
              </>
            )}
            {error && (
              <Alert severity="warning" onClose={() => setError(null)}>
                {error}
              </Alert>
            )}
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button
            variant="contained"
            onClick={handleSubmit}
            disabled={submitting || !isValid}
          >
            {submitting ? <CircularProgress size={20} color="inherit" /> : "Confirm"}
          </Button>
        </DialogActions>
      </Dialog>

      <FileBrowser
        open={browseOpen}
        onClose={() => setBrowseOpen(false)}
        onSelect={isAddExisting ? handleBrowseSelectWorkspace : handleBrowseSelectDir}
        title={isAddExisting ? "Select Workspace Folder" : "Select Location"}
        emptyMessage="No folders here"
        accept={[".db"]}
        directoryMode
        plainFolders
        allowNewFolder={!isAddExisting}
        startPath={isAddExisting ? existingPath || defaultDir : directory || defaultDir}
      />
    </>
  );
}

// ---------------------------------------------------------------------------
// Database Section
// ---------------------------------------------------------------------------

interface DatabaseSectionProps {
  status: AdminStatus;
  onMutate: (action: () => Promise<void>) => void;
}

function DatabaseSection({ status, onMutate }: DatabaseSectionProps) {
  const [createOpen, setCreateOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<{ path: string; name: string } | null>(null);
  const queryClient = useQueryClient();

  // New workspaces default to the folder holding the active one (beside it,
  // never inside it: deleting a folder deletes any workspace within).
  const activeDir = status.active_db?.path ? parentPath(status.active_db.path) : "~";

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin-status"] });
  };

  const handleActivate = (path: string) => {
    onMutate(async () => {
      await activateDatabase(path);
      window.location.reload();
    });
  };

  const handleRemoveConfirm = (deleteFile: boolean) => {
    if (!removeTarget) return;
    const path = removeTarget.path;
    setRemoveTarget(null);
    onMutate(async () => {
      await removeDatabase(path, deleteFile);
      invalidate();
    });
  };

  const activeDb = status.active_db;
  const sortedDatabases = [...status.known_databases].sort((a, b) =>
    a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" }),
  );

  return (
    <Box>
      {sortedDatabases.length > 0 && (
        <Box sx={{ mb: 2 }}>
          <Typography variant="body2" color="text.secondary" fontWeight={500} sx={{ mb: 1, textTransform: "uppercase", letterSpacing: "0.05em", fontSize: "0.7rem" }}>
            Known Databases
          </Typography>
          <List disablePadding>
            {sortedDatabases.map((db) => {
              const isActive = db.path === activeDb?.path;
              return (
                <ListItem
                  key={db.path}
                  disablePadding
                  sx={{
                    mb: 1,
                    px: 2,
                    py: 1,
                    borderRadius: 1,
                    border: 1,
                    borderColor: isActive ? "primary.main" : "divider",
                    bgcolor: isActive ? "action.selected" : "transparent",
                    opacity: db.available ? 1 : 0.55,
                    alignItems: "flex-start",
                  }}
                >
                  <ListItemText
                    // The secondary wraps a Box (a <div>) — render the wrapper
                    // as a <div> too, or React warns about <div> inside <p>.
                    slotProps={{ secondary: { component: "div" } }}
                    primary={
                      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                        <Typography variant="body2" fontWeight={500} sx={{ fontStyle: db.available ? "normal" : "italic" }}>
                          {db.name}
                        </Typography>
                        {isActive && (
                          <Chip label="Active" size="small" color="primary" />
                        )}
                        {!db.available && (
                          <Typography variant="caption" color="text.secondary">(not found)</Typography>
                        )}
                      </Box>
                    }
                    secondary={
                      <Box>
                        <Typography
                          component="span"
                          variant="caption"
                          sx={{ fontFamily: "monospace", display: "block", wordBreak: "break-all", fontStyle: db.available ? "normal" : "italic" }}
                        >
                          {db.path}
                        </Typography>
                        {db.available && (
                          <Typography component="span" variant="caption" color="text.secondary">
                            {formatBytes(db.size_bytes)}
                          </Typography>
                        )}
                      </Box>
                    }
                  />
                  <Box sx={{ display: "flex", gap: 1, ml: 1, flexShrink: 0, alignItems: "center", pt: 0.5 }}>
                    <Button
                      size="small"
                      variant="outlined"
                      disabled={!db.available || isActive}
                      onClick={() => handleActivate(db.path)}
                    >
                      Activate
                    </Button>
                    <Button
                      size="small"
                      variant="outlined"
                      color="warning"
                      disabled={isActive}
                      onClick={() => setRemoveTarget({ path: db.path, name: db.name })}
                    >
                      Remove
                    </Button>
                  </Box>
                </ListItem>
              );
            })}
          </List>
        </Box>
      )}

      <Box sx={{ display: "flex", gap: 2 }}>
        <Button variant="contained" onClick={() => setCreateOpen(true)}>
          Create New Database
        </Button>
        <Button variant="outlined" onClick={() => setAddOpen(true)}>
          Add Existing Database
        </Button>
      </Box>

      <CreateDbDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={invalidate}
        defaultDir={activeDir}
        title="Create New Database"
      />
      <CreateDbDialog
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onCreated={invalidate}
        defaultDir={activeDir}
        title="Add Existing Database"
        isAddExisting
      />

      {/* Remove confirmation dialog */}
      <Dialog
        open={removeTarget !== null}
        onClose={() => setRemoveTarget(null)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>Remove Database</DialogTitle>
        <DialogContent>
          <Typography variant="body2" sx={{ mb: 1 }}>
            Remove <strong>{removeTarget?.name}</strong> from the known databases list?
          </Typography>
          <Typography variant="caption" color="text.secondary" sx={{ fontFamily: "monospace", wordBreak: "break-all" }}>
            {removeTarget?.path}
          </Typography>
        </DialogContent>
        <DialogActions sx={{ flexDirection: "column", alignItems: "stretch", gap: 1, px: 3, pb: 2 }}>
          <Button
            variant="outlined"
            onClick={() => handleRemoveConfirm(false)}
          >
            Remove from list only
          </Button>
          <Button
            variant="contained"
            color="warning"
            onClick={() => handleRemoveConfirm(true)}
          >
            Remove and delete file (irreversible)
          </Button>
          <Button onClick={() => setRemoveTarget(null)}>
            Cancel
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Admin Page
// ---------------------------------------------------------------------------

export function AdminPage() {
  const location = useLocation();
  const deviceRole = useDeviceRole();
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [reseeding, setReseeding] = useState(false);
  const [reseedResult, setReseedResult] = useState<ReseedResult | null>(null);
  const [workspaceProblem, setWorkspaceProblem] = useState<WorkspaceProblem | null>(null);

  const infoQuery = useQuery({
    queryKey: ["admin-info"],
    queryFn: fetchAdminInfo,
  });

  const statusQuery = useQuery({
    queryKey: ["admin-status"],
    queryFn: fetchAdminStatus,
  });

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    staleTime: Infinity,
  });

  const info: AppInfo | undefined = infoQuery.data;
  const status: AdminStatus | undefined = statusQuery.data;
  const appVersion = healthQuery.data?.version ?? "...";

  const handleMutate = async (action: () => Promise<void>) => {
    try {
      await action();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const detail = err.detail as {
          code?: string;
          problem?: WorkspaceProblem;
          running?: Array<{ label?: string }>;
        };
        if (detail?.problem) {
          setWorkspaceProblem(detail.problem);
          return;
        }
        if (detail?.code === "work_running") {
          const labels = (detail.running ?? [])
            .map((item) => item.label)
            .filter((label): label is string => Boolean(label));
          const joined =
            labels.length < 2
              ? labels[0] ?? "Work"
              : labels.length === 2
                ? `${labels[0]} and ${labels[1]}`
                : `${labels.slice(0, -1).join(", ")} and ${labels.at(-1)}`;
          const verb = labels.length <= 1 ? "is" : "are";
          setErrorMsg(
            `Can't switch workspaces yet: ${joined} ${verb} running. ` +
              "Wait for it to finish, or cancel it, then try again.",
          );
          return;
        }
      }
      if (err instanceof ApiError && typeof err.detail === "string" && err.detail) {
        setErrorMsg(err.detail);
        return;
      }
      setErrorMsg(err instanceof Error ? err.message : "Operation failed.");
    }
  };

  useEffect(() => {
    if (!location.hash) return;
    const element = document.getElementById(location.hash.slice(1));
    element?.scrollIntoView({ block: "start" });
  }, [location.hash]);

  return (
    <Box sx={{ p: 3, width: "100%", maxWidth: 900, mx: "auto" }}>
      <BackToPlateSolve />
      <Typography variant="h5" sx={{ mb: 3 }}>
        Admin
      </Typography>

      <Typography variant="h6" sx={{ mb: 1 }}>
        App Info
      </Typography>
      <Paper sx={{ p: 2, mb: 3 }}>
        {infoQuery.isLoading && <CircularProgress size={20} />}
        {info && (
          <Box>
            <InfoRow label="Config File" value={info.config_file} />
            <InfoRow label="App Data Directory" value={info.app_data_dir} />
            <InfoRow label="Backend Root" value={info.backend_root} />
            <InfoRow label="Seed Data" value={info.seed_data_dir} />
            {info.workspace_dir && (
              <InfoRow label="Workspace" value={info.workspace_dir} />
            )}
            {info.projects_dir && (
              <InfoRow label="Project Data" value={info.projects_dir} />
            )}
            <InfoRow label="Python Version" value={info.python_version} />
            <InfoRow label="App Version" value={appVersion} />
            {info.log_dir && <InfoRow label="Log Files" value={info.log_dir} />}
            {info.licences_dir && (
              <Box sx={{ display: "flex", gap: 2, py: 0.75, alignItems: "baseline" }}>
                <Typography variant="body2" color="text.secondary" sx={{ minWidth: 160 }}>Licences</Typography>
                <Typography variant="body2" sx={{ fontFamily: "monospace", wordBreak: "break-all" }}>{info.licences_dir} · <Link href={`https://github.com/fbaptiste/nightcrate/tree/v${appVersion}`} target="_blank" rel="noopener">source</Link></Typography>
              </Box>
            )}
          </Box>
        )}
      </Paper>

      <UpdatesAdminSection />

      {deviceRole === "host" && <LanAdminSection />}

      <Typography variant="h6" sx={{ mb: 1 }}>
        Workspace Management
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        Each workspace is a self-contained folder with a database and project
        files. The entire folder is portable — you can move or back it up as a
        unit.
      </Typography>
      <Paper sx={{ p: 2 }}>
        {statusQuery.isLoading && <CircularProgress size={20} />}
        {status && <DatabaseSection status={status} onMutate={handleMutate} />}
      </Paper>

      {/* Seed Data Section */}
      <Typography variant="h6" sx={{ mb: 1, mt: 3 }}>
        Seed Data
      </Typography>
      <Paper sx={{ p: 2 }}>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Re-run the equipment seed loader to pick up new or updated seed data.
          User-modified equipment will not be overwritten.
        </Typography>
        <Button
          variant="contained"
          onClick={async () => {
            setReseeding(true);
            setReseedResult(null);
            try {
              const result = await reseedEquipment();
              setReseedResult(result);
            } catch (err) {
              setErrorMsg(err instanceof Error ? err.message : "Re-seed failed");
            } finally {
              setReseeding(false);
            }
          }}
          disabled={reseeding}
        >
          {reseeding ? <CircularProgress size={20} color="inherit" /> : "Re-seed Equipment Data"}
        </Button>
        {reseedResult && (
          <Box sx={{ mt: 2, p: 1.5, bgcolor: "action.hover", borderRadius: 1 }}>
            <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
              {reseedResult.total_inserted} inserted, {reseedResult.total_updated} updated,{" "}
              {reseedResult.total_unchanged} unchanged, {reseedResult.total_skipped} skipped
            </Typography>
            {Object.entries(reseedResult.tables).map(([table, tr]) => (
              <Typography key={table} variant="caption" sx={{ display: "block", fontFamily: "monospace" }}>
                {table}: {tr.inserted} ins, {tr.updated} upd
                {tr.skipped_user_modified.length > 0 && `, ${tr.skipped_user_modified.length} skipped`}
                {tr.orphaned.length > 0 && `, ${tr.orphaned.length} orphaned`}
              </Typography>
            ))}
          </Box>
        )}
      </Paper>


      <CatalogsAdminSection />

      <StarCatalogAdminSection />

      <CachesAdminSection />


      <Snackbar
        open={errorMsg !== null}
        autoHideDuration={6000}
        onClose={() => setErrorMsg(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
      >
        <Alert severity="warning" onClose={() => setErrorMsg(null)} sx={{ width: "100%" }}>
          {errorMsg}
        </Alert>
      </Snackbar>
      <WorkspaceProblemDialog problem={workspaceProblem} currentVersion={appVersion} open={workspaceProblem !== null} onClose={() => setWorkspaceProblem(null)} />
    </Box>
  );
}
