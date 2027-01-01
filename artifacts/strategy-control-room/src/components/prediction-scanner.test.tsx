import assert from "node:assert/strict";
import { test } from "node:test";

import { scanStatus } from "./prediction-scanner";

const scan = { generated_at: "", cache_status: "cached", cached_at: "2026-11-13T08:10:00Z", candidate_count: 900, positive_count: 2, candidates: [] };

test("the scanner says when the scan it shows was made", () => {
  assert.equal(scanStatus(scan), `2 positive candidates from 900 checks | last scan ${new Date(scan.cached_at).toLocaleString()}`);
});

test("the scanner does not show an empty result as a finished scan", () => {
  assert.match(scanStatus({ ...scan, cache_status: "no_scan", cached_at: null, candidate_count: 0, positive_count: 0 }), /No scan has been saved yet/);
});
