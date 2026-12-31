// How long the gateway waits before running the database migration again.
// The first retries are quick, for a database that is a few seconds late.
// After that it keeps trying once a minute for as long as it takes: giving up
// left the whole app down until someone restarted it by hand, even when the
// database came back a minute later.
export const quickMigrationAttempts = 5;
const steadyDelayMs = 60_000;

export function migrationRetryDelayMs(failedAttempts: number): number {
  return failedAttempts < quickMigrationAttempts ? 2 ** (failedAttempts - 1) * 1000 : steadyDelayMs;
}
