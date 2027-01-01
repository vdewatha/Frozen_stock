import { Children, lazy, Suspense, type ComponentType, type LazyExoticComponent, type ReactNode } from "react";
import { ErrorBoundary, type ErrorFallbackProps } from "./error-boundary";

/** A panel whose code is downloaded the first time it is shown. */
export function lazyPanel<Name extends string, Panel extends ComponentType<any>>(
  load: () => Promise<Record<Name, Panel>>, name: Name,
): LazyExoticComponent<Panel> {
  // One more try covers a dropped connection; React keeps the first failure for good.
  return lazy(async () => ({ default: (await load().catch(load))[name] }));
}

const DOWNLOAD_FAILED = /dynamically imported module|module script|ChunkLoadError|Unable to preload/i;

export function PanelError({ error, resetError }: ErrorFallbackProps) {
  // A publish replaces the files an open page would ask for; only a reload finds the new ones.
  const download = DOWNLOAD_FAILED.test(error.message);
  return <div className="workspace-error" role="alert">
    {download ? "This section could not be downloaded. A new version may have been published." : "This section hit an error. The rest of the workspace is still running."}{" "}
    <button type="button" onClick={download ? () => window.location.reload() : resetError}>{download ? "Reload the page" : "Try again"}</button>
  </div>;
}

export function PanelLoader({ children }: { children: ReactNode }) {
  return <ErrorBoundary FallbackComponent={PanelError}>
    <Suspense fallback={<div className="loading-grid" aria-label="Loading section"><div className="loading-block" /></div>}>{children}</Suspense>
  </ErrorBoundary>;
}

/** Panels sharing a page: one that fails, or is still downloading, leaves the others on screen. */
export function Panels({ children, className }: { children: ReactNode; className?: string }) {
  const panels = Children.map(children, panel => <PanelLoader>{panel}</PanelLoader>);
  return className ? <div className={className}>{panels}</div> : <>{panels}</>;
}
