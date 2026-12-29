/**
 * Cancel the click that ends a drag of a sortable item that is a link.
 *
 * Once a drag starts, dnd-kit's pointer sensor adds a document listener that
 * stops click propagation, and removes it 50 ms after release; it never
 * cancels the click. React Router's link handler, which would cancel it and
 * route in-app, never runs, so the browser follows the link itself: a full
 * page load. In the installed Mac app every sidebar drop reloaded the app
 * with a white flash (v0.54.0 Mac check; diagnosed by Codex). This listener
 * runs alongside dnd-kit's (stopPropagation doesn't stop other listeners on
 * the same node) for a slightly longer window.
 *
 * The guard also ends itself. dnd-kit calls neither onDragEnd nor
 * onDragCancel when a touch is cancelled (the browser takes it for a scroll)
 * before React has rendered the drag's start, which a slower tablet does
 * often. Relying on those callbacks left every sidebar link dead (Samsung
 * tablet, 2026-12-29).
 */
export function createDragClickGuard(target: Document = document) {
  let remove: (() => void) | null = null;
  let timer: number | undefined;

  const stop = () => {
    if (remove && timer === undefined) timer = window.setTimeout(() => remove?.(), 60);
  };

  return {
    start(): void {
      remove?.();
      const cancelClick = (event: Event) => event.preventDefault();
      // Another finger's release doesn't end the drag.
      const onPointerEnd = (event: PointerEvent) => {
        if (event.isPrimary) stop();
      };
      const onPointerDown = (event: PointerEvent) => {
        if (event.isPrimary) remove?.();
      };
      target.addEventListener("click", cancelClick, true);
      target.addEventListener("pointerup", onPointerEnd, true);
      target.addEventListener("pointercancel", onPointerEnd, true);
      target.addEventListener("pointerdown", onPointerDown, true);
      remove = () => {
        window.clearTimeout(timer);
        timer = undefined;
        remove = null;
        target.removeEventListener("click", cancelClick, true);
        target.removeEventListener("pointerup", onPointerEnd, true);
        target.removeEventListener("pointercancel", onPointerEnd, true);
        target.removeEventListener("pointerdown", onPointerDown, true);
      };
    },
    stop,
  };
}
