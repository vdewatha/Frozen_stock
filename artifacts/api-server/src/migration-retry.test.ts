import assert from "node:assert/strict";
import { test } from "node:test";

import { migrationRetryDelayMs } from "./migration-retry";

test("a failed migration is retried quickly at first, then once a minute without end", () => {
  assert.deepEqual([1, 2, 3, 4].map(migrationRetryDelayMs), [1_000, 2_000, 4_000, 8_000]);
  for (const attempt of [5, 6, 50, 5_000]) assert.equal(migrationRetryDelayMs(attempt), 60_000);
});
