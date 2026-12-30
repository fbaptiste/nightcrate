type Request = { path: string; name: string; confirmed: boolean };

/** The chosen folder holds files, and nothing was created: ask first. */
export function isFilledFolder(err: unknown): boolean {
  const detail = (err as { detail?: { code?: unknown } } | null)?.detail;
  return detail?.code === "folder_not_empty";
}

export async function createWorkspace(
  hasActive: boolean,
  request: Request,
  actions: {
    setupDatabase: (request: Request) => Promise<unknown>;
    createDatabase: (request: Request) => Promise<unknown>;
    activateDatabase: (path: string) => Promise<unknown>;
  },
) {
  if (hasActive) {
    await actions.createDatabase(request);
    await actions.activateDatabase(request.path);
  } else {
    await actions.setupDatabase(request);
  }
}
