import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { readBuildInfo } from "./build-info";

test("the gateway reads the release the build recorded", () => {
  const path = join(mkdtempSync(join(tmpdir(), "build-info-")), "build-info.json");
  writeFileSync(path, JSON.stringify({ build_id: "74561d7-20261221T2130Z", commit: "74561d7abc", built_at: "2026-12-21T21:30:00+00:00", head: "x" }));
  assert.deepEqual(readBuildInfo(path), { build_id: "74561d7-20261221T2130Z", commit: "74561d7abc", built_at: "2026-12-21T21:30:00+00:00" });
});

test("a missing or damaged release file leaves the gateway able to start", () => {
  const dir = mkdtempSync(join(tmpdir(), "build-info-"));
  assert.deepEqual(readBuildInfo(join(dir, "absent.json")), {});
  writeFileSync(join(dir, "bad.json"), "{not json");
  assert.deepEqual(readBuildInfo(join(dir, "bad.json")), {});
  writeFileSync(join(dir, "empty.json"), JSON.stringify({ build_id: "  ", commit: null }));
  assert.deepEqual(readBuildInfo(join(dir, "empty.json")), { build_id: undefined, commit: undefined, built_at: undefined });
});
