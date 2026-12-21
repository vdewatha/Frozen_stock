#!/usr/bin/env bash
# Confirm the deployed app runs the expected commit.
#
#   scripts/verify-hosted-release.sh https://frozenstock.replit.app [commit]
#
# Without a commit it expects the tip of origin/main (run `git fetch` first).
# The build records the commit it was made from and /api/startup reports it as
# build_commit, so this fails when a merge has not been published yet.
set -euo pipefail

base_url="${1:?usage: $0 https://host.example [commit]}"
expected_commit="${2:-$(git rev-parse origin/main)}"
startup_url="${base_url%/}/api/startup"
payload="$(curl --fail --silent --show-error "$startup_url")"

PAYLOAD="$payload" EXPECTED_COMMIT="$expected_commit" node <<'NODE'
const payload = JSON.parse(process.env.PAYLOAD);
const expected = process.env.EXPECTED_COMMIT.trim().toLowerCase();
const live = String(payload.build_commit ?? "").toLowerCase();
const problems = [];
if (payload.status !== "ready") problems.push(`status=${payload.status}`);
if (expected.length < 7) problems.push("expected commit needs at least 7 characters");
else if (!live || !(live.startsWith(expected) || expected.startsWith(live))) {
  problems.push(`live commit ${live || "missing"} (build ${payload.build_id ?? "missing"}) is not ${expected}`);
}
if (payload.paper_only !== true) problems.push("paper_only is not true");
if (payload.live_trading !== false) problems.push("live_trading is not false");
if (problems.length) {
  console.error(`Hosted release verification failed: ${problems.join(", ")}`);
  process.exit(1);
}
console.log(`Hosted release verified: ${payload.build_id} built ${payload.built_at}`);
NODE
