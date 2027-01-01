import type { ChildProcess } from "node:child_process";

// A process that ran this long was healthy; its next restart is quick again.
const HEALTHY_MS = 60_000;
const FIRST_DELAY_MS = 2_000;
const LONGEST_DELAY_MS = 30_000;

/** Two seconds after an exit, doubling up to half a minute while the process keeps ending at once. */
export function restartDelayMs(quickExits: number): number {
  return Math.min(FIRST_DELAY_MS * 2 ** Math.max(0, quickExits - 1), LONGEST_DELAY_MS);
}

/**
 * Calls `ended` once, when the process exits or could not be started at all.
 *
 * A failed start (no memory, no free process slot) sends `error` and never
 * `exit`. Code that waited for `exit` alone never tried again.
 */
export function whenEnded(child: ChildProcess, ended: (reason: string) => void): void {
  let done = false;
  const once = (reason: string) => {
    if (done) return;
    done = true;
    ended(reason);
  };
  child.on("error", (error) => {
    // `error` is also sent when a signal could not be delivered to a live process.
    if (child.pid === undefined) once(`not started: ${error.message}`);
  });
  child.on("exit", (code, signal) => once(`exit code=${code} signal=${signal}`));
}

export type WorkerRestarts = Record<string, { restarts: number; last_exit: string; last_exit_at: string }>;

/** Keeps one worker running. `report` names the workers that had to be restarted, for /api/startup. */
export function superviseWorker(
  label: string,
  launch: () => ChildProcess,
  isStopping: () => boolean,
  report: WorkerRestarts,
): void {
  let quickExits = 0;
  const start = () => {
    const startedAt = Date.now();
    whenEnded(launch(), (reason) => {
      if (isStopping()) return;
      quickExits = Date.now() - startedAt >= HEALTHY_MS ? 1 : quickExits + 1;
      report[label] = {
        restarts: (report[label]?.restarts ?? 0) + 1,
        last_exit: reason,
        last_exit_at: new Date().toISOString(),
      };
      const delay = restartDelayMs(quickExits);
      console.error(`Paper worker unavailable; restarting ${label} in ${delay}ms: ${reason}`);
      setTimeout(() => {
        if (!isStopping()) start();
      }, delay);
    });
  };
  start();
}

/**
 * Asks every process to end, and calls `done` when all have, or after `graceMs`,
 * when whatever is left is killed.
 */
export function stopAll(children: Iterable<ChildProcess>, signal: NodeJS.Signals, graceMs: number, done: () => void): void {
  const left = new Set([...children].filter((child) => child.pid && child.exitCode === null && child.signalCode === null));
  let finished = false;
  const finish = () => {
    if (finished) return;
    finished = true;
    clearTimeout(timer);
    done();
  };
  const timer = setTimeout(() => {
    for (const child of left) child.kill("SIGKILL");
    finish();
  }, graceMs);
  for (const child of left) {
    child.once("exit", () => {
      left.delete(child);
      if (!left.size) finish();
    });
    child.kill(signal);
  }
  if (!left.size) finish();
}
