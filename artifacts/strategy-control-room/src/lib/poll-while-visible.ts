type VisibilitySource = Pick<Document, "visibilityState" | "addEventListener" | "removeEventListener">;

/**
 * Calls `run` every `milliseconds` while the page can be seen, and at once when
 * it is shown again after a missed turn. A tab left open in the background
 * otherwise kept asking the server for panels nobody was looking at.
 * Returns the function that stops it.
 */
export function pollWhileVisible(run: () => void, milliseconds: number, page: VisibilitySource = document): () => void {
  let missed = false;
  const timer = setInterval(() => {
    if (page.visibilityState === "hidden") missed = true;
    else run();
  }, milliseconds);
  const onChange = () => {
    if (page.visibilityState === "hidden" || !missed) return;
    missed = false;
    run();
  };
  page.addEventListener("visibilitychange", onChange);
  return () => {
    clearInterval(timer);
    page.removeEventListener("visibilitychange", onChange);
  };
}
