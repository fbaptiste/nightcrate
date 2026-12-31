/**
 * Removing a target from the wishlist, shared by every star button.
 *
 * Deleting the favourite also deletes its assignments with their date ranges
 * and notes, so a target that has any is confirmed first. One without
 * assignments is removed at once: starring it again restores it.
 */
import { useRef, useState, type ReactNode } from "react";
import Button from "@mui/material/Button";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogContentText from "@mui/material/DialogContentText";
import DialogTitle from "@mui/material/DialogTitle";
import { ApiError } from "@/api/client";
import { fetchFavoritesFull, useRemoveFavorite } from "@/api/wishlist";
import { removalTarget, wishlistRemovalWarning } from "@/lib/wishlistRemoval";

export function useRemoveFromWishlist(): {
  requestRemove: (dsoId: number) => Promise<void>;
  confirmDialog: ReactNode;
} {
  const removeFavorite = useRemoveFavorite();
  const [open, setOpen] = useState(false);
  // Kept after closing, so the text doesn't change while the dialog fades out.
  const [pending, setPending] = useState<ReturnType<typeof removalTarget> | null>(null);
  const [busy, setBusy] = useState(false);
  const checking = useRef(false);

  const checkAssignments = async (dsoId: number, changed: boolean) => {
    // A fresh request avoids reusing a query started before the conflict.
    try {
      const { items } = await fetchFavoritesFull();
      return removalTarget(dsoId, items, changed);
    } catch {
      return removalTarget(dsoId, [], changed);
    }
  };

  const requestRemove = async (dsoId: number, confirmedCount?: number, retry = false) => {
    if (checking.current) return;
    checking.current = true;
    setBusy(true);
    try {
      let assignments = confirmedCount;
      if (assignments === undefined) {
        const next = await checkAssignments(dsoId, retry && !!pending?.changed);
        if (retry || next.assignments !== 0) {
          setPending(next);
          setOpen(true);
          return;
        }
        assignments = 0;
      }
      try {
        await removeFavorite.mutateAsync({ dsoId, assignments });
        setOpen(false);
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) {
          setPending(removalTarget(dsoId, [], true));
          setOpen(true);
          setPending(await checkAssignments(dsoId, true));
        } else {
          setOpen(false);
        }
      }
    } finally {
      checking.current = false;
      setBusy(false);
    }
  };

  const confirmDialog = (
    <Dialog open={open} onClose={() => setOpen(false)} maxWidth="xs" fullWidth>
      <DialogTitle>Remove {pending?.name} from your wishlist?</DialogTitle>
      <DialogContent>
        <DialogContentText>
          {pending && (
            wishlistRemovalWarning(pending.assignments, pending.changed) ?? "There are no assignments."
          )}
        </DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button onClick={() => setOpen(false)}>Cancel</Button>
        <Button
          color="warning"
          variant="contained"
          disabled={busy}
          onClick={() => {
            if (pending) void requestRemove(pending.dsoId, pending.assignments ?? undefined, true);
          }}
        >
          {pending?.assignments === null ? "Check again" : "Remove"}
        </Button>
      </DialogActions>
    </Dialog>
  );

  return { requestRemove, confirmDialog };
}
