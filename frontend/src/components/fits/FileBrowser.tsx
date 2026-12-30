import { isAppBundle } from "@/lib/appBundle";
import { useEffect, useRef, useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Breadcrumbs from "@mui/material/Breadcrumbs";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import CircularProgress from "@mui/material/CircularProgress";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Divider from "@mui/material/Divider";
import Link from "@mui/material/Link";
import List from "@mui/material/List";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import AccountTreeIcon from "@mui/icons-material/AccountTree";
import CreateNewFolderIcon from "@mui/icons-material/CreateNewFolder";
import FolderIcon from "@mui/icons-material/Folder";
import FolderZipIcon from "@mui/icons-material/FolderZip";
import ImageIcon from "@mui/icons-material/Image";
import InsertDriveFileIcon from "@mui/icons-material/InsertDriveFile";
import LinkIcon from "@mui/icons-material/Link";
import StorageIcon from "@mui/icons-material/Storage";
import HomeIcon from "@mui/icons-material/Home";
import {
  browseArchive,
  browseDirectory,
  browseProject,
  fetchVolumes,
  type ArchiveBrowseResult,
  type BrowseResult,
  type ProjectBrowseResult,
  type VolumeEntry,
} from "@/api/files";
import { createFolder } from "@/api/admin";
import { isVirtualPath } from "@/api/images";
import { baseName, joinPath, parentPath, pathCrumbs } from "@/lib/paths";
import { useSettingsStore } from "@/stores/settingsStore";

interface Props {
  open: boolean;
  onClose: () => void;
  onSelect: (path: string, displayName?: string) => void;
  /** Currently displayed file path — browser opens to its directory with it pre-selected. */
  activePath?: string;
  /** Extension filter (e.g. ``[".txt"]``). Undefined = default image extensions. */
  accept?: string[];
  /** Dialog title. Defaults to "Open Image File" for backward compatibility. */
  title?: string;
  /** Empty-state message. Defaults to image-viewer wording. */
  emptyMessage?: string;
  /**
   * Select a directory instead of a file. The primary action returns the
   * currently-displayed directory path (`onSelect(dir)`); file rows become
   * non-selectable context. Archives / PixInsight projects can't be chosen.
   */
  directoryMode?: boolean;
  selectAppBundle?: boolean;
  /**
   * Open at this folder instead of the last one browsed. Browsing from here
   * doesn't change the folder the other browsers remember.
   */
  startPath?: string;
  /**
   * Plain folders only: archives and PixInsight projects are hidden, since
   * they can't hold a workspace.
   */
  plainFolders?: boolean;
  /** Offer "New Folder", made inside the folder shown. */
  allowNewFolder?: boolean;
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function FileBrowser({
  open,
  onClose,
  onSelect,
  activePath,
  accept,
  title = "Open Image File",
  emptyMessage = "No directories or image files here",
  directoryMode = false,
  selectAppBundle = false,
  startPath,
  plainFolders = false,
  allowNewFolder = false,
}: Props) {
  const { settings, update } = useSettingsStore();
  const initialPath = settings?.last_browse_path ?? "~";
  const favorites = settings?.browser_favorites ?? [];

  const [currentPath, setCurrentPath] = useState(initialPath);
  const [result, setResult] = useState<BrowseResult | null>(null);
  const [volumes, setVolumes] = useState<VolumeEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [selectedDisplayName, setSelectedDisplayName] = useState<string | null>(null);
  const [newFolderName, setNewFolderName] = useState<string | null>(null);

  // Project browsing state
  const [activeProject, setActiveProject] = useState<string | null>(null);
  const [projectResult, setProjectResult] = useState<ProjectBrowseResult | null>(null);
  const [projectLoading, setProjectLoading] = useState(false);

  // Archive browsing state
  const [activeArchive, setActiveArchive] = useState<string | null>(null);
  const [archiveSubdir, setArchiveSubdir] = useState<string>("");
  const [archiveResult, setArchiveResult] = useState<ArchiveBrowseResult | null>(null);
  const [archiveLoading, setArchiveLoading] = useState(false);
  const navTimestamp = useRef(0);

  // Context menu state
  const [contextMenu, setContextMenu] = useState<{ mouseX: number; mouseY: number; folderName: string; folderPath: string } | null>(null);

  // Keep a ref to the latest settings so the browse effect can read it
  // without adding settings to its dependency array (which would loop).
  const settingsRef = useRef(settings);
  settingsRef.current = settings;

  // Sync initial path when settings load
  const initializedRef = useRef(false);
  useEffect(() => {
    if (settings?.last_browse_path && !initializedRef.current && !startPath) {
      setCurrentPath(settings.last_browse_path);
      initializedRef.current = true;
    }
  }, [settings?.last_browse_path, startPath]);

  // When dialog opens with an active file, navigate to its directory and pre-select it
  const pendingSelect = useRef<string | null>(null);
  const selectedFileRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!open) return;
    setNewFolderName(null);
    if (startPath) {
      setCurrentPath(startPath);
      setSelectedFile(null);
      setActiveProject(null);
      setActiveArchive(null);
      return;
    }
    if (activePath && !isVirtualPath(activePath)) {
      const parentDir = parentPath(activePath);
      pendingSelect.current = activePath;
      needsScroll.current = true;
      setSelectedFile(activePath);
      setSelectedDisplayName(null);
      setActiveProject(null);
      setActiveArchive(null);
      setCurrentPath(parentDir);
    }
  }, [open]);  // eslint-disable-line react-hooks/exhaustive-deps

  // Fetch volumes once when dialog opens
  useEffect(() => {
    if (!open) return;
    fetchVolumes().then(setVolumes).catch(() => {});
  }, [open]);

  // Fetch directory contents when path changes
  useEffect(() => {
    if (!open) return;
    setLoading(true);
    setError(null);
    // Don't clear selection if we're navigating to pre-select a file
    if (!pendingSelect.current) {
      setSelectedFile(null);
    }
    // A slower answer for a folder left behind must not replace this one.
    let current = true;
    browseDirectory(currentPath, accept)
      .then((data) => {
        if (!current) return;
        setResult(data);
        setLoading(false);
        pendingSelect.current = null;
        // Persist last browsed path
        const s = settingsRef.current;
        if (!startPath && s && data.path !== s.last_browse_path) {
          update({ last_browse_path: data.path });
        }
      })
      .catch((err) => {
        if (!current) return;
        setError(String(err));
        setLoading(false);
        pendingSelect.current = null;
      });
    return () => {
      current = false;
    };
  }, [currentPath, open]);

  // Scroll the pre-selected file into view after the list renders (initial open only)
  const needsScroll = useRef(false);
  useEffect(() => {
    if (needsScroll.current && result && selectedFileRef.current) {
      needsScroll.current = false;
      selectedFileRef.current.scrollIntoView({ block: "center" });
    }
  }, [result]);

  // Fetch project contents when entering a project
  useEffect(() => {
    if (!activeProject) {
      setProjectResult(null);
      return;
    }
    setProjectLoading(true);
    setSelectedFile(null);
    browseProject(activeProject)
      .then((data) => {
        setProjectResult(data);
        setProjectLoading(false);
      })
      .catch((err) => {
        setError(String(err));
        setProjectLoading(false);
        setActiveProject(null);
      });
  }, [activeProject]);

  // Fetch archive contents when entering/navigating within an archive
  useEffect(() => {
    if (!activeArchive) {
      setArchiveResult(null);
      return;
    }
    setArchiveLoading(true);
    setSelectedFile(null);
    browseArchive(activeArchive, archiveSubdir, accept)
      .then((data) => {
        setArchiveResult(data);
        setArchiveLoading(false);
      })
      .catch((err) => {
        setError(err.message || "Failed to browse archive");
        setArchiveLoading(false);
        setActiveArchive(null);
      });
  }, [activeArchive, archiveSubdir]);

  function navigateTo(path: string) {
    navTimestamp.current = Date.now();
    setCurrentPath(path);
    setSelectedFile(null);
    setSelectedDisplayName(null);
    setActiveProject(null);
    setActiveArchive(null);
    setArchiveSubdir("");
    setArchiveResult(null);
  }

  function handleOpen() {
    if (directoryMode) {
      // Inside an archive, select the archive itself or a directory within it,
      // as the `archive::entry` virtual path the rest of the app speaks. Ingest
      // walks archives and reads entries straight out of them.
      if (activeArchive) {
        onSelect(archiveSubdir ? `${activeArchive}::${archiveSubdir}` : activeArchive);
        onClose();
        return;
      }
      // Otherwise the currently-displayed real directory (never a PI project).
      if (result?.path && !activeProject) {
        onSelect(result.path);
        onClose();
      }
      return;
    }
    if (selectedFile) {
      onSelect(selectedFile, selectedDisplayName ?? undefined);
      onClose();
    }
  }

  async function handleCreateFolder() {
    const name = newFolderName?.trim();
    if (!name || !result?.path) return;
    try {
      const created = await createFolder(joinPath(result.path, name));
      setNewFolderName(null);
      navigateTo(created.path);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't create the folder.");
    }
  }

  function handleFolderContextMenu(e: React.MouseEvent, folderName: string, folderPath: string) {
    e.preventDefault();
    // Favorites live in the workspace's settings; first-run setup has none.
    if (!settings) return;
    setContextMenu({ mouseX: e.clientX, mouseY: e.clientY, folderName, folderPath });
  }

  function handleAddFavorite() {
    if (!contextMenu) return;
    const alreadyExists = favorites.some((f) => f.path === contextMenu.folderPath);
    if (!alreadyExists) {
      update({
        browser_favorites: [...favorites, { name: contextMenu.folderName, path: contextMenu.folderPath }],
      });
    }
    setContextMenu(null);
  }

  function handleRemoveFavorite(path: string) {
    update({ browser_favorites: favorites.filter((f) => f.path !== path) });
  }

  const crumbs = result ? pathCrumbs(result.path) : [];
  const projects = plainFolders ? [] : (result?.projects ?? []);
  const archives = plainFolders ? [] : (result?.archives ?? []);

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent
        sx={{ display: "flex", gap: 0, p: 0, minHeight: 450, overflow: "hidden" }}
      >
        {/* Volumes sidebar */}
        <Box
          sx={{
            width: 160,
            flexShrink: 0,
            borderRight: 1,
            borderColor: "divider",
            overflowY: "auto",
            bgcolor: "action.hover",
          }}
        >
          <List dense disablePadding>
            {volumes.map((vol) => (
              <ListItemButton
                key={vol.path}
                selected={result?.path.startsWith(vol.path) ?? false}
                onClick={() => navigateTo(vol.path)}
                sx={{ py: 0.75 }}
              >
                <ListItemIcon sx={{ minWidth: 28 }}>
                  {vol.name.startsWith("~") ? (
                    <HomeIcon fontSize="small" />
                  ) : (
                    <StorageIcon fontSize="small" />
                  )}
                </ListItemIcon>
                <ListItemText
                  primary={vol.name}
                  primaryTypographyProps={{ fontSize: "0.8rem", noWrap: true }}
                />
              </ListItemButton>
            ))}
          </List>
        </Box>

        <Divider orientation="vertical" flexItem />

        {/* Main file listing */}
        <Box sx={{ flexGrow: 1, display: "flex", flexDirection: "column", minWidth: 0, p: 1.5 }}>
          {/* Favorites pills */}
          {favorites.length > 0 && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5, pb: 1 }}>
              {favorites.map((fav) => (
                <Tooltip key={fav.path} title={fav.path} arrow>
                  <Chip
                    label={fav.name}
                    size="small"
                    onClick={() => navigateTo(fav.path)}
                    onDelete={() => handleRemoveFavorite(fav.path)}
                    sx={{ fontSize: "0.75rem" }}
                  />
                </Tooltip>
              ))}
            </Box>
          )}

          {/* Breadcrumb navigation */}
          {result && (
            <Breadcrumbs sx={{ pb: 1, fontSize: "0.8rem", "& ol": { flexWrap: "wrap", rowGap: 0.5 }, "& li": { whiteSpace: "nowrap" } }}>
              {crumbs.map((crumb, i) => {
                const isLast = i === crumbs.length - 1 && !activeProject && !activeArchive;
                return isLast ? (
                  <Typography key={crumb.path} color="text.primary" sx={{ fontSize: "0.8rem" }}>
                    {crumb.name}
                  </Typography>
                ) : (
                  <Link
                    key={crumb.path}
                    component="button"
                    underline="hover"
                    color="inherit"
                    onClick={() => navigateTo(crumb.path)}
                    sx={{ fontSize: "0.8rem" }}
                  >
                    {crumb.name}
                  </Link>
                );
              })}
              {activeProject && (
                <Typography color="text.primary" sx={{ fontSize: "0.8rem" }}>
                  {baseName(activeProject)}
                </Typography>
              )}
              {activeArchive && (
                <Chip
                  icon={<FolderZipIcon sx={{ fontSize: "0.85rem" }} />}
                  label={baseName(activeArchive)}
                  size="small"
                  onClick={() => setArchiveSubdir("")}
                  sx={{ fontSize: "0.75rem", height: 20 }}
                />
              )}
              {activeArchive && archiveSubdir && archiveSubdir.split("/").filter(Boolean).map((seg, i, parts) => {
                const subPath = parts.slice(0, i + 1).join("/");
                const isLast = i === parts.length - 1;
                return isLast ? (
                  <Typography key={subPath} color="text.primary" sx={{ fontSize: "0.8rem" }}>
                    {seg}
                  </Typography>
                ) : (
                  <Link
                    key={subPath}
                    component="button"
                    underline="hover"
                    color="inherit"
                    onClick={() => setArchiveSubdir(subPath)}
                    sx={{ fontSize: "0.8rem" }}
                  >
                    {seg}
                  </Link>
                );
              })}
            </Breadcrumbs>
          )}

          {loading && (
            <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
              <CircularProgress size={28} />
            </Box>
          )}

          {error && (
            <Alert severity="warning" variant="outlined" sx={{ fontSize: "0.85rem" }}>{error}</Alert>
          )}

          {newFolderName !== null && (
            <Box sx={{ display: "flex", gap: 1, pb: 1 }}>
              <TextField
                size="small"
                label="New folder name"
                value={newFolderName}
                onChange={(e) => setNewFolderName(e.target.value)}
                fullWidth
                autoFocus
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleCreateFolder();
                  if (e.key === "Escape") {
                    e.stopPropagation();
                    setNewFolderName(null);
                  }
                }}
              />
              <Button
                size="small"
                variant="contained"
                onClick={() => void handleCreateFolder()}
                disabled={!newFolderName.trim()}
              >
                Create
              </Button>
              <Button size="small" onClick={() => setNewFolderName(null)}>
                Cancel
              </Button>
            </Box>
          )}

          {result && !loading && !activeProject && !activeArchive && (
            <List
              dense
              sx={{
                flexGrow: 1,
                overflow: "auto",
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              {/* Parent directory */}
              {result.parent && (
                <ListItemButton onClick={() => navigateTo(result.parent!)}>
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <FolderIcon fontSize="small" />
                  </ListItemIcon>
                  <ListItemText primary=".." primaryTypographyProps={{ fontSize: "0.85rem" }} />
                </ListItemButton>
              )}

              {/* Directories */}
              {result.dirs.map((dir) => (
                <ListItemButton
                  key={dir.path}
                  selected={selectedFile === dir.path}
                  onClick={() => {
                    if (selectAppBundle && isAppBundle(dir.name)) {
                      setSelectedFile(dir.path);
                      setSelectedDisplayName(null);
                    } else {
                      navigateTo(dir.path);
                    }
                  }}
                  onDoubleClick={() => {
                    if (selectAppBundle && isAppBundle(dir.name)) {
                      onSelect(dir.path);
                      onClose();
                    }
                  }}
                  onContextMenu={(e) => handleFolderContextMenu(e, dir.name, dir.path)}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <FolderIcon fontSize="small" />
                  </ListItemIcon>
                  <ListItemText
                    primary={dir.name}
                    primaryTypographyProps={{ fontSize: "0.85rem" }}
                  />
                </ListItemButton>
              ))}

              {/* PixInsight projects */}
              {projects.map((proj) => (
                <ListItemButton
                  key={proj.path}
                  onClick={() => { navTimestamp.current = Date.now(); setActiveProject(proj.path); }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <AccountTreeIcon fontSize="small" color="primary" />
                  </ListItemIcon>
                  <ListItemText
                    primary={proj.name}
                    secondary="PixInsight Project"
                    primaryTypographyProps={{ fontSize: "0.85rem" }}
                    secondaryTypographyProps={{ fontSize: "0.7rem" }}
                  />
                </ListItemButton>
              ))}

              {/* Archives */}
              {archives.map((archive) => (
                <ListItemButton
                  key={archive.path}
                  onClick={() => {
                    navTimestamp.current = Date.now();
                    setActiveArchive(archive.path);
                    setArchiveSubdir("");
                  }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <FolderZipIcon fontSize="small" color="primary" />
                  </ListItemIcon>
                  <ListItemText
                    primary={archive.name}
                    secondary="Archive"
                    primaryTypographyProps={{ fontSize: "0.85rem" }}
                    secondaryTypographyProps={{ fontSize: "0.7rem" }}
                  />
                </ListItemButton>
              ))}

              {/* Image files (context-only in directory mode) */}
              {result.files.map((file) => (
                <ListItemButton
                  key={file.path}
                  ref={selectedFile === file.path ? selectedFileRef : undefined}
                  selected={!directoryMode && selectedFile === file.path}
                  disableRipple={directoryMode}
                  onClick={() => {
                    if (directoryMode) return;
                    setSelectedFile(file.path);
                    setSelectedDisplayName(null);
                  }}
                  onDoubleClick={() => {
                    if (directoryMode) return;
                    if (Date.now() - navTimestamp.current > 500) {
                      onSelect(file.path);
                      onClose();
                    }
                  }}
                >
                  <ListItemIcon sx={{ minWidth: 36 }}>
                    <InsertDriveFileIcon fontSize="small" />
                  </ListItemIcon>
                  <ListItemText
                    primary={file.name}
                    secondary={formatSize(file.size)}
                    primaryTypographyProps={{
                      fontSize: "0.85rem",
                      fontFamily: "monospace",
                    }}
                    secondaryTypographyProps={{ fontSize: "0.75rem" }}
                  />
                </ListItemButton>
              ))}

              {/* Empty state */}
              {result.dirs.length === 0 && result.files.length === 0 && projects.length === 0 && archives.length === 0 && (
                <Typography sx={{ p: 2 }} color="text.secondary" variant="body2">
                  {emptyMessage}
                </Typography>
              )}
            </List>
          )}

          {/* Project image listing */}
          {activeProject && !projectLoading && projectResult && (
            <List
              dense
              sx={{
                flexGrow: 1,
                overflow: "auto",
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              {/* Back to directory */}
              <ListItemButton onClick={() => setActiveProject(null)}>
                <ListItemIcon sx={{ minWidth: 36 }}>
                  <FolderIcon fontSize="small" />
                </ListItemIcon>
                <ListItemText primary=".." primaryTypographyProps={{ fontSize: "0.85rem" }} />
              </ListItemButton>

              {projectResult.images.map((img) => {
                const virtualPath = `${activeProject}::${img.index}`;
                const meta = [img.filter, img.object, img.exposure ? `${img.exposure}s` : null]
                  .filter(Boolean)
                  .join(" · ");
                return (
                  <ListItemButton
                    key={img.index}
                    selected={selectedFile === virtualPath}
                    onClick={() => { setSelectedFile(virtualPath); setSelectedDisplayName(img.name); }}
                    onDoubleClick={() => { if (Date.now() - navTimestamp.current > 500) { onSelect(virtualPath, img.name); onClose(); } }}
                  >
                    <ListItemIcon sx={{ minWidth: 36 }}>
                      {img.source === "referenced" ? (
                        <LinkIcon fontSize="small" />
                      ) : (
                        <ImageIcon fontSize="small" />
                      )}
                    </ListItemIcon>
                    <ListItemText
                      primary={img.name}
                      secondary={meta || (img.source === "referenced" ? "Referenced XISF" : "Embedded")}
                      primaryTypographyProps={{ fontSize: "0.85rem" }}
                      secondaryTypographyProps={{ fontSize: "0.7rem" }}
                    />
                    <Chip
                      label={img.source === "referenced" ? "ref" : "emb"}
                      size="small"
                      variant="outlined"
                      sx={{ fontSize: "0.65rem", height: 18, ml: 1 }}
                    />
                  </ListItemButton>
                );
              })}
            </List>
          )}

          {activeProject && projectLoading && (
            <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
              <CircularProgress size={28} />
            </Box>
          )}

          {/* Archive browse listing */}
          {activeArchive && !archiveLoading && archiveResult && (
            <List
              dense
              sx={{
                flexGrow: 1,
                overflow: "auto",
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              {/* Back: go up within archive or exit archive */}
              <ListItemButton
                onClick={() => {
                  if (archiveResult.parent !== null) {
                    setArchiveSubdir(archiveResult.parent);
                  } else {
                    setActiveArchive(null);
                    setArchiveSubdir("");
                    setArchiveResult(null);
                  }
                }}
              >
                <ListItemIcon sx={{ minWidth: 36 }}>
                  <FolderIcon fontSize="small" />
                </ListItemIcon>
                <ListItemText primary=".." primaryTypographyProps={{ fontSize: "0.85rem" }} />
              </ListItemButton>

              {/* Archive directories */}
              {archiveResult.dirs.map((dir) => {
                const dirPath = archiveResult.subdir
                  ? `${archiveResult.subdir}/${dir.name}`
                  : dir.name;
                return (
                  <ListItemButton
                    key={dir.name}
                    onClick={() => setArchiveSubdir(dirPath)}
                  >
                    <ListItemIcon sx={{ minWidth: 36 }}>
                      <FolderIcon fontSize="small" />
                    </ListItemIcon>
                    <ListItemText
                      primary={dir.name}
                      primaryTypographyProps={{ fontSize: "0.85rem" }}
                    />
                  </ListItemButton>
                );
              })}

              {/* Archive files */}
              {archiveResult.files.map((file) => {
                const entryPath = archiveResult.subdir
                  ? `${archiveResult.subdir}/${file.name}`
                  : file.name;
                const virtualPath = `${activeArchive}::${entryPath}`;
                const sizeLabel = file.size !== null
                  ? formatSize(file.size)
                  : undefined;
                return (
                  <ListItemButton
                    key={file.name}
                    selected={selectedFile === virtualPath}
                    onClick={() => {
                      setSelectedFile(virtualPath);
                      setSelectedDisplayName(file.name);
                    }}
                    onDoubleClick={() => {
                      if (Date.now() - navTimestamp.current <= 500) return;
                      onSelect(virtualPath, file.name);
                      onClose();
                    }}
                  >
                    <ListItemIcon sx={{ minWidth: 36 }}>
                      <InsertDriveFileIcon fontSize="small" />
                    </ListItemIcon>
                    <ListItemText
                      primary={file.name}
                      secondary={sizeLabel}
                      primaryTypographyProps={{
                        fontSize: "0.85rem",
                        fontFamily: "monospace",
                      }}
                      secondaryTypographyProps={{ fontSize: "0.75rem" }}
                    />
                  </ListItemButton>
                );
              })}

              {/* Empty archive directory */}
              {archiveResult.dirs.length === 0 && archiveResult.files.length === 0 && (
                <Typography sx={{ p: 2 }} color="text.secondary" variant="body2">
                  No files in this archive directory
                </Typography>
              )}
            </List>
          )}

          {activeArchive && archiveLoading && (
            <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
              <CircularProgress size={28} />
            </Box>
          )}
        </Box>

        {/* Right-click context menu for folders */}
        <Menu
          open={contextMenu !== null}
          onClose={() => setContextMenu(null)}
          anchorReference="anchorPosition"
          anchorPosition={
            contextMenu ? { top: contextMenu.mouseY, left: contextMenu.mouseX } : undefined
          }
        >
          <MenuItem onClick={handleAddFavorite}>
            Add to favorites
          </MenuItem>
        </Menu>
      </DialogContent>
      <DialogActions>
        {allowNewFolder && (
          <Button
            startIcon={<CreateNewFolderIcon />}
            onClick={() => setNewFolderName("")}
            disabled={!result?.path || loading || newFolderName !== null}
            sx={{ mr: "auto" }}
          >
            New Folder
          </Button>
        )}
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          onClick={handleOpen}
          disabled={
            directoryMode
              ? (!activeArchive && (!result?.path || !!activeProject)) ||
                loading ||
                archiveLoading
              : !selectedFile
          }
        >
          {directoryMode
            ? activeArchive
              ? "Select This Archive Folder"
              : "Select This Folder"
            : "Open"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
